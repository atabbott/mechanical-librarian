from __future__ import annotations

import gzip
import json
import tempfile
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_repository,
)
from mechanical_librarian.adapters.providers.google_books_metadata import (
    GOOGLE_BOOKS_URL,
    GoogleBooksMetadataProvider,
)
from mechanical_librarian.adapters.providers.retry_safety import ProviderRequestPacer
from mechanical_librarian.application.failure_diagnostics import (
    provider_result_diagnostics,
)
from mechanical_librarian.application.metadata_report import (
    MetadataDiscoveryLane,
    MetadataDiscoveryPlan,
    MetadataLookup,
    ProviderObservationInterrupted,
    ProviderResult,
    qualify_provider_observation,
)
from mechanical_librarian.application.provider_recovery_policy import (
    provider_recovery_decision,
)
from mechanical_librarian.domain.epub_inspection import DatePrecision
from mechanical_librarian.domain.failure_diagnostics import FailureCategory
from mechanical_librarian.domain.metadata_report import (
    MAX_DESCRIPTION_CHARACTERS,
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
    work_ladder_diagnostics,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from mechanical_librarian.domain.work_identity import (
    WorkDispatchLineage,
    WorkDispatchRung,
    WorkTitleTransformationFamily,
    work_query_ladder,
)
from tests.support.audiobook_providers import alternative_work_plan
from tests.support.ebook_ladder import (
    SERIES_TITLED_AUTHOR,
    SERIES_TITLED_EBOOK,
    reloaded,
    series_titled_ebook_plan,
)
from tests.support.google_books import (
    discovery_plan as _discovery_plan,
)
from tests.support.google_books import (
    identifier_first_plan as _identifier_first_plan,
)
from tests.support.google_books import (
    isbn as _isbn,
)
from tests.support.google_books import (
    volume as _volume,
)


def _lookup() -> MetadataLookup:
    claim = _isbn()
    return MetadataLookup(
        ProviderQueryKind.ISBN,
        (claim,),
        matched_family="9780306406157",
    )


def test_identifier_candidate_suppresses_google_books_discovery() -> None:
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["q"])
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 1, "items": [_volume()]},
        )

    observation = (
        GoogleBooksMetadataProvider(
            "google_books", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(_identifier_first_plan())
        .observation
    )

    assert ["isbn:9780306406157"] == queries
    assert [ProviderQueryKind.ISBN] == [lane.kind for lane in observation.lanes]
    assert 1 == observation.request_accounting.logical_requests


def test_contradictory_isbn_candidate_preserves_google_books_work_fallback() -> None:
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params["q"]
        queries.append(query)
        volume = _volume()
        if query.startswith("isbn:"):
            volume["volumeInfo"]["title"] = "Different Book"
            volume["volumeInfo"]["authors"] = ["Other Author"]
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 1, "items": [volume]},
        )

    observation = (
        GoogleBooksMetadataProvider(
            "google_books", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(_identifier_first_plan())
        .observation
    )

    assert 2 == len(queries)
    assert [ProviderQueryKind.WORK, ProviderQueryKind.ISBN] == [
        lane.kind for lane in observation.lanes
    ]
    assert 2 == observation.request_accounting.logical_requests


def test_identifier_no_match_falls_back_to_google_books_discovery() -> None:
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["q"])
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 0},
        )

    observation = (
        GoogleBooksMetadataProvider(
            "google_books", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(_identifier_first_plan())
        .observation
    )

    assert "isbn:9780306406157" == queries[0]
    assert 2 == len(queries)
    assert {ProviderQueryKind.ISBN, ProviderQueryKind.WORK} == {
        lane.kind for lane in observation.lanes
    }
    assert 2 == observation.request_accounting.logical_requests


def test_malformed_identifier_falls_back_to_google_books_discovery() -> None:
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["q"])
        if len(queries) == 1:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=b"not json",
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 0},
        )

    observation = (
        GoogleBooksMetadataProvider(
            "google_books", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(_identifier_first_plan())
        .observation
    )

    assert "isbn:9780306406157" == queries[0]
    assert 2 == len(queries)
    assert {ProviderQueryKind.ISBN, ProviderQueryKind.WORK} == {
        lane.kind for lane in observation.lanes
    }
    assert 2 == observation.request_accounting.logical_requests


def test_terminal_identifier_failure_stays_typed_and_falls_back_to_discovery() -> None:
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["q"])
        return httpx.Response(503, headers={"content-type": "application/json"})

    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
        )
        .observe(_identifier_first_plan())
        .observation
    )

    assert "isbn:9780306406157" == queries[0]
    assert 12 == len(queries)
    assert ProviderStatus.UNAVAILABLE == observation.status
    assert {ProviderQueryKind.ISBN, ProviderQueryKind.WORK} == {
        lane.kind for lane in observation.lanes
    }


def test_print_isbn_keeps_google_books_discovery_in_plan_order() -> None:
    claim = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780306406157",
        canonical="9780306406157",
        excerpt="ISBN 9780306406157",
        applicability="print",
        checksum="valid_isbn_13",
        applicability_basis="print",
    )
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.params["q"])
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 0},
        )

    observation = (
        GoogleBooksMetadataProvider(
            "google_books", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(_identifier_first_plan(claim))
        .observation
    )

    assert not queries[0].startswith("isbn:")
    assert {ProviderQueryKind.ISBN, ProviderQueryKind.WORK} == {
        lane.kind for lane in observation.lanes
    }
    assert 2 == observation.request_accounting.logical_requests


class _InterruptedStream(httpx.SyncByteStream):
    def __iter__(self):
        yield b"x"
        raise httpx.ReadTimeout("synthetic interrupted body")


class _HostileEncodedStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __iter__(self):
        yield self._payload


def test_a_plain_description_is_read_with_its_character_references_decoded() -> None:
    """Both sides of a description comparison are decoded exactly once (#1424)."""
    volume = _volume()
    info = volume["volumeInfo"]
    assert type(info) is dict
    info["description"] = "Fish &amp; chips&nbsp;for &quot;tea&quot;."
    candidate = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json={"totalItems": 1, "items": [volume]},
                    )
                )
            ),
            65_536,
        )
        .observe(
            MetadataLookup(
                ProviderQueryKind.WORK,
                (),
                title="Example Book",
                authors=("Ada Example",),
            )
        )
        .observation.candidates[0]
    )
    assert ['Fish & chips for "tea".'] == [
        c.value for c in candidate.claims if c.kind is ClaimKind.DESCRIPTION
    ]
    assert ProviderEvidenceKind.DESCRIPTION_TRANSFORMATION not in {
        e.kind for e in candidate.evidence
    }


def test_html_description_is_rendered_and_bound_to_versioned_evidence() -> None:
    volume = _volume()
    info = volume["volumeInfo"]
    assert type(info) is dict
    info["description"] = (
        "<p>One &amp; <em>two</em></p><br/><span>Three</span><hr>2 &lt; 3"
    )
    work_lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (),
        title="Example Book",
        authors=("Ada Example",),
    )
    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json={"totalItems": 1, "items": [volume]},
                    )
                )
            ),
            65_536,
        )
        .observe(work_lookup)
        .observation
    )
    candidate = observation.candidates[0]
    assert "One & two • Three • 2 < 3" == next(
        c.value for c in candidate.claims if c.kind is ClaimKind.DESCRIPTION
    )
    # The same reading's formatted copy: ours, from the closed set (#1995).
    assert "<p>One &amp; <em>two</em></p><br>Three<br>2 &lt; 3" == next(
        c.formatted for c in candidate.claims if c.kind is ClaimKind.DESCRIPTION
    )
    assert (
        ProviderEvidenceKind.DESCRIPTION_TRANSFORMATION,
        "google-books-html-visible-text-v1",
    ) in {(e.kind, e.value) for e in candidate.evidence}
    qualified = qualify_provider_observation(observation, work_lookup)
    assert ProviderEvidenceKind.DESCRIPTION_TRANSFORMATION in {
        value.kind for value in qualified.candidates[0].evidence
    }


