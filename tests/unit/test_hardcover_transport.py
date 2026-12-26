"""Hardcover transport: query shape, typed GraphQL failure, retry
authority, shared pacing, and deadline and attempt bounds.
"""

from __future__ import annotations

import gzip
import json
import threading
import time
from dataclasses import replace
from typing import cast

import httpx
import pytest

import mechanical_librarian.adapters.providers.hardcover_metadata as hardcover_metadata
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
    HardcoverPacer,
)
from mechanical_librarian.adapters.providers.retry_safety import (
    IN_REQUEST_RETRY_AFTER_SECONDS,
)
from mechanical_librarian.application.failure_diagnostics import (
    provider_attempt_diagnostics,
    provider_result_diagnostics,
)
from mechanical_librarian.application.metadata_report import (
    MetadataLookup,
    TargetSnapshot,
    metadata_discovery_plan,
)
from mechanical_librarian.application.provider_recovery_policy import (
    provider_recovery_decision,
)
from mechanical_librarian.domain.cover_evidence import CoverContextField
from mechanical_librarian.domain.epub_inspection import DatePrecision
from mechanical_librarian.domain.failure_diagnostics import FailureCategory
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    LocalClaim,
    ProviderEvidenceKind,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetField,
    TargetFieldState,
    default_target_fields,
)
from mechanical_librarian.domain.owner_link import (
    OwnerSearchFailure,
    OwnerSearchLane,
    OwnerSearchQuery,
)
from tests.support.google_books import identifier_first_plan
from tests.support.hardcover_evidence import (
    HostileEncodedProviderStream,
    InterruptedProviderStream,
    hardcover_answer,
    hardcover_envelope,
    isbn_claim,
    isbn_lookup,
    title_claim,
    work_lookup,
)


@pytest.mark.parametrize(
    "lexical",
    (
        "2024",
        "2024-03",
        "2024-03-05",
        "2024-03-05T10:30:00-04:00",
    ),
    ids=("year", "year_month", "full_date", "offset_timestamp"),
)
def test_hardcover_publication_field_preserves_supported_precision(
    lexical: str,
) -> None:
    assert (FieldState.VALID, lexical) == hardcover_metadata._field(
        ClaimKind.PUBLICATION_DATE,
        lexical,
    )


@pytest.mark.parametrize(
    ("stated", "expected"),
    (
        ("0-8044-2957-X", (FieldState.VALID, "080442957X")),
        ("0306406153", (FieldState.MALFORMED, None)),
        # Its digits still sum to a multiple of 11 with the X read as ten.
        ("0306X00003", (FieldState.MALFORMED, None)),
    ),
    ids=("x_check_digit", "wrong_check_digit", "x_inside"),
)
def test_a_hardcover_isbn_10_is_kept_only_with_its_own_check_digit(
    stated: str, expected: tuple[FieldState, str | None]
) -> None:
    assert expected == hardcover_metadata._field(ClaimKind.ISBN, stated)


@pytest.mark.parametrize(
    ("supplied", "stated", "precision"),
    (
        # January 1 stands for an unknown month and day (#2218).
        ("2015-01-01", "2015", DatePrecision.YEAR),
        ("2015-01-02", "2015-01-02", DatePrecision.DAY),
        ("2015-02-01", "2015-02-01", DatePrecision.DAY),
    ),
)
def test_a_january_first_release_date_states_its_year_alone(
    supplied: str, stated: str, precision: DatePrecision
) -> None:
    """The edition's claim, its book's evidence and both covers read it alike."""
    payload = hardcover_envelope(
        [
            {
                "id": 1,
                "book_id": 1,
                "isbn_13": "9780306406157",
                "title": "Edition title",
                "release_date": supplied,
                "image": {"url": "https://assets.hardcover.app/edition/1.jpg"},
            }
        ],
        [
            {
                "id": 1,
                "title": "Work title",
                "release_date": supplied,
                "image": {"url": "https://assets.hardcover.app/book/1.jpg"},
            }
        ],
    )
    result = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload))
        ),
        65_536,
    ).observe(isbn_lookup((isbn_claim(),)))
    (candidate,) = result.observation.candidates
    (claim,) = (
        claim for claim in candidate.claims if claim.kind is ClaimKind.PUBLICATION_DATE
    )
    assert (stated, precision, supplied) == (
        claim.value,
        claim.date_precision,
        claim.date_lexical,
    )
    (evidence,) = (
        value
        for value in candidate.evidence
        if value.kind is ProviderEvidenceKind.FIRST_PUBLICATION_DATE
    )
    assert (stated, precision, supplied) == (
        evidence.date_normalized,
        evidence.date_precision,
        evidence.value,
    )
    assert [stated, stated] == [
        context.value
        for cover in result.cover_descriptors
        if cover.provenance is not None
        for context in cover.provenance.context
        if context.field is CoverContextField.PUBLICATION_DATE
    ]