def test_html_description_abstains_on_hostile_ambiguous_or_oversized_input() -> None:
    cases = (
        (
            "active content",
            "<p>Safe</p><script>unsafe()</script>",
            FieldState.MALFORMED,
        ),
        ("event attribute", '<p onclick="unsafe()">Text</p>', FieldState.MALFORMED),
        ("unclosed markup", "<p>Text", FieldState.MALFORMED),
        ("incomplete opening tag", "Summary <em", FieldState.MALFORMED),
        (
            "unterminated quoted attribute",
            'Intro <span title="broken>body</span>',
            FieldState.MALFORMED,
        ),
        ("empty visible text", "<p></p>", FieldState.MALFORMED),
        (
            "over input bound",
            "<p>" + "x" * MAX_DESCRIPTION_CHARACTERS + "</p>",
            FieldState.OVERSIZED,
        ),
    )
    for label, description, expected in cases:
        volume = _volume()
        info = volume["volumeInfo"]
        assert type(info) is dict
        info["description"] = description
        observation = (
            GoogleBooksMetadataProvider(
                "google_books",
                httpx.Client(
                    transport=httpx.MockTransport(
                        lambda _, value=volume: httpx.Response(
                            200,
                            headers={"content-type": "application/json"},
                            json={"totalItems": 1, "items": [value]},
                        )
                    )
                ),
                65_536,
            )
            .observe(_lookup())
            .observation
        )
        claim = next(
            value
            for value in observation.candidates[0].claims
            if value.kind is ClaimKind.DESCRIPTION
        )
        assert expected is claim.state, label
        assert claim.value is None, label
        assert ProviderEvidenceKind.DESCRIPTION_TRANSFORMATION not in {
            value.kind for value in observation.candidates[0].evidence
        }


def test_optional_occurrences_keep_source_order_duplicates_and_replay() -> None:
    volume = _volume()
    info = volume["volumeInfo"]
    assert type(info) is dict
    info["authors"] = ["Zulu", 7, "Alpha", "Zulu"]
    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json={"totalItems": 1, "items": [volume]},
                    )
                )
            ),
            65_536,
        )
        .observe(_lookup())
        .observation
    )
    candidate = observation.candidates[0]
    authors = [
        claim.value
        for claim in candidate.claims
        if claim.kind is ClaimKind.CREATOR and claim.value is not None
    ]
    assert ["Zulu", "Alpha", "Zulu"] == authors
    assert 1 == observation.diagnostics[0].count
    assert "Zulu" not in observation.diagnostics[0].to_json()
    assert (
        MetadataReport.from_json(
            MetadataReport.create(
                target=TargetFacts(
                    "primary", "ebooks", "item-1", default_target_fields("Example Book")
                ),
                file=FileFacts(0, "a" * 64, "b" * 64),
                local_claims=_lookup().local_claims,
                local_reasons=("opening_matter_isbn",),
                providers=(observation,),
            ).to_json()
        ).providers[0]
        == observation
    )


def test_access_time_is_captured_only_at_first_actual_dispatch() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 0, "items": []},
        )

    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            wall_clock=lambda: 1_700_000_000.125,
        )
        .observe(_lookup())
        .observation
    )
    assert ProviderStatus.NO_MATCH == observation.status
    assert "2023-11-14T22:13:20.125000Z" == observation.accessed_at
    assert 1 == len(requests)

    def unexpected_clock() -> float:
        pytest.fail("pre-dispatch outcome read the wall clock")

    no_input = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            wall_clock=unexpected_clock,
        )
        .observe(MetadataLookup(ProviderQueryKind.NONE, ()))
        .observation
    )
    assert ProviderStatus.INSUFFICIENT_INPUT == no_input.status
    assert no_input.accessed_at is None
    assert 1 == len(requests)

    overflow = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            wall_clock=unexpected_clock,
        )
        .observe(MetadataDiscoveryPlan((), (), True))
        .observation
    )
    assert ProviderStatus.QUERY_LIMIT_EXCEEDED == overflow.status
    assert overflow.accessed_at is None
    assert 1 == len(requests)

    expired = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            clock=lambda: 1.0,
            wall_clock=unexpected_clock,
        )
        .observe(_lookup(), deadline=0.0)
        .observation
    )
    assert ProviderStatus.INCOMPLETE == expired.status
    assert expired.accessed_at is None
    assert 1 == len(requests)

    invalid_clock = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            wall_clock=lambda: float("nan"),
        )
        .observe(_lookup())
        .observation
    )
    assert ProviderStatus.UNAVAILABLE == invalid_clock.status
    assert invalid_clock.accessed_at is None
    assert 1 == len(requests)


def test_retry_after_deadline_and_cancellation_are_fail_closed() -> None:
    responses = [
        httpx.Response(
            503,
            headers={
                "content-type": "application/json",
                "retry-after": "3",
            },
            json={"error": {}},
        ),
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 1, "items": [_volume()]},
        ),
    ]
    delays: list[float] = []
    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(transport=httpx.MockTransport(lambda _: responses.pop(0))),
        65_536,
        sleep=delays.append,
        jitter=lambda: 0.5,
    )
    assert ProviderStatus.CANDIDATES == (provider.observe(_lookup())).observation.status
    assert [3.0] == delays

    dispatches = 0

    def unavailable(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        return httpx.Response(
            503,
            headers={
                "content-type": "application/json",
                "retry-after": "3",
            },
            json={"error": {}},
        )

    deadline_provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(transport=httpx.MockTransport(unavailable)),
        65_536,
        clock=lambda: 0.0,
        sleep=lambda _: pytest.fail("deadline must refuse sleep"),
    )
    deadline_provider_result = deadline_provider.observe(_lookup(), deadline=3.0)
    assert ProviderStatus.UNAVAILABLE == (deadline_provider_result).observation.status
    assert 1 == dispatches
    assert deadline_provider_result.evidence.attempt_records is not None
    assert "exhausted" == deadline_provider_result.evidence.attempt_records[-1].outcome
    assert deadline_provider_result.evidence.attempt_records is not None
    assert 3.0 == deadline_provider_result.evidence.attempt_records[-1].delay_seconds

    cancelled = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: (_ for _ in ()).throw(KeyboardInterrupt())
            )
        ),
        65_536,
    )
    with pytest.raises(ProviderObservationInterrupted) as cancelled_failure:
        cancelled.observe(_lookup())
    cancelled_result = cancelled_failure.value.snapshot
    assert cancelled_result.evidence.attempt_records is not None
    assert 1 == len(cancelled_result.evidence.attempt_records)
    assert cancelled_result.evidence.attempt_records is not None
    assert "cancelled" == cancelled_result.evidence.attempt_records[0].outcome

    sleep_cancelled = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    503,
                    headers={"content-type": "application/json"},
                    json={"error": {}},
                )
            )
        ),
        65_536,
        sleep=lambda _: (_ for _ in ()).throw(KeyboardInterrupt()),
        jitter=lambda: 0.0,
    )
    with pytest.raises(ProviderObservationInterrupted) as sleep_failure:
        sleep_cancelled.observe(_lookup())
    sleep_cancelled_result = sleep_failure.value.snapshot
    assert sleep_cancelled_result.evidence.attempt_records is not None
    assert 1 == len(sleep_cancelled_result.evidence.attempt_records)
    assert sleep_cancelled_result.evidence.attempt_records is not None
    assert "cancelled" == sleep_cancelled_result.evidence.attempt_records[0].outcome


def test_narrow_transport_failure_retries_but_unknown_does_not() -> None:
    responses = 0

    def transient(_: httpx.Request) -> httpx.Response:
        nonlocal responses
        responses += 1
        if responses == 1:
            raise httpx.ReadTimeout("synthetic timeout")
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 1, "items": [_volume()]},
        )

    recovered = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(transient)),
            65_536,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
        )
        .observe(_lookup())
        .observation
    )
    assert ProviderStatus.CANDIDATES == recovered.status
    assert 2 == responses

    responses = 0

    def unknown(_: httpx.Request) -> httpx.Response:
        nonlocal responses
        responses += 1
        raise httpx.ConnectError("connection reset by peer")

    failed = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(unknown)),
            65_536,
            sleep=lambda _: pytest.fail("unknown failure must not retry"),
        )
        .observe(_lookup())
        .observation
    )
    assert ProviderStatus.UNAVAILABLE == failed.status
    assert 1 == responses


def test_observation_and_interrupted_body_budgets_are_aggregate() -> None:
    dispatches = 0

    def unavailable(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        return httpx.Response(
            503,
            headers={"content-type": "application/json"},
            content=b"",
        )

    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(transport=httpx.MockTransport(unavailable)),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    provider_result = provider.observe(_discovery_plan())
    assert 54 == dispatches
    assert provider_result.evidence.attempt_records is not None
    assert 54 == len(provider_result.evidence.attempt_records)

    interrupted_dispatches = 0

    def interrupted(_: httpx.Request) -> httpx.Response:
        nonlocal interrupted_dispatches
        interrupted_dispatches += 1
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=_InterruptedStream(),
        )

    interrupted_provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(transport=httpx.MockTransport(interrupted)),
        1,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    interrupted_provider_result = interrupted_provider.observe(_discovery_plan())
    assert 9 == interrupted_dispatches
    assert interrupted_provider_result.evidence.attempt_records is not None
    assert 9 == len(interrupted_provider_result.evidence.attempt_records)


def test_encoded_error_bodies_are_raw_charged_or_fail_preloaded() -> None:
    for raw_body in (gzip.compress(b"error"), b"not-gzip"):
        calls = 0

        def handler(_: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                503,
                headers={"content-encoding": "gzip"},
                stream=_HostileEncodedStream(raw_body),  # noqa: B023 - closure is created and consumed within this iteration
            )

        provider = GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            1_024,
            sleep=lambda _: pytest.fail("non-identity encoding must not retry"),
        )
        assert (
            ProviderStatus.MALFORMED == (provider.observe(_lookup())).observation.status
        )
        assert 1 == calls
        assert 1_024 * 9 - len(raw_body) == provider._remaining_response_bytes

    for decoded_body in (b"error", b"not-gzip"):
        response = httpx.Response(503, content=decoded_body)
        response.headers["content-encoding"] = "gzip"
        provider = GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(lambda _: response)  # noqa: B023 - closure is created and consumed within this iteration
            ),
            1_024,
            sleep=lambda _: pytest.fail(
                "preloaded non-identity response must not retry"
            ),
        )
        assert (
            ProviderStatus.MALFORMED == (provider.observe(_lookup())).observation.status
        )
        assert 1_024 * 9 == provider._remaining_response_bytes


def test_retries_503_with_fresh_backoff_and_records_each_dispatch() -> None:
    responses = [
        httpx.Response(
            503,
            headers={"content-type": "application/json"},
            json={"error": {}},
        ),
        httpx.Response(
            503,
            headers={"content-type": "application/json"},
            json={"error": {}},
        ),
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 1, "items": [_volume()]},
        ),
    ]
    delays: list[float] = []
    jitters = iter((0.25, 0.75))
    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(transport=httpx.MockTransport(lambda _: responses.pop(0))),
        65_536,
        sleep=delays.append,
        jitter=lambda: next(jitters),
    )

    provider_result = provider.observe(_lookup())
    observation = (provider_result).observation

    assert ProviderStatus.CANDIDATES == observation.status
    assert [1.25, 2.75] == delays
    assert provider_result.evidence.attempt_records is not None
    assert 3 == len(provider_result.evidence.attempt_records)
    assert provider_result.evidence.attempt_records is not None
    assert ["retry", "retry", "response_received"] == [
        record.outcome for record in provider_result.evidence.attempt_records
    ]
    assert provider_result.evidence.attempt_records is not None
    assert ["http_503", "http_503", "none"] == [
        record.category for record in provider_result.evidence.attempt_records
    ]


@pytest.mark.parametrize(
    "prior_failures",
    range(6),
    ids=("none", "one", "two", "three", "four", "five"),
)
def test_recovers_at_every_permitted_503_retry_ordinal(
    prior_failures: int,
) -> None:
    responses = [
        httpx.Response(
            503,
            headers={"content-type": "application/json"},
            json={"error": {}},
        )
        for _ in range(prior_failures)
    ]
    responses.append(
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 1, "items": [_volume()]},
        )
    )
    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(
            transport=httpx.MockTransport(lambda _, values=responses: values.pop(0))
        ),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    provider_result = provider.observe(_lookup())
    assert ProviderStatus.CANDIDATES == (provider_result).observation.status
    assert provider_result.evidence.attempt_records is not None
    assert prior_failures + 1 == len(provider_result.evidence.attempt_records)
    assert provider_result.evidence.attempt_records is not None
    assert ["retry"] * prior_failures + ["response_received"] == [
        record.outcome for record in provider_result.evidence.attempt_records
    ]


def test_503_retry_authority_is_capped_at_six_dispatches() -> None:
    requests = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(
            503,
            headers={"content-type": "application/json"},
            json={"error": {}},
        )

    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(transport=httpx.MockTransport(handler)),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )

    provider_result = provider.observe(_lookup())
    observation = (provider_result).observation

    assert ProviderStatus.UNAVAILABLE == observation.status
    assert 6 == requests
    assert provider_result.evidence.attempt_records is not None
    assert 6 == len(provider_result.evidence.attempt_records)
    assert provider_result.evidence.attempt_records is not None
    assert "exhausted" == provider_result.evidence.attempt_records[-1].outcome


def test_keyless_and_keyed_requests_are_fixed_and_credentials_never_persist() -> None:
    for api_key in (None, "private-api-key"):
        requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)  # noqa: B023 - closure is created and consumed within this iteration
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={"totalItems": 1, "items": [_volume()]},
            )

        observation = (
            GoogleBooksMetadataProvider(
                "google_books",
                httpx.Client(transport=httpx.MockTransport(handler)),
                65_536,
                api_key=api_key,
            )
            .observe(_lookup())
            .observation
        )
        assert ProviderStatus.CANDIDATES == observation.status
        assert "google_books" == observation.authority
        assert 1 == len(requests)
        assert GOOGLE_BOOKS_URL == str(requests[0].url.copy_with(query=None))
        assert "isbn:9780306406157" == requests[0].url.params["q"]
        assert "6" == requests[0].url.params["maxResults"]
        assert "key" not in requests[0].url.params
        assert api_key == requests[0].headers.get("x-goog-api-key")
        if api_key is not None:
            assert api_key not in str(requests[0].url)
        candidate = observation.candidates[0]
        assert "google-books-volume-volume_1" == candidate.identity
        assert "unresolved" == candidate.work_identity
        assert (
            ProviderEvidence(
                ProviderEvidenceKind.EDITION_WORK_RELATION,
                "unresolved",
                ClaimScope.EDITION,
            )
            in candidate.evidence
        )
        assert "2026-Spring" in {
            evidence.value
            for evidence in candidate.evidence
            if evidence.kind is ProviderEvidenceKind.PUBLICATION_DATE_TEXT
        }
        assert not any(
            claim.kind is ClaimKind.PUBLICATION_DATE for claim in candidate.claims
        )
        report = MetadataReport.create(
            target=TargetFacts(
                "primary",
                "ebooks",
                "item-1",
                default_target_fields("Example Book"),
            ),
            file=FileFacts(0, "a" * 64, "b" * 64),
            local_claims=_lookup().local_claims,
            local_reasons=("opening_matter_isbn",),
            providers=(observation,),
        )
        assert "private-api-key" not in report.to_json()


def test_work_query_requires_exact_complete_title_and_author_order() -> None:
    requests: list[httpx.Request] = []
    volume = _volume()
    volume["volumeInfo"]["publishedDate"] = "2026-04-03"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 1, "items": [volume]},
        )

    lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (),
        "Example Book",
        ("Ada Example",),
    )
    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
        )
        .observe(lookup)
        .observation
    )
    observation = qualify_provider_observation(observation, lookup)
    assert ProviderStatus.CANDIDATES == observation.status
    assert (
        'intitle:"Example Book" inauthor:"Ada Example"' == requests[0].url.params["q"]
    )
    assert all(
        claim.scope is ClaimScope.WORK for claim in observation.candidates[0].claims
    )
    assert not any(
        claim.kind is ClaimKind.PUBLICATION_DATE
        for claim in observation.candidates[0].claims
    )
    retained = next(
        value
        for value in observation.candidates[0].evidence
        if value.kind is ProviderEvidenceKind.PUBLICATION_DATE_TEXT
    )
    assert () == retained.links
    relation = next(
        value
        for value in observation.candidates[0].evidence
        if value.kind is ProviderEvidenceKind.EDITION_WORK_RELATION
    )
    assert relation.scope is ClaimScope.EDITION
    assert relation.value == "unresolved"
    assert relation.links == ()
    assert set(observation.candidates[0].evidence) == {retained, relation}


@pytest.mark.parametrize(
    "title",
    ("[retail]", "(1)", "(2010)", "ISBN 9780306406157", "2nd Edition", "Book 2"),
)
def test_decoration_only_work_query_is_insufficient_without_request(title: str) -> None:
    requests: list[httpx.Request] = []
    lookup = MetadataLookup(ProviderQueryKind.WORK, (), title, ("Ada Example",))

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
        )
        .observe(lookup)
        .observation
    )

    assert ProviderStatus.INSUFFICIENT_INPUT is observation.status
    assert [] == requests
    assert (0, 0) == (
        observation.request_accounting.initial_dispatches,
        observation.request_accounting.retry_dispatches,
    )