def test_rich_schema_query_and_field_order_are_closed() -> None:
    captured: list[dict[str, object]] = []
    payload = hardcover_envelope(
        [
            {
                "id": 1,
                "book_id": 1,
                "isbn_10": None,
                "isbn_13": "9780306406157",
                "asin": "b012345678",
                "title": "Edition title",
                "subtitle": "Edition subtitle",
                "release_date": "2026-01-01",
                "publisher": {"id": 2, "name": "Example Press", "parent_id": 9},
                "language": {
                    "id": 3,
                    "code2": "en",
                    "code3": "eng",
                    "language": "English",
                },
                "contributions": [
                    {
                        "id": 7,
                        "contribution": "Author",
                        "author": {"id": 4, "name": "Ada Example"},
                    }
                ],
            }
        ],
        [
            {
                "id": 1,
                "title": "Work title",
                "description": "Description",
                "contributions": [
                    {
                        "id": 8,
                        "contribution": "Translator",
                        "author": {"id": 4, "name": "Ada Example"},
                    }
                ],
                "book_series": [
                    {"id": 9, "position": "1", "series": {"id": 5, "name": "Series"}}
                ],
                "taggings": [{"id": 10, "tag": {"id": 6, "tag": "Speculative"}}],
            }
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200, headers={"content-type": "application/json"}, json=payload
        )

    observation = (
        HardcoverMetadataProvider(
            "catalogue", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(isbn_lookup((isbn_claim(), title_claim())))
        .observation
    )
    assert observation.status == ProviderStatus.CANDIDATES
    claims = observation.candidates[0].claims
    assert "B012345678" == next(
        claim.value for claim in claims if claim.kind is ClaimKind.ASIN
    )
    assert {"ebook"} == {
        claim.applicability
        for claim in claims
        if claim.kind in {ClaimKind.ASIN, ClaimKind.SUBTITLE}
    }
    assert [claim.raw_order for claim in claims] == list(range(len(claims)))
    assert {claim.kind for claim in claims} == {
        ClaimKind.TITLE,
        ClaimKind.SUBTITLE,
        ClaimKind.ISBN,
        ClaimKind.ASIN,
        ClaimKind.PUBLICATION_DATE,
        ClaimKind.PUBLISHER,
        ClaimKind.IMPRINT,
        ClaimKind.LANGUAGE,
        ClaimKind.CREATOR,
        ClaimKind.CONTRIBUTOR,
        ClaimKind.DESCRIPTION,
        ClaimKind.SERIES,
        ClaimKind.SERIES_SEQUENCE,
        ClaimKind.TAG,
        ClaimKind.GENRE,
    }
    assert (
        next(claim.scope for claim in claims if claim.kind is ClaimKind.PUBLISHER)
        == ClaimScope.EDITION
    )
    assert "parent_id" not in {
        claim.value for claim in claims if claim.value is not None
    }
    query = cast("str", captured[0]["query"])
    assert "contributions(order_by:{id:asc},limit:17)" in query
    assert "taggings(order_by:{id:asc},limit:33)" in query


@pytest.mark.parametrize(
    "lookup",
    (isbn_lookup((isbn_claim(),)), work_lookup()),
    ids=("isbn", "work"),
)
def test_hardcover_operations_keep_relationship_selections_within_depth_three(
    lookup: MetadataLookup,
) -> None:
    captured: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_answer(request, [], []),
        )

    captured.clear()
    observation = (
        HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
        )
        .observe(lookup)
        .observation
    )
    assert ProviderStatus.NO_MATCH == observation.status
    operation = captured[0]
    query = cast("str", operation["query"])
    assert (
        "taggings(order_by:{id:asc},limit:33){id tag{id tag tag_category"
    ) not in query
    assert "taggings(order_by:{id:asc},limit:33){id tag_id}" in query
    assert "tags:tags(" in query
    assert "{id tag tag_category{id category}}" in query
    if lookup.kind is ProviderQueryKind.ISBN:
        assert {"isbns": ["9780306406157"]} == operation["variables"]
    else:
        assert {
            "authors": ["Ada Example"],
            "titles": ["Current title", "Current Title", "current title"],
        } == operation["variables"]


_DEPTH_LIMIT_ERROR = {
    "message": "query exceeds the provider depth limit",
    "extensions": {
        "code": "validation-failed",
        "path": "$.selectionSet.books.selectionSet",
    },
}


@pytest.mark.parametrize(
    "payload",
    (
        {"errors": [_DEPTH_LIMIT_ERROR]},
        {
            "data": hardcover_envelope(
                [
                    {
                        "id": 1,
                        "book_id": 1,
                        "isbn_10": None,
                        "isbn_13": "9780306406157",
                    }
                ],
                [{"id": 1, "title": "Current title"}],
            )["data"],
            "errors": [_DEPTH_LIMIT_ERROR],
        },
    ),
    ids=("errors_only", "data_beside_errors"),
)
def test_http_success_graphql_errors_are_typed_before_data(
    payload: dict[str, object],
) -> None:
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request, value=payload: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=value,
                )
            )
        ),
        65_536,
    )
    provider_result = provider.observe(isbn_lookup((isbn_claim(), title_claim())))
    observation = (provider_result).observation
    assert ProviderStatus.UNAVAILABLE == observation.status
    assert () == observation.candidates
    assert () == provider_result.cover_descriptors


def test_graphql_error_envelope_bounds_are_closed_and_do_not_leak() -> None:
    def observe(payload: object) -> ProviderObservation:
        return (
            HardcoverMetadataProvider(
                "catalogue",
                httpx.Client(
                    transport=httpx.MockTransport(
                        lambda request: httpx.Response(
                            200,
                            headers={"content-type": "application/json"},
                            content=(
                                payload
                                if type(payload) is bytes
                                else json.dumps(payload).encode()
                            ),
                        )
                    )
                ),
                65_536,
            )
            .observe(isbn_lookup((isbn_claim(),)))
            .observation
        )

    exact_message = "x" * hardcover_metadata.MAX_GRAPHQL_ERROR_MESSAGE_CHARACTERS
    for errors in (
        [{"message": exact_message}],
        [{"message": "declared"}] * hardcover_metadata.MAX_GRAPHQL_ERRORS,
        [
            {
                "message": "Authorization: Bearer synthetic-private-token",
                "locations": [{"line": 1, "column": 2}],
                "path": ["books", 0],
                "extensions": {
                    "code": "validation-failed",
                    "path": "$.selectionSet.books",
                },
            }
        ],
    ):
        observation = observe({"errors": errors})
        assert ProviderStatus.UNAVAILABLE == observation.status
        assert () == observation.candidates
        assert "synthetic-private-token" not in repr(observation)

    malformed: tuple[object, ...] = (
        {"errors": []},
        {"errors": [{"message": "x" * (len(exact_message) + 1)}]},
        {
            "errors": [{"message": "declared"}]
            * (hardcover_metadata.MAX_GRAPHQL_ERRORS + 1)
        },
        {"errors": [{"message": "declared", "unexpected": True}]},
        {"errors": [{"message": "declared", "extensions": {"nested": {}}}]},
        b'{"errors":[{"message":"\xff"}]}',
        b'{"errors":',
    )
    for payload in malformed:
        observation = observe(payload)
        assert ProviderStatus.MALFORMED == observation.status
        assert () == observation.candidates


def test_graphql_error_transport_timeout_and_expired_deadline_are_unavailable() -> None:
    timed_out = (
        HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: (_ for _ in ()).throw(
                        httpx.ReadTimeout("synthetic timeout")
                    )
                )
            ),
            65_536,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
        )
        .observe(isbn_lookup((isbn_claim(),)))
        .observation
    )
    assert ProviderStatus.UNAVAILABLE == timed_out.status

    requests: list[httpx.Request] = []
    expired = (
        HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: (
                        requests.append(request)  # type: ignore[func-returns-value]  # reason: `append(...) or x` deliberately records the request and still yields the response.
                        or httpx.Response(500)
                    )
                )
            ),
            65_536,
        )
        .observe(isbn_lookup((isbn_claim(),)), deadline=0)
        .observation
    )
    assert ProviderStatus.INCOMPLETE == expired.status
    assert [] == requests


@pytest.mark.parametrize(
    "headers",
    (
        {"content-type": "application/json"},
        {"content-type": "text/html"},
        {"content-type": "application/json", "content-encoding": "gzip"},
    ),
    ids=("json", "foreign_media_type", "non_identity_encoding"),
)
def test_an_empty_success_body_is_unavailable_before_its_shape_is_judged(
    headers: dict[str, str],
) -> None:
    result = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers=headers, stream=httpx.ByteStream(b"")
                )
            )
        ),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    ).observe(isbn_lookup((isbn_claim(),)))

    assert ProviderStatus.UNAVAILABLE == result.observation.status
    assert result.evidence.attempt_records is not None
    assert [("provider_failure", "terminal")] == [
        (record.category, record.outcome) for record in result.evidence.attempt_records
    ]


def test_hardcover_retries_declared_transients_with_exact_authority() -> None:
    for status_code in (500, 502, 503, 504):
        responses = [
            httpx.Response(
                status_code,
                headers={"retry-after": "60"},
            ),
            httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json=hardcover_envelope([], []),
            ),
        ]
        delays: list[float] = []
        provider = HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(
                transport=httpx.MockTransport(lambda _, values=responses: values.pop(0))
            ),
            65_536,
            sleep=delays.append,
            jitter=lambda: 0.0,
        )
        provider_result = provider.observe(isbn_lookup((isbn_claim(),)))
        assert ProviderStatus.NO_MATCH == (provider_result).observation.status
        assert ([60.0] if status_code == 503 else [1.0]) == delays
        assert provider_result.evidence.attempt_records is not None
        assert 2 == len(provider_result.evidence.attempt_records)

    dispatches = 0

    def unavailable(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        return httpx.Response(503, headers={"retry-after": "7"})

    exhausted = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(unavailable)),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    exhausted_result = exhausted.observe(isbn_lookup((isbn_claim(),)))
    assert ProviderStatus.UNAVAILABLE == (exhausted_result).observation.status
    assert 3 == dispatches
    assert exhausted_result.evidence.attempt_records is not None
    assert "exhausted" == exhausted_result.evidence.attempt_records[-1].outcome
    assert exhausted_result.evidence.attempt_records is not None
    assert 7.0 == exhausted_result.evidence.attempt_records[-1].delay_seconds