def test_filename_author_prefix_shapes_google_books_query_but_never_admits() -> None:
    lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (),
        "Ada_Example_-_Example Book",
        ("Ada Example",),
    )
    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json={"totalItems": 1, "items": [_volume()]},
                    )
                )
            ),
            65_536,
        )
        .observe(lookup)
        .observation
    )
    qualified = qualify_provider_observation(observation, lookup)

    assert ProviderStatus.CANDIDATES is observation.status
    assert observation.dispatch_lineage is not None
    assert WorkTitleTransformationFamily.FILENAME_AUTHOR_TITLE_PREFIX in (
        observation.dispatch_lineage.transformations
    )
    assert ProviderStatus.NO_MATCH is qualified.status
    assert qualified.transformation_lineage is None


def test_work_query_ladder_stops_on_first_candidates_and_accounts_retry() -> None:
    requests: list[httpx.Request] = []
    volume = _volume()
    volume["volumeInfo"]["title"] = "Example Book: A Subtitle"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=(
                {"totalItems": 0, "items": []}
                if len(requests) == 1
                else {"totalItems": 1, "items": [volume]}
            ),
        )

    lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (),
        "Example Book: A Subtitle (Book 2)",
        ("Ada Example",),
    )
    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(transport=httpx.MockTransport(handler)),
        65_536,
    )

    observation = (provider.observe(lookup)).observation

    assert ProviderStatus.CANDIDATES is observation.status
    assert 2 == len(requests)
    assert 'intitle:"Example Book: A Subtitle"' in requests[0].url.params["q"]
    assert 'intitle:"Example Book"' in requests[1].url.params["q"]
    assert 1 == observation.request_accounting.initial_dispatches
    assert 1 == observation.request_accounting.retry_dispatches
    assert (
        observation.dispatch_lineage is not None
        and observation.dispatch_lineage.rung is WorkDispatchRung.SUBTITLE_STRIPPED
    )


def test_latin_fold_reaches_google_books_only_on_the_final_bounded_dispatch() -> None:
    requests: list[httpx.Request] = []
    volume = _volume()
    volume["volumeInfo"]["title"] = "Cafe: Notes"
    volume["volumeInfo"]["authors"] = ["Jose"]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=(
                {"totalItems": 0, "items": []}
                if len(requests) < 3
                else {"totalItems": 1, "items": [volume]}
            ),
        )

    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
        )
        .observe(
            MetadataLookup(
                ProviderQueryKind.WORK,
                (),
                "Caf\N{LATIN SMALL LETTER E WITH ACUTE}: Notes",
                ("Jos\N{LATIN SMALL LETTER E WITH ACUTE}",),
            )
        )
        .observation
    )

    assert [
        'intitle:"Caf\N{LATIN SMALL LETTER E WITH ACUTE}: Notes" inauthor:"Jos\N{LATIN SMALL LETTER E WITH ACUTE}"',
        'intitle:"Caf\N{LATIN SMALL LETTER E WITH ACUTE}" inauthor:"Jos\N{LATIN SMALL LETTER E WITH ACUTE}"',
        'intitle:"Cafe" inauthor:"Jose"',
    ] == [request.url.params["q"] for request in requests]
    assert observation.dispatch_lineage is not None
    assert observation.dispatch_lineage.rung is WorkDispatchRung.PUNCTUATION_FOLDED
    assert observation.dispatch_lineage.transformations[-1] is (
        WorkTitleTransformationFamily.LATIN_COMBINING_MARKS
    )
    assert (1, 2) == (
        observation.request_accounting.initial_dispatches,
        observation.request_accounting.retry_dispatches,
    )


def test_widened_search_cannot_bypass_work_identity_qualification() -> None:
    volume = _volume()
    volume["volumeInfo"]["title"] = "Different Work"
    lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (),
        "Example Book: A Subtitle",
        ("Ada Example",),
    )
    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json={"totalItems": 1, "items": [volume]},
                )
            )
        ),
        65_536,
    )

    qualified = qualify_provider_observation(
        (provider.observe(lookup)).observation, lookup
    )

    assert ProviderStatus.NO_MATCH is qualified.status
    assert not qualified.candidates


def test_candidate_limit_gets_exactly_one_narrowing_retry() -> None:
    requests: list[httpx.Request] = []
    overflow = [_volume(f"volume_{index}") for index in range(6)]

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=(
                {"totalItems": 6, "items": overflow}
                if len(requests) == 1
                else {"totalItems": 0, "items": []}
            ),
        )

    lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (),
        "Example Book",
        ("Ada Example", "Bea Example"),
    )
    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
        )
        .observe(lookup)
        .observation
    )

    assert ProviderStatus.NO_MATCH is observation.status
    assert 2 == len(requests)
    assert (
        'inauthor:"Ada Example" inauthor:"Bea Example"' in requests[0].url.params["q"]
    )
    assert 'inauthor:"Ada Example Bea Example"' in requests[1].url.params["q"]
    assert 1 == observation.request_accounting.retry_dispatches


def test_successful_lane_variant_survives_canonical_report_replay() -> None:
    claim = _isbn()
    lane = MetadataDiscoveryLane(
        f"lane_{1:064x}",
        ProviderQueryKind.WORK,
        (claim.reference,),
        title="Example Book",
        authors=("Ada Example",),
    )
    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json={"totalItems": 1, "items": [_volume()]},
                )
            )
        ),
        65_536,
    )
    observation = (
        provider.observe(MetadataDiscoveryPlan((claim,), (lane,)))
    ).observation
    report = MetadataReport.create(
        target=TargetFacts(
            "primary",
            "ebooks",
            "item-1",
            tuple(
                TargetField(
                    TargetDestination.AUTHORS,
                    TargetFieldState.VALUE,
                    ("Ada Example",),
                )
                if field.destination is TargetDestination.AUTHORS
                else field
                for field in default_target_fields("Example Book")
            ),
        ),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(claim,),
        local_reasons=("no_opening_claims",),
        providers=(observation,),
    )

    replayed = MetadataReport.from_json(report.to_json())

    lineage = replayed.providers[0].lanes[0].dispatch_lineage
    assert lineage is not None
    assert WorkDispatchRung.NORMALIZED is lineage.rung


# Only Hardcover's January 1 states a year alone (#2218).
@pytest.mark.parametrize("published", ("2026-04-03", "2026-01-01"))
def test_exact_isbn_lane_promotes_standard_publication_date(published: str) -> None:
    volume = _volume()
    volume["volumeInfo"]["publishedDate"] = published
    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json={"totalItems": 1, "items": [volume]},
                    )
                )
            ),
            65_536,
        )
        .observe(_lookup())
        .observation
    )
    publication = next(
        claim
        for claim in observation.candidates[0].claims
        if claim.kind is ClaimKind.PUBLICATION_DATE
    )
    assert published == publication.value
    assert published == publication.date_lexical
    assert DatePrecision.DAY is publication.date_precision
    assert not any(
        evidence.kind is ProviderEvidenceKind.PUBLICATION_DATE_TEXT
        for evidence in observation.candidates[0].evidence
    )


def test_work_query_does_not_choose_between_unlinked_matching_volumes() -> None:
    lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (),
        "Example Book",
        ("Ada Example",),
    )
    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json={
                            "totalItems": 2,
                            "items": [_volume("volume_1"), _volume("volume_2")],
                        },
                    )
                )
            ),
            65_536,
        )
        .observe(lookup)
        .observation
    )
    qualified = qualify_provider_observation(observation, lookup)
    assert ProviderStatus.NO_MATCH == qualified.status
    assert () == qualified.candidates


def test_no_match_malformed_and_candidate_bound_are_distinct() -> None:
    cases = (
        (
            {"totalItems": 0},
            ProviderStatus.NO_MATCH,
        ),
        (
            {"totalItems": 1, "items": [{"id": "bad"}]},
            ProviderStatus.MALFORMED,
        ),
        (
            {
                "totalItems": 6,
                "items": [_volume(f"volume_{index}") for index in range(6)],
            },
            ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
        ),
    )
    for payload, expected in cases:
        observation = (
            GoogleBooksMetadataProvider(
                "google_books",
                httpx.Client(
                    transport=httpx.MockTransport(
                        lambda _: httpx.Response(
                            200,
                            headers={"content-type": "application/json"},
                            json=payload,  # noqa: B023 - closure is created and consumed within this iteration
                        )
                    )
                ),
                65_536,
            )
            .observe(_lookup())
            .observation
        )
        assert expected == observation.status
        assert () == observation.candidates