@pytest.mark.parametrize("prior_failures", range(3), ids=("none", "one", "two"))
def test_hardcover_recovers_at_every_permitted_retry_ordinal(
    prior_failures: int,
) -> None:
    responses = [httpx.Response(503) for _ in range(prior_failures)]
    responses.append(
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_envelope([], []),
        )
    )
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(lambda _, values=responses: values.pop(0))
        ),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    provider_result = provider.observe(isbn_lookup((isbn_claim(),)))
    assert ProviderStatus.NO_MATCH == (provider_result).observation.status
    assert provider_result.evidence.attempt_records is not None
    assert prior_failures + 1 == len(provider_result.evidence.attempt_records)
    assert provider_result.evidence.attempt_records is not None
    assert ["retry"] * prior_failures + ["response_received"] == [
        record.outcome for record in provider_result.evidence.attempt_records
    ]


def test_hardcover_charges_error_bodies_before_status_retry() -> None:
    oversized_calls = 0

    def oversized(_: httpx.Request) -> httpx.Response:
        nonlocal oversized_calls
        oversized_calls += 1
        return httpx.Response(503, content=b"x" * 2_000)

    oversized_provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(oversized)),
        1_024,
        sleep=lambda _: pytest.fail("oversized body must not retry"),
    )
    assert (
        ProviderStatus.OVERSIZED
        == (oversized_provider.observe(isbn_lookup((isbn_claim(),)))).observation.status
    )
    assert 1 == oversized_calls
    assert 0 == oversized_provider._remaining_response_bytes

    success = httpx.Response(
        200,
        headers={"content-type": "application/json"},
        json=hardcover_envelope([], []),
    )
    control = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(lambda _: success)),
        1_024,
    )
    assert (
        ProviderStatus.NO_MATCH
        == (control.observe(isbn_lookup((isbn_claim(),)))).observation.status
    )
    responses = [
        httpx.Response(503, stream=InterruptedProviderStream()),
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_envelope([], []),
        ),
    ]
    interrupted = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(lambda _: responses.pop(0))),
        1_024,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    assert (
        ProviderStatus.NO_MATCH
        == (interrupted.observe(isbn_lookup((isbn_claim(),)))).observation.status
    )
    assert (
        control._remaining_response_bytes - 1 == interrupted._remaining_response_bytes
    )
    for raw_body in (gzip.compress(b"error"), b"not-gzip"):
        calls = 0

        def encoded_error(_: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            return httpx.Response(
                503,
                headers={"content-encoding": "gzip"},
                stream=HostileEncodedProviderStream(raw_body),  # noqa: B023 - closure is created and consumed within this iteration
            )

        encoded = HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(transport=httpx.MockTransport(encoded_error)),
            1_024,
            sleep=lambda _: pytest.fail("non-identity encoding must not retry"),
        )
        assert (
            ProviderStatus.MALFORMED
            == (encoded.observe(isbn_lookup((isbn_claim(),)))).observation.status
        )
        assert 1 == calls
        assert 1_024 * 9 - len(raw_body) == encoded._remaining_response_bytes

    for decoded_body in (b"error", b"not-gzip"):
        response = httpx.Response(503, content=decoded_body)
        response.headers["content-encoding"] = "gzip"
        encoded = HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(
                transport=httpx.MockTransport(lambda _: response)  # noqa: B023 - closure is created and consumed within this iteration
            ),
            1_024,
            sleep=lambda _: pytest.fail(
                "preloaded non-identity response must not retry"
            ),
        )
        assert (
            ProviderStatus.MALFORMED
            == (encoded.observe(isbn_lookup((isbn_claim(),)))).observation.status
        )
        assert 1_024 * 9 == encoded._remaining_response_bytes