def test_declared_quota_and_http_errors_are_typed() -> None:
    cases = (
        (
            403,
            {"error": {"errors": [{"reason": "dailyLimitExceeded"}]}},
            ProviderStatus.RATE_LIMITED,
        ),
        (
            403,
            {"error": {"errors": [{"reason": "dailyLimitExceededUnreg"}]}},
            ProviderStatus.RATE_LIMITED,
        ),
        (
            401,
            {"error": {"errors": [{"reason": "required"}]}},
            ProviderStatus.AUTHENTICATION,
        ),
        (
            403,
            {"error": {"errors": [{"reason": "forbidden"}]}},
            ProviderStatus.AUTHORIZATION,
        ),
        (
            503,
            {"error": {"errors": [{"reason": "backendError"}]}},
            ProviderStatus.UNAVAILABLE,
        ),
    )
    for status_code, payload, expected in cases:
        observation = (
            GoogleBooksMetadataProvider(
                "google_books",
                httpx.Client(
                    transport=httpx.MockTransport(
                        lambda _: httpx.Response(
                            status_code,  # noqa: B023 - closure is created and consumed within this iteration
                            headers={"content-type": "application/json"},
                            json=payload,  # noqa: B023 - closure is created and consumed within this iteration
                        )
                    )
                ),
                65_536,
                sleep=lambda _: None,
                jitter=lambda: 0.0,
            )
            .observe(_lookup())
            .observation
        )
        assert expected == observation.status


@pytest.mark.parametrize(
    ("status_code", "reasons", "stated", "held"),
    (
        (429, (), "3600", 3_600),
        (403, ("quotaExceeded",), "3600", 3_600),
        (429, (), "172800", 86_400),
        (429, (), "soon", None),
        (429, (), None, None),
        # The daily and burst limits keep their own waits, whatever is stated.
        (403, ("dailyLimitExceeded",), "3600", None),
        (403, ("rateLimitExceeded",), "3600", None),
    ),
)
def test_a_generic_rate_limits_named_wait_is_kept_for_recovery(
    status_code: int, reasons: tuple[str, ...], stated: str | None, held: int | None
) -> None:
    """A rate limit that says when to come back is waited out by recovery, up
    to a day, as every other source's is (#2442)."""
    headers = {"content-type": "application/json"}
    if stated is not None:
        headers["retry-after"] = stated
    pacer = ProviderRequestPacer(clock=lambda: 0.0, sleep=lambda _: None)
    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    status_code,
                    headers=headers,
                    json={
                        "error": {"errors": [{"reason": value} for value in reasons]}
                    },
                )
            )
        ),
        65_536,
        pacer=pacer,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_787_875_200.0,
        sleep=lambda _: pytest.fail("a rate limit must leave the lane"),
    )
    result = provider.observe(_lookup())
    assert ProviderStatus.RATE_LIMITED is result.observation.status
    assert pacer.retry_after_remaining("rate_limited") == held


@pytest.mark.parametrize(
    ("status_code", "reasons", "category", "delay"),
    (
        (403, ("dailyLimitExceeded",), "quota_exhausted", None),
        (403, ("dailyLimitExceededUnreg",), "quota_exhausted", None),
        (403, ("rateLimitExceeded",), "burst_throttled", 100.0),
        (403, ("userRateLimitExceeded",), "burst_throttled", 100.0),
        (429, ("quotaExceeded",), "http_429", None),
        (429, (), "http_429", None),
        (
            429,
            ("dailyLimitExceeded", "rateLimitExceeded"),
            "http_429",
            None,
        ),
    ),
)
def test_google_rate_limit_grammar_is_closed_and_records_exact_evidence(
    status_code: int,
    reasons: tuple[str, ...],
    category: str,
    delay: float | None,
) -> None:
    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    status_code,
                    headers={"content-type": "application/json"},
                    json={
                        "error": {"errors": [{"reason": value} for value in reasons]}
                    },
                )
            )
        ),
        65_536,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_787_875_200.0,
        sleep=lambda _: pytest.fail("classified throttling must leave the lane"),
    )
    provider_result = provider.observe(_lookup(), deadline=50.0)
    observation = (provider_result).observation
    assert ProviderStatus.RATE_LIMITED == observation.status
    record = provider_result.evidence.attempt_records[-1]
    assert category == record.category
    if category == "quota_exhausted":
        assert record.delay_seconds is not None
        assert 1 <= record.delay_seconds <= 90_000
    else:
        assert delay == record.delay_seconds


def _limit(unit: object, kind: str = "ErrorInfo") -> dict[str, object]:
    return {
        "@type": f"type.googleapis.com/google.rpc.{kind}",
        "reason": "RATE_LIMIT_EXCEEDED",
        "metadata": {"service": "books.googleapis.com", "quota_unit": unit},
    }


_DAILY_LIMIT = _limit("1/d/{project}")


@pytest.mark.parametrize(
    ("reason", "details", "category"),
    (
        ("rateLimitExceeded", [_DAILY_LIMIT], "quota_exhausted"),
        (
            "rateLimitExceeded",
            [_DAILY_LIMIT, {"@type": "type.googleapis.com/google.rpc.Help"}],
            "quota_exhausted",
        ),
        ("rateLimitExceeded", [_limit("1/min/{project}")], "burst_throttled"),
        (
            "rateLimitExceeded",
            [_DAILY_LIMIT, _limit("1/min/{project}")],
            "burst_throttled",
        ),
        ("rateLimitExceeded", [_limit(None)], "burst_throttled"),
        ("rateLimitExceeded", [_limit("1/d/{project}", "Help")], "burst_throttled"),
        ("rateLimitExceeded", [{**_DAILY_LIMIT, "metadata": 7}], "burst_throttled"),
        ("rateLimitExceeded", [7], "burst_throttled"),
        ("rateLimitExceeded", {"quota_unit": "1/d/{project}"}, "burst_throttled"),
        # The details only tell a day from a burst; they claim nothing alone.
        ("quotaExceeded", [_DAILY_LIMIT], "http_429"),
    ),
)
def test_a_spent_day_named_as_a_rate_limit_is_read_from_its_limit(
    reason: str, details: object, category: str
) -> None:
    """Google Books answered a spent day in this shape on 25 December 2026."""
    pacer = ProviderRequestPacer(clock=lambda: 0.0)
    result = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    429,
                    json={
                        "error": {
                            "code": 429,
                            "errors": [{"domain": "global", "reason": reason}],
                            "status": "RESOURCE_EXHAUSTED",
                            "details": details,
                        }
                    },
                )
            )
        ),
        65_536,
        pacer=pacer,
        clock=lambda: 0.0,
        # An hour before midnight Pacific.
        wall_clock=lambda: 1_787_896_800.0,
    ).observe(_lookup())
    assert result.observation.status is ProviderStatus.RATE_LIMITED
    assert result.evidence.attempt_records[-1].category == category
    spent = category == "quota_exhausted"
    held = category == "burst_throttled"
    assert pacer.retry_after_remaining("quota_exhausted") == (3_600 if spent else None)
    assert pacer.remaining_burst() == (100 if held else None)


def test_google_authentication_status_outranks_untrusted_quota_reason() -> None:
    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    401,
                    headers={"content-type": "application/json"},
                    json={"error": {"errors": [{"reason": "dailyLimitExceeded"}]}},
                )
            )
        ),
        65_536,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_787_875_200.0,
        sleep=lambda _: pytest.fail("authentication must remain terminal"),
    )
    provider_result = provider.observe(_lookup(), deadline=50.0)
    observation = (provider_result).observation
    assert ProviderStatus.AUTHENTICATION == observation.status
    assert provider_result.evidence.attempt_records is not None
    assert "http_401" == provider_result.evidence.attempt_records[-1].category


def test_invalid_scalar_claims_are_field_local_and_keep_valid_evidence() -> None:
    volume = _volume()
    info = volume["volumeInfo"]
    assert isinstance(info, dict)
    info["subtitle"] = 7
    info["description"] = "x" * (MAX_DESCRIPTION_CHARACTERS + 1)

    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json={"totalItems": 1, "items": [volume]},
                    )
                )
            ),
            65_536,
        )
        .observe(_lookup())
        .observation
    )

    assert ProviderStatus.CANDIDATES == observation.status
    candidate = observation.candidates[0]
    states = {
        claim.kind: claim.state
        for claim in candidate.claims
        if claim.kind in {ClaimKind.SUBTITLE, ClaimKind.DESCRIPTION}
    }
    assert {
        ClaimKind.SUBTITLE: FieldState.MALFORMED,
        ClaimKind.DESCRIPTION: FieldState.OVERSIZED,
    } == states
    assert any(
        claim.kind is ClaimKind.ISBN and claim.state is FieldState.VALID
        for claim in candidate.claims
    )
    assert any(
        claim.kind is ClaimKind.TITLE
        and claim.state is FieldState.VALID
        and claim.value == "Example Book"
        for claim in candidate.claims
    )
    assert ProviderEvidenceKind.PUBLICATION_DATE_TEXT in {
        evidence.kind for evidence in candidate.evidence
    }


def test_malformed_identifier_entries_fail_but_unsupported_types_are_ignored() -> None:
    malformed = (
        "not-an-object",
        {"type": "ISBN_13"},
        {
            "type": "ISBN_13",
            "identifier": "9780306406157",
            "unexpected": "field",
        },
    )
    for identifier in malformed:
        volume = _volume()
        info = volume["volumeInfo"]
        assert isinstance(info, dict)
        info["industryIdentifiers"] = [identifier]
        observation = (
            GoogleBooksMetadataProvider(
                "google_books",
                httpx.Client(
                    transport=httpx.MockTransport(
                        lambda _: httpx.Response(
                            200,
                            headers={"content-type": "application/json"},
                            json={"totalItems": 1, "items": [volume]},  # noqa: B023 - closure is created and consumed within this iteration
                        )
                    )
                ),
                65_536,
            )
            .observe(_lookup())
            .observation
        )
        assert ProviderStatus.MALFORMED == observation.status
        assert () == observation.candidates

    volume = _volume()
    info = volume["volumeInfo"]
    assert isinstance(info, dict)
    identifiers = info["industryIdentifiers"]
    assert isinstance(identifiers, list)
    identifiers.append({"type": "OTHER", "identifier": "synthetic-id"})
    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json={"totalItems": 1, "items": [volume]},
                    )
                )
            ),
            65_536,
        )
        .observe(_lookup())
        .observation
    )
    assert ProviderStatus.CANDIDATES == observation.status


def test_oversized_timeout_and_expired_deadline_fail_closed() -> None:
    oversized = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={
                            "content-type": "application/json",
                            "content-length": "2000",
                        },
                        content=b"{}",
                    )
                )
            ),
            1024,
        )
        .observe(_lookup())
        .observation
    )
    assert ProviderStatus.OVERSIZED == oversized.status

    def timeout(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("synthetic timeout")

    unavailable = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(timeout)),
            65_536,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
        )
        .observe(_lookup())
        .observation
    )
    assert ProviderStatus.UNAVAILABLE == unavailable.status

    requests: list[httpx.Request] = []
    expired = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: (
                        requests.append(request)  # type: ignore[func-returns-value]  # reason: `append(...) or x` deliberately records the request and still yields the response.
                        or httpx.Response(200, json={})
                    )
                )
            ),
            65_536,
        )
        .observe(_lookup(), deadline=0.0)
        .observation
    )
    assert ProviderStatus.INCOMPLETE == expired.status
    assert [] == requests


@pytest.mark.parametrize(
    "payload",
    (
        b"{",
        b'{"totalItems":0,"totalItems":1}',
        json.dumps({"totalItems": "secret-value"}).encode(),
    ),
    ids=("truncated", "duplicate_key", "wrong_type"),
)
def test_malformed_and_duplicate_json_never_escape_as_raw_artifacts(
    payload: bytes,
) -> None:
    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        content=payload,  # noqa: B023 - closure is created and consumed within this iteration
                    )
                )
            ),
            65_536,
        )
        .observe(_lookup())
        .observation
    )
    assert ProviderStatus.MALFORMED == observation.status
    assert "secret-value" not in repr(observation)


def test_undispatched_causes_are_once_per_physical_lookup_and_closed() -> None:
    def provider() -> GoogleBooksMetadataProvider:
        return GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: pytest.fail("undispatched request")
                )
            ),
            65_536,
        )

    aggregate_bytes = provider()
    aggregate_bytes._remaining_response_bytes = 0
    aggregate_bytes_result = aggregate_bytes.observe(_lookup())
    observation = (aggregate_bytes_result).observation
    assert ProviderStatus.INCOMPLETE == observation.status
    assert aggregate_bytes_result.evidence.incomplete_causes is not None
    assert ["aggregate_bytes"] == [
        record.cause.value
        for record in aggregate_bytes_result.evidence.incomplete_causes
    ]

    dispatch_count = provider()
    dispatch_count._attempt_count = 999
    dispatch_count_result = dispatch_count.observe(_lookup())
    assert dispatch_count_result.evidence.incomplete_causes is not None
    assert ["dispatch_count"] == [
        record.cause.value
        for record in dispatch_count_result.evidence.incomplete_causes
    ]

    deadline = provider()
    deadline_result = deadline.observe(_lookup(), deadline=0.0)
    assert deadline_result.evidence.incomplete_causes is not None
    assert ["deadline"] == [
        record.cause.value for record in deadline_result.evidence.incomplete_causes
    ]
    serialized = repr(deadline_result.evidence.incomplete_causes)
    for forbidden in ("credential", "private", "secret", "query", "path"):
        assert forbidden not in serialized


@pytest.mark.parametrize("title", ["Example Book", "Example\u200b Book"])
def test_report_proposal_admission_and_review_packet_replay_google_evidence(
    title: str,
) -> None:
    volume = _volume()
    assert isinstance(volume["volumeInfo"], dict)
    volume["volumeInfo"]["title"] = title
    observation = (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json={"totalItems": 1, "items": [volume]},
                    )
                )
            ),
            65_536,
        )
        .observe(_lookup())
        .observation
    )
    report = MetadataReport.create(
        target=TargetFacts(
            "primary",
            "ebooks",
            "item-1",
            default_target_fields("Example Book"),
        ),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=_lookup().local_claims,
        local_reasons=("opening_matter_isbn",),
        providers=(observation,),
    )
    proposal = evaluate_report(report)
    with tempfile.TemporaryDirectory() as directory:
        repository = open_repository(Path(directory) / "reports.sqlite")
        try:
            repository.publish(report, lambda: True)
            repository.publish_proposal(proposal)
            admitted = json.loads(repository.admit_review_case(proposal))
            case_data = json.loads(
                repository.get_review_case(admitted["review_case_id"])
            )["case"]
            case = ReviewCase.from_json(
                json.dumps(
                    case_data,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                )
            )
            packet = ShadowReviewPacket.create(case, proposal, report)
        finally:
            repository.close()
    serialized = packet.to_json()
    assert "\u200b" not in serialized
    assert "\u200b" not in report.to_json()
    assert MetadataReport.from_json(report.to_json()) == report
    assert observation.status is ProviderStatus.CANDIDATES
    assert "Example Press" in serialized
    assert "2026-Spring" in serialized
    assert not any(
        value["destination"] in {"publishedYear", "publishedDate"}
        for value in packet.proposals
    )
    assert "private-api-key" not in serialized


def test_over_cap_optional_collection_rejects_once_without_member_traversal() -> None:
    counts: list[int] = []
    assert () == __import__(
        "mechanical_librarian.adapters.providers.google_books_metadata",
        fromlist=["_optional_string_list"],
    )._optional_string_list([object()] * 9, 8, counts.append)
    assert [1] == counts


@pytest.mark.parametrize("key", ["title", "subtitle"])
def test_rejection_provenance_preserves_safe_sibling_bytes(key: str) -> None:
    from mechanical_librarian.domain.metadata_report import ProviderClaim

    volume = _volume()
    assert isinstance(volume["volumeInfo"], dict)
    volume["volumeInfo"][key] = "Example\u200b Book"
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"items": [volume], "totalItems": 1})
        )
    ) as client:
        observation = (
            GoogleBooksMetadataProvider("google_books", client, 65_536)
            .observe(_lookup())
            .observation
        )
    assert observation.status is ProviderStatus.CANDIDATES
    candidate = observation.candidates[0]
    kind = ClaimKind.TITLE if key == "title" else ClaimKind.SUBTITLE
    rejected = next(claim for claim in candidate.claims if claim.kind is kind)
    assert rejected.state is FieldState.MALFORMED
    assert rejected.value is None
    expected = ProviderClaim.create(
        provider=observation.provider,
        candidate=candidate.identity,
        kind=kind,
        value=None,
        state=FieldState.MALFORMED,
        scope=rejected.scope,
        applicability=rejected.applicability,
        raw_order=rejected.raw_order,
    )
    assert rejected.reference == expected.reference
    predecessor = json.loads(
        (
            Path(__file__).parents[1] / "fixtures/metadata-report-v46/report-v46.json"
        ).read_text()
    )
    prior = predecessor["providers"][0]["candidates"][0]
    assert candidate.identity == prior["identity"]
    for claim in candidate.claims:
        old = next(
            value for value in prior["claims"] if value["raw_order"] == claim.raw_order
        )
        if claim.kind in {ClaimKind.TITLE, ClaimKind.SUBTITLE}:
            if claim.kind is kind:
                assert claim.reference != old["reference"]
            continue
        data = claim.to_data()
        # The formatted copy joined description claims after v46 (#1995).
        if claim.kind is ClaimKind.DESCRIPTION:
            assert data.pop("formatted") is None
        assert data == old