def test_hardcover_429_retries_only_valid_retry_after_and_graphql_never() -> None:
    responses = [
        httpx.Response(429, headers={"retry-after": "2"}),
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_envelope([], []),
        ),
    ]
    delays: list[float] = []
    recovered = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(lambda _: responses.pop(0))),
        65_536,
        sleep=delays.append,
    )
    assert (
        ProviderStatus.NO_MATCH
        == (recovered.observe(isbn_lookup((isbn_claim(),)))).observation.status
    )
    assert [2.0] == delays

    for retry_after in (None, "61", "2, 3"):
        calls = 0

        def rate_limited(_: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            headers = (
                {}
                if retry_after is None  # noqa: B023 - closure is created and consumed within this iteration
                else {"retry-after": retry_after}  # noqa: B023 - closure is created and consumed within this iteration
            )
            return httpx.Response(429, headers=headers)

        provider = HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(transport=httpx.MockTransport(rate_limited)),
            65_536,
            sleep=lambda _: pytest.fail("invalid 429 must not retry"),
        )
        assert (
            ProviderStatus.RATE_LIMITED
            == (provider.observe(isbn_lookup((isbn_claim(),)))).observation.status
        )
        assert 1 == calls

    graphql_calls = 0

    def graphql_error(_: httpx.Request) -> httpx.Response:
        nonlocal graphql_calls
        graphql_calls += 1
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json={"errors": [{"message": "declared"}]},
        )

    graphql = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(graphql_error)),
        65_536,
        sleep=lambda _: pytest.fail("GraphQL errors must not retry"),
    )
    graphql_result = graphql.observe(isbn_lookup((isbn_claim(),)))
    assert ProviderStatus.UNAVAILABLE == (graphql_result).observation.status
    assert 1 == graphql_calls
    assert graphql_result.evidence.attempt_records is not None
    assert (
        "provider_declared_error" == graphql_result.evidence.attempt_records[0].category
    )
    assert graphql_result.evidence.attempt_records is not None
    assert "terminal" == graphql_result.evidence.attempt_records[0].outcome


@pytest.mark.parametrize(
    ("headers", "category", "delay"),
    (
        (
            {"ratelimit": '"free";r=0;t=30, "daily";r=4999;t=80000'},
            "burst_throttled",
            30.0,
        ),
        (
            {"ratelimit": '"free";r=9;t=1, "daily";r=0;t=70000'},
            "quota_exhausted",
            70_000.0,
        ),
        # The form Hardcover documents for a spent day: the plan's entry is
        # left out (#2652).
        ({"ratelimit": '"daily";r=0;t=70000'}, "quota_exhausted", 70_000.0),
        (
            {
                "x-ratelimit-remaining": "0",
                "x-ratelimit-reset": "1030",
                "x-ratelimit-daily-remaining": "4999",
                "x-ratelimit-daily-reset": "80000",
            },
            "burst_throttled",
            30.0,
        ),
        (
            {
                "x-ratelimit-remaining": "9",
                "x-ratelimit-reset": "1030",
                "x-ratelimit-daily-remaining": "0",
                "x-ratelimit-daily-reset": "71000",
            },
            "quota_exhausted",
            70_000.0,
        ),
        pytest.param(
            {"ratelimit": '"free";r=0;t=30, "daily";r=1;t=80000'},
            "burst_throttled",
            30.0,
            id="burst_with_one_request_left_today",
        ),
        pytest.param(
            {"ratelimit": '"free";r=9;t=1, "daily";r=0;t=1'},
            "quota_exhausted",
            1.0,
            id="daily_quota_back_in_one_second",
        ),
        pytest.param(
            {
                "x-ratelimit-remaining": "9",
                "x-ratelimit-daily-remaining": "0",
                "x-ratelimit-daily-reset": "87400",
            },
            "quota_exhausted",
            86_400.0,
            id="daily_quota_back_in_a_whole_day",
        ),
    ),
)
def test_hardcover_authoritative_rate_headers_record_exact_evidence(
    headers: dict[str, str], category: str, delay: float
) -> None:
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(429, headers=headers)
            )
        ),
        65_536,
        clock=lambda: 0.0,
        wall_clock=lambda: 1000.0,
        sleep=lambda _: pytest.fail("classified throttling must leave the lane"),
    )
    provider_result = provider.observe(isbn_lookup((isbn_claim(),)), deadline=1.0)
    observation = (provider_result).observation
    assert ProviderStatus.RATE_LIMITED == observation.status
    assert provider_result.evidence.attempt_records is not None
    assert category == provider_result.evidence.attempt_records[-1].category
    assert provider_result.evidence.attempt_records is not None
    assert delay == provider_result.evidence.attempt_records[-1].delay_seconds


@pytest.mark.parametrize(
    "headers",
    (
        {"ratelimit": '"free";r=0;t=30'},
        {"ratelimit": '"daily";r=4999;t=80000'},
        {"ratelimit": '"free";r=4;t=30, "daily";r=4999;t=80000'},
        {"ratelimit": '"free";r=0;t=30;x=1, "daily";r=4999;t=80000'},
        {
            "x-ratelimit-remaining": "0",
            "x-ratelimit-daily-remaining": "4999",
        },
        pytest.param(
            {"ratelimit": '"free";r=none;t=30, "daily";r=4999;t=80000'},
            id="count_is_not_a_number",
        ),
        pytest.param(
            {"ratelimit": ';r=0;t=30, "daily";r=4999;t=80000'},
            id="policy_has_no_name",
        ),
        pytest.param(
            {"ratelimit": 'free";r=0;t=30, "daily";r=4999;t=80000'},
            id="policy_name_is_half_quoted",
        ),
        pytest.param(
            {
                "ratelimit": '"free";r=4;t=30, "daily";r=4999;t=80000, '
                '"daily";r=0;t=70000'
            },
            id="daily_policy_stated_twice",
        ),
        pytest.param(
            {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1030"},
            id="no_daily_count",
        ),
        pytest.param(
            {
                "x-ratelimit-remaining": "9",
                "x-ratelimit-daily-remaining": "0",
            },
            id="daily_quota_without_its_reset",
        ),
        pytest.param(
            {
                "x-ratelimit-remaining": "9",
                "x-ratelimit-daily-remaining": "0",
                "x-ratelimit-daily-reset": "1000",
            },
            id="daily_quota_already_reset",
        ),
    ),
)
def test_hardcover_ambiguous_rate_headers_remain_generic(
    headers: dict[str, str],
) -> None:
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(429, headers=headers)
            )
        ),
        65_536,
        clock=lambda: 0.0,
        wall_clock=lambda: 1000.0,
        sleep=lambda _: pytest.fail("ambiguous throttling must not retry"),
    )
    provider_result = provider.observe(isbn_lookup((isbn_claim(),)), deadline=1.0)
    assert ProviderStatus.RATE_LIMITED == (provider_result).observation.status
    assert provider_result.evidence.attempt_records is not None
    assert "http_429" == provider_result.evidence.attempt_records[-1].category


def test_a_spent_hardcover_daily_quota_stops_later_lanes_and_work() -> None:
    """One daily answer is the last request until the quota renews (#2652)."""
    now = [0.0]
    requests: list[str] = []

    def sleep(delay: float) -> None:
        now[0] += delay

    pacer = HardcoverPacer(clock=lambda: now[0], sleep=sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content)["operationName"])
        return (
            httpx.Response(
                429,
                headers={"ratelimit": '"daily";r=0;t=3600'},
            )
            if now[0] < 3_600
            else httpx.Response(200, json=hardcover_answer(request, [], []))
        )

    def observe() -> ProviderObservation:
        result = HardcoverMetadataProvider(
            "hardcover",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            pacer=pacer,
            clock=lambda: now[0],
            # An hour before midnight UTC.
            wall_clock=lambda: 82_800.0 + now[0],
            sleep=sleep,
        ).observe(identifier_first_plan())
        return replace(
            result.observation,
            diagnostics=provider_result_diagnostics(
                result.observation, result.evidence
            ),
        )

    def decide(observation: ProviderObservation) -> tuple[str, int | None] | None:
        return provider_recovery_decision(
            replace(observation, authority="hardcover"),
            now=82_800 + int(now[0]),
            retry_after_remaining=pacer.retry_after_remaining,
        )

    first = observe()
    assert len(first.lanes) == 2
    assert ["MetadataEvidenceByIsbn"] == requests
    # The lane the hold stopped states no failure of its own, so the exact
    # daily evidence beside it still names the reset.
    assert decide(first) == ("quota_exhausted", 3_600)
    now[0] = 600
    held = observe()
    assert held.status is ProviderStatus.RATE_LIMITED
    assert held.request_accounting.initial_dispatches == 0
    assert decide(held) == ("quota_exhausted", 3_000)
    # Cover images are not counted in the quota and keep their own clock.
    assert pacer.asset_wait()
    assert len(requests) == 1
    now[0] = 3_600
    assert observe().status is ProviderStatus.NO_MATCH
    assert len(requests) == 3


@pytest.mark.parametrize("late", (0, 1, 2, 119, 600))
def test_a_quota_met_just_before_the_reset_is_due_however_late_it_is_read(
    late: int,
) -> None:
    now = [0.0]
    pacer = HardcoverPacer(clock=lambda: now[0], sleep=lambda _: None)
    result = HardcoverMetadataProvider(
        "hardcover",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(429, headers={"ratelimit": '"daily";r=0;t=1'})
            )
        ),
        65_536,
        pacer=pacer,
        clock=lambda: now[0],
        wall_clock=lambda: 86_399.0 + now[0],
    ).observe(identifier_first_plan())
    now[0] = late
    assert provider_recovery_decision(
        replace(
            result.observation,
            authority="hardcover",
            diagnostics=provider_result_diagnostics(
                result.observation, result.evidence
            ),
        ),
        now=86_399 + late,
        retry_after_remaining=pacer.retry_after_remaining,
    ) == ("quota_exhausted", 1)