def test_shared_google_burst_stops_later_lanes_and_work_until_expiry() -> None:

    now = [0.0]
    requests: list[httpx.Request] = []

    def sleep(delay: float) -> None:
        now[0] += delay

    pacer = ProviderRequestPacer(clock=lambda: now[0], sleep=sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            403 if now[0] < 100 else 200,
            json={"error": {"errors": [{"reason": "rateLimitExceeded"}]}}
            if now[0] < 100
            else {"totalItems": 0},
        )

    def observe():
        return GoogleBooksMetadataProvider(
            "google",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            pacer=pacer,
            clock=lambda: now[0],
            sleep=sleep,
        ).observe(_identifier_first_plan())

    first = observe()
    assert len(requests) == 1
    assert first.observation.request_accounting.initial_dispatches == 1
    assert first.observation.request_accounting.undispatched_incomplete == 1
    assert len(first.evidence.attempt_records) == 1
    initial = replace(
        first.observation,
        diagnostics=provider_result_diagnostics(first.observation, first.evidence),
    )
    assert provider_recovery_decision(initial, now=0) == ("burst_throttled", 100)
    now[0] = 18
    held = observe()
    assert len(requests) == 1
    assert held.observation.status is ProviderStatus.RATE_LIMITED
    assert held.observation.accessed_at is None
    assert held.evidence.attempt_records == ()
    assert held.observation.request_accounting.initial_dispatches == 0
    assert held.observation.request_accounting.undispatched_incomplete == 2
    now[0] = 100
    resumed = observe()
    assert resumed.observation.status is ProviderStatus.NO_MATCH
    assert resumed.observation.request_accounting.initial_dispatches == 2
    assert len(requests) == 3


def test_a_spent_daily_quota_stops_later_lanes_and_work_until_the_reset() -> None:
    """One daily answer is the last request before midnight Pacific (#2652)."""
    now = [0.0]
    spent = 3_600.0
    # An hour before midnight Pacific.
    wall = 1_787_900_400.0 - spent
    requests: list[httpx.Request] = []

    def sleep(delay: float) -> None:
        now[0] += delay

    pacer = ProviderRequestPacer(clock=lambda: now[0], sleep=sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return (
            httpx.Response(
                403, json={"error": {"errors": [{"reason": "dailyLimitExceeded"}]}}
            )
            if now[0] < spent
            else httpx.Response(200, json={"totalItems": 0})
        )

    def provider() -> GoogleBooksMetadataProvider:
        return GoogleBooksMetadataProvider(
            "google",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            pacer=pacer,
            clock=lambda: now[0],
            wall_clock=lambda: wall + now[0],
            sleep=sleep,
        )

    def observe() -> ProviderObservation:
        result = provider().observe(_identifier_first_plan())
        return replace(
            result.observation,
            diagnostics=provider_result_diagnostics(
                result.observation, result.evidence
            ),
        )

    def decide(observation: ProviderObservation) -> tuple[str, int | None] | None:
        return provider_recovery_decision(
            observation,
            now=int(wall + now[0]),
            google_burst_remaining=pacer.remaining_burst,
            retry_after_remaining=pacer.retry_after_remaining,
        )

    first = observe()
    assert len(requests) == 1
    assert first.request_accounting.undispatched_incomplete == 1
    assert decide(first) == ("quota_exhausted", 3_600)
    for later in (600.0, 3_599.0):
        now[0] = later
        held = observe()
        assert held.status is ProviderStatus.RATE_LIMITED
        assert held.request_accounting.initial_dispatches == 0
        assert decide(held) == ("quota_exhausted", 3_600 - int(later))
    assert len(requests) == 1
    now[0] = spent
    assert observe().status is ProviderStatus.NO_MATCH
    assert len(requests) == 3


def test_a_lane_held_after_a_sibling_answered_waits_for_the_daily_reset() -> None:
    """Another caller meets the spent quota between two lanes of one book."""
    pacer = ProviderRequestPacer(clock=lambda: 0.0, sleep=lambda _: None)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        pacer.hold_quota(3_600)
        return httpx.Response(200, json={"totalItems": 0})

    result = GoogleBooksMetadataProvider(
        "source",
        httpx.Client(transport=httpx.MockTransport(handler)),
        65_536,
        pacer=pacer,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_787_896_800.0,
    ).observe(_identifier_first_plan())
    observation = replace(
        result.observation,
        diagnostics=provider_result_diagnostics(result.observation, result.evidence),
    )
    assert len(sent) == 1
    assert observation.request_accounting.undispatched_incomplete == 1
    assert provider_recovery_decision(
        observation,
        now=1_787_896_800,
        retry_after_remaining=pacer.retry_after_remaining,
    ) == ("quota_exhausted", 3_600)


def test_an_audiobook_alternative_work_lane_is_never_dispatched_here() -> None:
    """Only Audible asks an alternative title; this adapter suppresses it."""
    plan = alternative_work_plan()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 0},
        )

    observation = (
        GoogleBooksMetadataProvider(
            "google_books", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(plan)
        .observation
    )

    assert requests
    assert not any(
        "Real" in str(request.url) or b"Real" in request.content for request in requests
    )
    assert [None] == [
        next(lane for lane in plan.lanes if lane.identity == value.identity).title_basis
        for value in observation.lanes
    ]
    assert len(requests) == observation.request_accounting.logical_requests


def _series_titled_google_books(
    sent: list[str], *, refuse_first: bool
) -> GoogleBooksMetadataProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.params["q"])
        volume = _volume()
        volume["volumeInfo"]["title"] = "Different Book"
        volume["volumeInfo"].pop("subtitle")
        found = refuse_first and len(sent) == 1
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"totalItems": 1, "items": [volume]} if found else {"totalItems": 0},
        )

    return GoogleBooksMetadataProvider(
        "google_books", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
    )


@pytest.mark.parametrize("refuse_first", (False, True), ids=("empty", "refused"))
def test_a_google_books_ebook_lane_records_every_search_it_sent(
    refuse_first: bool,
) -> None:
    """#1499: an ebook WORK lane that admits nothing keeps its ladder."""
    plan = series_titled_ebook_plan()
    sent: list[str] = []
    observation = (
        _series_titled_google_books(sent, refuse_first=refuse_first)
        .observe(plan)
        .observation
    )

    ladder = work_query_ladder(SERIES_TITLED_EBOOK, (SERIES_TITLED_AUTHOR,))
    assert 2 == len(ladder)
    # A rung whose products admission refused ends the ladder there.
    walked = ladder[:1] if refuse_first else ladder
    assert len(walked) == len(sent)
    assert all(
        f'intitle:"{query.title}"' in value
        for query, value in zip(walked, sent, strict=True)
    )
    (lane,) = (
        lane for lane in observation.lanes if lane.kind is ProviderQueryKind.WORK
    )
    assert ProviderStatus.NO_MATCH is lane.status
    assert (
        tuple(WorkDispatchLineage.from_query(query) for query in walked)
        == lane.exhausted_dispatch
    )
    expected = (
        work_ladder_diagnostics(0, 1) if refuse_first else work_ladder_diagnostics(2, 0)
    )
    assert expected == lane.diagnostics
    assert observation == reloaded(plan, observation)


def _observe_identifiers(identifiers: list[dict[str, str]]):
    volume = _volume()
    info = volume["volumeInfo"]
    assert isinstance(info, dict)
    info["industryIdentifiers"] = identifiers
    return (
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json={"totalItems": 1, "items": [volume]},
                    )
                )
            ),
            65_536,
        )
        .observe(_lookup())
        .observation
    )


def test_a_stated_ean_13_outside_978_979_is_skipped_not_fatal() -> None:
    # A product code with a valid EAN-13 check digit is no ISBN (#2452): it
    # costs only that value, never the volume (#2429).
    observation = _observe_identifiers(
        [
            {"type": "ISBN_13", "identifier": "9780306406157"},
            {"type": "ISBN_13", "identifier": "1234567890128"},
        ]
    )

    assert ProviderStatus.CANDIDATES == observation.status
    (candidate,) = observation.candidates
    assert ["9780306406157"] == [
        claim.value for claim in candidate.claims if claim.kind is ClaimKind.ISBN
    ]