@pytest.mark.parametrize("lane", ("title_authors", "isbn"))
def test_an_owner_search_that_meets_the_spent_quota_holds_preparation(
    lane: OwnerSearchLane,
) -> None:
    pacer = HardcoverPacer(clock=lambda: 0.0)
    answer = HardcoverMetadataProvider(
        "hardcover",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    429,
                    headers={"ratelimit": '"daily";r=0;t=3600'},
                )
            )
        ),
        65_536,
        pacer=pacer,
        clock=lambda: 0.0,
        wall_clock=lambda: 1000.0,
    ).owner_search(
        OwnerSearchQuery(lane, title="Title", authors=("Author",))
        if lane == "title_authors"
        else OwnerSearchQuery(lane, isbn="9780306406157"),
        deadline=10.0,
    )
    assert answer.failure is OwnerSearchFailure.QUOTA_EXHAUSTED
    assert pacer.retry_after_remaining("quota_exhausted") == 3_600


def test_a_lane_held_after_a_sibling_answered_waits_for_the_daily_reset() -> None:
    """Another caller meets the spent quota between two lanes of one book."""
    pacer = HardcoverPacer(clock=lambda: 0.0, sleep=lambda _: None)
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        pacer.hold_quota(3_600)
        return httpx.Response(200, json=hardcover_answer(request, [], []))

    result = HardcoverMetadataProvider(
        "source",
        httpx.Client(transport=httpx.MockTransport(handler)),
        65_536,
        pacer=pacer,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_787_896_800.0,
    ).observe(identifier_first_plan())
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


@pytest.mark.parametrize(
    ("headers", "waited"),
    (
        (
            {"retry-after": str(IN_REQUEST_RETRY_AFTER_SECONDS)},
            float(IN_REQUEST_RETRY_AFTER_SECONDS),
        ),
        ({"ratelimit": '"free";r=0;t=30, "daily";r=4999;t=80000'}, 30.0),
    ),
    ids=("longest_retry_after", "burst_standing"),
)
def test_hardcover_waits_out_a_short_throttle_and_asks_again(
    headers: dict[str, str], waited: float
) -> None:
    responses = [
        httpx.Response(429, headers=headers),
        httpx.Response(200, json=hardcover_envelope([], [])),
    ]
    delays: list[float] = []
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(lambda _: responses.pop(0))),
        65_536,
        clock=lambda: 0.0,
        wall_clock=lambda: 1000.0,
        sleep=delays.append,
    )
    observation = provider.observe(isbn_lookup((isbn_claim(),))).observation
    assert ProviderStatus.NO_MATCH is observation.status
    assert [waited] == delays


@pytest.mark.parametrize(
    ("code", "status"),
    ((401, ProviderStatus.AUTHENTICATION), (403, ProviderStatus.AUTHORIZATION)),
)
def test_a_refused_hardcover_key_is_reported_as_authentication_alone(
    code: int, status: ProviderStatus
) -> None:
    result = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(code))),
        65_536,
    ).observe(isbn_lookup((isbn_claim(),)))
    assert status is result.observation.status
    assert [(FailureCategory.AUTHENTICATION, False, 1)] == [
        (value.category, value.retryable, value.count)
        for value in provider_attempt_diagnostics(
            result.evidence.attempt_records, status=status.value
        )
    ]


def test_hardcover_pacer_shares_one_second_dispatch_starts() -> None:
    now = [0.0]
    delays: list[float] = []

    def sleep(delay: float) -> None:
        delays.append(delay)
        now[0] += delay

    pacer = HardcoverPacer(clock=lambda: now[0], sleep=sleep)
    assert pacer.wait(deadline=None)
    assert pacer.wait(deadline=None)
    assert [1.0] == delays
    assert not pacer.wait(deadline=now[0] + 1.0)
    assert [1.0] == delays


def test_hardcover_pacer_serializes_concurrent_callers() -> None:
    active = 0
    maximum = 0
    guard = threading.Lock()
    barrier = threading.Barrier(3)

    def sleep(_: float) -> None:
        nonlocal active, maximum
        with guard:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.02)
        with guard:
            active -= 1

    pacer = HardcoverPacer(clock=lambda: 0.0, sleep=sleep)
    assert pacer.wait(deadline=None)

    def wait() -> None:
        barrier.wait()
        assert pacer.wait(deadline=None)

    threads = [threading.Thread(target=wait) for _ in range(2)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()

    assert maximum == 1


def test_hardcover_requests_retries_and_instances_share_pacing() -> None:
    now = [0.0]
    sleeps: list[float] = []
    dispatch_times: list[float] = []

    def sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    pacer = HardcoverPacer(clock=lambda: now[0], sleep=sleep)
    responses = [
        httpx.Response(503),
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_envelope([], []),
        ),
    ]

    def retrying(_: httpx.Request) -> httpx.Response:
        dispatch_times.append(now[0])
        return responses.pop(0)

    first = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(retrying)),
        65_536,
        pacer=pacer,
        clock=lambda: now[0],
        sleep=sleep,
        jitter=lambda: 0.0,
    )
    assert (
        ProviderStatus.NO_MATCH
        == (first.observe(isbn_lookup((isbn_claim(),)))).observation.status
    )
    # The ISBN document has three top-level fields, so each send holds the
    # next start three seconds: one second of retry backoff, then two more.
    assert [0.0, 3.0] == dispatch_times
    assert [1.0, 2.0] == sleeps

    second = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: (
                    dispatch_times.append(now[0])  # type: ignore[func-returns-value]  # reason: `append(...) or x` deliberately records the dispatch time and still yields the response.
                    or httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json=hardcover_envelope([], []),
                    )
                )
            )
        ),
        65_536,
        pacer=pacer,
        clock=lambda: now[0],
        sleep=sleep,
    )
    assert (
        ProviderStatus.NO_MATCH
        == (second.observe(isbn_lookup((isbn_claim(),)))).observation.status
    )
    assert [0.0, 3.0, 6.0] == dispatch_times
    assert [1.0, 2.0, 3.0] == sleeps