def test_a_stated_isbn_with_a_wrong_check_digit_is_a_malformed_claim() -> None:
    # Unlike an EAN-13, it is kept as a malformed claim and costs only itself
    # (#2734).
    observation = _observe_identifiers(
        [
            {"type": "ISBN_13", "identifier": "9780306406157"},
            {"type": "ISBN_13", "identifier": "9780306406158"},
        ]
    )

    assert ProviderStatus.CANDIDATES == observation.status
    (candidate,) = observation.candidates
    assert [
        ("9780306406157", FieldState.VALID),
        (None, FieldState.MALFORMED),
    ] == [
        (claim.value, claim.state)
        for claim in candidate.claims
        if claim.kind is ClaimKind.ISBN
    ]


def _answered(
    answer: dict[str, object],
    status_code: int = 200,
    *,
    plan: MetadataDiscoveryPlan | None = None,
    requests: list[httpx.Request] | None = None,
    now: float = 1_787_875_200.0,
) -> ProviderResult:
    """Observe one plan, its ISBN lane first, with every request answered alike."""

    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        return httpx.Response(status_code, json=answer)

    return GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(transport=httpx.MockTransport(handler)),
        65_536,
        clock=lambda: 0.0,
        wall_clock=lambda: now,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    ).observe(_identifier_first_plan() if plan is None else plan)


def _stating(**members: object) -> dict[str, object]:
    """One answer holding the synthetic volume with these members restated."""
    stated = _volume()
    info = stated["volumeInfo"]
    assert isinstance(info, dict)
    info.update(members)
    return {"totalItems": 1, "items": [stated]}


def _without(member: str) -> dict[str, object]:
    stated = _volume()
    info = stated["volumeInfo"]
    assert isinstance(info, dict)
    del info[member]
    return {"totalItems": 1, "items": [stated]}


def _only_candidate(result: ProviderResult) -> ProviderCandidate:
    (candidate,) = result.observation.candidates
    return candidate


def _lane_status(
    observation: ProviderObservation, kind: ProviderQueryKind
) -> ProviderStatus:
    (lane,) = (lane for lane in observation.lanes if lane.kind is kind)
    return lane.status


def _rejections(result: ProviderResult) -> int:
    """How many optional members this observation dropped and counted."""
    return sum(
        value.count
        for value in result.observation.diagnostics
        if value.category is FailureCategory.SCHEMA_CONSTRUCTION
    )


@pytest.mark.parametrize(
    ("member", "stated", "kind", "expected", "rejected"),
    (
        ("pageCount", 321, ProviderEvidenceKind.PAGE_COUNT, ("321",), 0),
        ("pageCount", 100_000, ProviderEvidenceKind.PAGE_COUNT, ("100000",), 0),
        ("pageCount", 100_001, ProviderEvidenceKind.PAGE_COUNT, (), 1),
        ("printType", "MAGAZINE", ProviderEvidenceKind.PHYSICAL_FORMAT, (), 0),
        ("printType", "ALL", ProviderEvidenceKind.PHYSICAL_FORMAT, (), 0),
        ("printType", "SCROLL", ProviderEvidenceKind.PHYSICAL_FORMAT, (), 1),
        (
            "categories",
            ["Synthetic fiction", 7],
            ProviderEvidenceKind.SUBJECT,
            ("Synthetic fiction",),
            1,
        ),
    ),
    ids=(
        "pages",
        "most_pages",
        "too_many_pages",
        "magazine",
        "all_print_types",
        "unknown_print_type",
        "unreadable_category",
    ),
)
def test_optional_volume_evidence_is_kept_or_counted_once(
    member: str,
    stated: object,
    kind: ProviderEvidenceKind,
    expected: tuple[str, ...],
    rejected: int,
) -> None:
    result = _answered(_stating(**{member: stated}))

    assert expected == tuple(
        value.value for value in _only_candidate(result).evidence if value.kind is kind
    )
    assert rejected == _rejections(result)


def test_a_volume_with_no_categories_is_not_a_rejection() -> None:
    result = _answered(_without("categories"))

    assert ProviderEvidenceKind.SUBJECT not in {
        value.kind for value in _only_candidate(result).evidence
    }
    assert 0 == _rejections(result)


def test_a_volume_with_no_authors_states_an_absent_author() -> None:
    candidate = _only_candidate(_answered(_without("authors")))

    assert [("author", None, FieldState.ABSENT)] == [
        (claim.role, claim.value, claim.state)
        for claim in candidate.claims
        if claim.kind is ClaimKind.CREATOR
    ]


def test_a_description_that_is_not_text_is_malformed_rather_than_absent() -> None:
    candidate = _only_candidate(_answered(_stating(description=7)))

    assert [FieldState.MALFORMED] == [
        claim.state for claim in candidate.claims if claim.kind is ClaimKind.DESCRIPTION
    ]


@pytest.mark.parametrize(
    "answer",
    (
        _stating(
            industryIdentifiers=[{"type": "ISBN_13", "identifier": "9780306406157"}] * 9
        ),
        {"totalItems": 1, "items": [{**_volume(), "unexpected": "member"}]},
    ),
    ids=("too_many_identifiers", "unexpected_member"),
)
def test_a_volume_of_the_wrong_shape_fails_the_whole_answer(
    answer: dict[str, object],
) -> None:
    observation = _answered(answer).observation

    assert ProviderStatus.MALFORMED is _lane_status(observation, ProviderQueryKind.ISBN)
    assert () == observation.candidates


def test_an_isbn_answer_without_that_isbn_is_no_match() -> None:
    other = [{"type": "ISBN_13", "identifier": "9780140328721"}]
    observation = _answered(_stating(industryIdentifiers=other)).observation

    assert ProviderStatus.NO_MATCH is _lane_status(observation, ProviderQueryKind.ISBN)


def test_an_isbn_answer_keeps_five_volumes() -> None:
    volumes = [_volume(f"volume_{index}") for index in range(5)]
    observation = _answered({"totalItems": 5, "items": volumes}).observation

    assert [f"google-books-volume-volume_{index}" for index in range(5)] == [
        candidate.identity for candidate in observation.candidates
    ]


def test_a_malformed_work_answer_ends_the_lane_as_malformed() -> None:
    requests: list[httpx.Request] = []
    observation = _answered(
        {"totalItems": 1, "items": [{"id": "bad"}]},
        plan=series_titled_ebook_plan(),
        requests=requests,
    ).observation

    assert ProviderStatus.MALFORMED is _lane_status(observation, ProviderQueryKind.WORK)
    assert 1 == len(requests)


def test_a_work_answer_counts_the_members_it_drops() -> None:
    result = _answered(_stating(unexpected="member"), plan=series_titled_ebook_plan())

    assert 1 == _rejections(result)


def test_every_request_asks_for_whole_book_records_unencoded() -> None:
    requests: list[httpx.Request] = []
    _answered({"totalItems": 0}, requests=requests)

    assert requests
    assert {("books", "full", "0", "identity")} == {
        (
            request.url.params.get("printType"),
            request.url.params.get("projection"),
            request.url.params.get("startIndex"),
            request.headers.get("accept-encoding"),
        )
        for request in requests
    }


def test_a_reasonless_error_beside_a_burst_reason_does_not_hide_it() -> None:
    result = _answered(
        {
            "error": {
                "errors": [
                    {"domain": "usageLimits"},
                    "not an error",
                    {"reason": "rateLimitExceeded"},
                ]
            }
        },
        403,
    )

    assert ProviderStatus.RATE_LIMITED is result.observation.status
    assert result.evidence.attempt_records is not None
    assert {"burst_throttled"} == {
        record.category for record in result.evidence.attempt_records
    }


@pytest.mark.parametrize(
    ("status_code", "reason", "category"),
    (
        (403, "keyInvalid", "http_403"),
        (403, "forbidden", "http_403"),
        (500, "backendError", "http_500"),
    ),
    ids=("invalid_key", "forbidden", "server_failure"),
)
def test_a_failed_request_is_recorded_under_its_http_status(
    status_code: int, reason: str, category: str
) -> None:
    result = _answered({"error": {"errors": [{"reason": reason}]}}, status_code)

    assert result.evidence.attempt_records is not None
    assert {category} == {record.category for record in result.evidence.attempt_records}


def test_a_spent_daily_quota_waits_until_the_next_pacific_midnight() -> None:
    # 23:00 on 30 June 2026 in Pacific daylight time.
    result = _answered(
        {"error": {"errors": [{"reason": "dailyLimitExceeded"}]}},
        403,
        now=1_782_885_600.0,
    )

    assert result.evidence.attempt_records is not None
    assert {3_600.0} == {
        record.delay_seconds for record in result.evidence.attempt_records
    }