def test_each_document_costs_its_top_level_fields() -> None:
    # Hardcover counts every top-level field against its 60 a minute, aliases
    # separately; nested selections and arguments are free.
    assert {
        "MetadataEvidenceByIsbn": 3,
        "BooksByTitleAuthor": 2,
        "BookById": 2,
        "AudioEditions": 1,
        "EditionCovers": 1,
    } == {
        document.split("(", 1)[0].removeprefix("query "): cost
        for document, cost in hardcover_metadata._PACING_COST.items()
    }
    assert 2 == hardcover_metadata._top_level_fields(
        "query Q{a:me{name} b:me(where:{x:{_eq:1}}){id}}"
    )
    with pytest.raises(ValueError, match="malformed"):
        hardcover_metadata._top_level_fields("query Q{books(limit:1){id}")


def test_a_books_search_holds_the_next_start_two_seconds() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    pacer = HardcoverPacer(clock=lambda: now[0], sleep=sleep)
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json={"data": {"books": [], "tags": []}},
                )
            )
        ),
        65_536,
        pacer=pacer,
        clock=lambda: now[0],
        sleep=sleep,
    )
    provider.observe(work_lookup())
    started = now[0]
    assert pacer.wait()
    assert [2.0] == sleeps[-1:]
    assert started + 2.0 == now[0]


def test_hardcover_deadline_and_aggregate_attempt_bounds_are_exact() -> None:
    rate_limit_calls = 0

    def rate_limited(_: httpx.Request) -> httpx.Response:
        nonlocal rate_limit_calls
        rate_limit_calls += 1
        return httpx.Response(429, headers={"retry-after": "2"})

    deadline_provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(rate_limited)),
        65_536,
        clock=lambda: 0.0,
        sleep=lambda _: pytest.fail("deadline must reject Retry-After"),
    )
    assert (
        ProviderStatus.RATE_LIMITED
        == (
            deadline_provider.observe(isbn_lookup((isbn_claim(),)), deadline=2.0)
        ).observation.status
    )
    assert 1 == rate_limit_calls

    values = (
        "9780306406157",
        "9780140328721",
        "9780439023528",
        "9780061120084",
        "9780743273565",
        "9780316769488",
        "9780451524935",
        "9780547928227",
    )
    claims = tuple(
        LocalClaim.create(
            kind=ClaimKind.ISBN,
            observed=value,
            canonical=value,
            excerpt=f"ISBN {value}",
            applicability="ebook",
            basis="opening_matter",
            checksum="valid_isbn_13",
            applicability_basis="ebook",
            scope=ClaimScope.EDITION,
        )
        for value in values
    )
    title = LocalClaim.create(
        kind=ClaimKind.TITLE,
        observed="Current title",
        canonical="Current title",
        excerpt="Current title",
        applicability="not_applicable",
        basis="target_metadata",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.WORK,
    )
    fields = tuple(
        TargetField(
            field.destination,
            TargetFieldState.VALUE,
            ("Ada Example",),
        )
        if field.destination is TargetDestination.AUTHORS
        else field
        for field in default_target_fields("Current title")
    )
    plan = metadata_discovery_plan(
        TargetSnapshot(
            "ebook",
            "Current title",
            (),
            fields=fields,
        ),
        (title, *claims),
    )
    dispatches = 0

    def unavailable(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        return httpx.Response(503)

    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(unavailable)),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    provider_result = provider.observe(plan)
    assert 27 == dispatches
    assert provider_result.evidence.attempt_records is not None
    assert 27 == len(provider_result.evidence.attempt_records)

    interrupted_dispatches = 0

    def interrupted(_: httpx.Request) -> httpx.Response:
        nonlocal interrupted_dispatches
        interrupted_dispatches += 1
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            stream=InterruptedProviderStream(),
        )

    interrupted_provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(interrupted)),
        1,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    interrupted_provider_result = interrupted_provider.observe(plan)
    assert 9 == interrupted_dispatches
    assert interrupted_provider_result.evidence.attempt_records is not None
    assert 9 == len(interrupted_provider_result.evidence.attempt_records)
