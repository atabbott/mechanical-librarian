"""Hardcover discovery lanes: candidate identity and order, aggregate
request cardinality, lane overflow, and cross-connection references.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import cast

import httpx
import pytest
from pytest import MonkeyPatch

import mechanical_librarian.adapters.providers.hardcover_metadata as hardcover_metadata
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HARDCOVER_URL,
    HardcoverMetadataProvider,
)
from mechanical_librarian.application.metadata_report import (
    CoverRedirects,
    MetadataDiscoveryLane,
    MetadataDiscoveryPlan,
    ProviderObservationFailure,
    ProviderResult,
    TargetSnapshot,
    metadata_discovery_plan,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverDesignation,
    CoverProvenance,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    Comparison,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
    isbn_family,
)
from tests.support.audiobook_providers import (
    alternative_work_plan,
    asin_plan,
    fed_asin_plan,
    with_asin_lane,
)
from tests.support.hardcover_evidence import (
    hardcover_answer,
    hardcover_envelope,
    isbn_claim,
    isbn_lookup,
    title_claim,
)


def _identifier_first_plan() -> MetadataDiscoveryPlan:
    claim = isbn_claim()
    return MetadataDiscoveryPlan(
        (claim,),
        (
            MetadataDiscoveryLane(
                "lane_" + "1" * 64,
                ProviderQueryKind.WORK,
                (claim.reference,),
                title="Current title",
                authors=("Ada Example",),
            ),
            MetadataDiscoveryLane(
                "lane_" + "2" * 64,
                ProviderQueryKind.ISBN,
                (claim.reference,),
                matched_family="9780306406157",
                canonical_isbns=("9780306406157",),
            ),
        ),
    )


def test_identifier_candidate_without_creator_preserves_hardcover_discovery() -> None:
    operations: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        operations.append(json.loads(request.content)["operationName"])
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_answer(
                request,
                [{"id": 1, "book_id": 10, "isbn_13": "9780306406157"}],
                [{"id": 10, "title": "Current title"}],
            ),
        )

    observation = (
        HardcoverMetadataProvider(
            "catalogue", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(_identifier_first_plan())
        .observation
    )

    assert ["MetadataEvidenceByIsbn", "BooksByTitleAuthor"] == operations
    assert {ProviderQueryKind.ISBN, ProviderQueryKind.WORK} == {
        lane.kind for lane in observation.lanes
    }
    assert 2 == observation.request_accounting.logical_requests


def test_identifier_no_match_falls_back_to_hardcover_discovery() -> None:
    operations: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        operations.append(json.loads(request.content)["operationName"])
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_answer(request, [], []),
        )

    observation = (
        HardcoverMetadataProvider(
            "catalogue", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(_identifier_first_plan())
        .observation
    )

    assert ["MetadataEvidenceByIsbn", "BooksByTitleAuthor"] == operations
    assert {ProviderQueryKind.ISBN, ProviderQueryKind.WORK} == {
        lane.kind for lane in observation.lanes
    }
    assert 2 == observation.request_accounting.logical_requests


def test_malformed_identifier_falls_back_to_hardcover_discovery() -> None:
    operations: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        operations.append(json.loads(request.content)["operationName"])
        value: dict[str, object]
        if len(operations) == 1:
            value = {"data": {"editions": "invalid", "books": [], "tags": []}}
        else:
            value = hardcover_answer(request, [], [])
        return httpx.Response(
            200, headers={"content-type": "application/json"}, json=value
        )

    observation = (
        HardcoverMetadataProvider(
            "catalogue", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(_identifier_first_plan())
        .observation
    )

    assert ["MetadataEvidenceByIsbn", "BooksByTitleAuthor"] == operations
    assert {ProviderQueryKind.ISBN, ProviderQueryKind.WORK} == {
        lane.kind for lane in observation.lanes
    }


def test_one_request_retains_all_candidates_in_identity_order() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_answer(
                request,
                [
                    {
                        "id": 2,
                        "book_id": 20,
                        "isbn_10": None,
                        "isbn_13": "9780306406157",
                    },
                    {
                        "id": 1,
                        "book_id": 10,
                        "isbn_10": None,
                        "isbn_13": "9780306406157",
                    },
                ],
                [{"id": 20, "title": "Other title"}, {"id": 10, "title": None}],
            ),
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = HardcoverMetadataProvider(
        "catalogue",
        client,
        65_536,
        wall_clock=lambda: 1_700_000_000.125,
    )
    provider_result = provider.observe(isbn_lookup((isbn_claim(), title_claim())))
    observation = (provider_result).observation
    assert observation.status == ProviderStatus.CANDIDATES
    assert "2023-11-14T22:13:20.125000Z" == observation.accessed_at
    assert [item.identity for item in observation.candidates] == [
        "hardcover-edition-0000000001",
        "hardcover-edition-0000000002",
    ]
    claims = {claim.kind: claim for claim in observation.candidates[1].claims}
    assert claims[ClaimKind.ISBN].links[0].outcome == Comparison.AGREEMENT
    assert claims[ClaimKind.TITLE].links[0].outcome == Comparison.DISAGREEMENT
    assert observation.input_references == (isbn_claim().reference,)
    assert len(requests) == 1
    assert 4 == len(provider_result.cover_descriptors)
    assert all(
        descriptor.url is None for descriptor in provider_result.cover_descriptors
    )
    assert str(requests[0].url) == HARDCOVER_URL
    assert "limit:6" in json.loads(requests[0].content)["query"]
    provider_result = provider.observe(isbn_lookup((isbn_claim(), title_claim())))
    assert (provider_result).observation.status == ProviderStatus.UNAVAILABLE
    assert len(requests) == 1


@pytest.mark.parametrize(
    "stated",
    (
        "0306406153",
        "０３０６４０６１５２",
        "٠٣٠٦٤٠٦١٥٢",
        "030640615٢",
        "030640615²",
    ),
    ids=("wrong-check-digit", "full-width", "arabic-indic", "mixed", "superscript"),
)
def test_an_isbn_that_is_not_one_is_left_out_of_its_edition(stated: str) -> None:
    """A valid number in other digits is no ISBN, and costs only itself (#2717)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_answer(
                request,
                [
                    {
                        "id": 1,
                        "book_id": 10,
                        "isbn_10": stated,
                        "isbn_13": "9780306406157",
                    }
                ],
                [{"id": 10, "title": "Current title"}],
            ),
        )

    observation = (
        HardcoverMetadataProvider(
            "catalogue", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
        )
        .observe(isbn_lookup((isbn_claim(), title_claim())))
        .observation
    )

    assert ProviderStatus.CANDIDATES is observation.status
    (candidate,) = observation.candidates
    assert [
        ("9780306406157", FieldState.VALID),
        (None, FieldState.MALFORMED),
    ] == sorted(
        (
            (claim.value, claim.state)
            for claim in candidate.claims
            if claim.kind is ClaimKind.ISBN
        ),
        key=lambda value: value[0] is None,
    )
    assert "Current title" in {claim.value for claim in candidate.claims}


def test_malformed_optional_cover_descriptor_does_not_discard_metadata() -> None:
    payload = hardcover_envelope(
        [{"id": 1, "book_id": 1, "isbn_10": None, "isbn_13": "9780306406157"}],
        [{"id": 1, "title": "Current title"}],
    )
    payload["data"]["editions"][0]["image"] = {"url": "x" * 2049}
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, headers={"content-type": "application/json"}, json=payload
                )
            )
        ),
        65_536,
    )
    provider_result = provider.observe(isbn_lookup((isbn_claim(), title_claim())))
    observation = (provider_result).observation
    assert ProviderStatus.CANDIDATES == observation.status
    assert 2 == len(provider_result.cover_descriptors)
    edition = next(
        value
        for value in provider_result.cover_descriptors
        if value.provenance is not None
        and value.provenance.designation.value == "exact_edition"
    )
    assert CoverSourceState.OVERSIZED == edition.terminal_state
    assert edition.url is None


def test_agreement_references_only_matching_title_and_isbn_claims() -> None:
    other_title = LocalClaim.create(
        kind=ClaimKind.TITLE,
        observed="Other title",
        canonical="Other title",
        excerpt="Other title",
        applicability="not_applicable",
        basis="target_metadata",
        checksum="not_applicable",
        applicability_basis="not_applicable",
    )
    other_isbn = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="0306406152",
        canonical="0306406152",
        excerpt="ISBN: 0306406152",
        applicability="unknown",
        checksum="valid_isbn_10",
        applicability_basis="unlabelled",
    )
    payload = hardcover_envelope(
        [{"id": 1, "book_id": 1, "isbn_10": None, "isbn_13": "9780306406157"}],
        [{"id": 1, "title": "Current title"}],
    )
    observation = (
        HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json=payload,
                    )
                )
            ),
            65_536,
        )
        .observe(isbn_lookup((isbn_claim(), other_isbn, title_claim(), other_title)))
        .observation
    )
    claims = {claim.kind: claim for claim in observation.candidates[0].claims}
    assert {
        link.local_reference: link.outcome for link in claims[ClaimKind.TITLE].links
    } == {
        title_claim().reference: Comparison.AGREEMENT,
        other_title.reference: Comparison.DISAGREEMENT,
    }
    assert {
        link.local_reference: link.outcome for link in claims[ClaimKind.ISBN].links
    } == {
        isbn_claim().reference: Comparison.AGREEMENT,
        other_isbn.reference: Comparison.NOT_COMPARABLE,
    }


def test_multiple_inputs_are_selected_deterministically_and_statuses_do_not_retry() -> (
    None
):
    second = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="0306406152",
        canonical="0306406152",
        excerpt="ISBN: 0306406152",
        applicability="unknown",
        checksum="valid_isbn_10",
        applicability_basis="unlabelled",
    )
    print_only = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780306406157",
        canonical="9780306406157",
        excerpt="Print ISBN: 9780306406157",
        applicability="print",
        checksum="valid_isbn_13",
        applicability_basis="print",
    )
    observed_bodies: list[dict[str, object]] = []

    def success(request: httpx.Request) -> httpx.Response:
        observed_bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_answer(request, [], []),
        )

    observation = (
        HardcoverMetadataProvider(
            "catalogue", httpx.Client(transport=httpx.MockTransport(success)), 65_536
        )
        .observe(isbn_lookup((print_only, second, isbn_claim())))
        .observation
    )
    assert observation.status == ProviderStatus.NO_MATCH
    assert observed_bodies[0]["variables"] == {"isbns": ["0306406152", "9780306406157"]}
    assert observation.input_references == tuple(
        sorted((second.reference, isbn_claim().reference))
    )


def test_hardcover_executes_every_family_and_work_lane_in_one_aggregate() -> None:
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
    second = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780140328721",
        canonical="9780140328721",
        excerpt="Print ISBN 9780140328721",
        applicability="print",
        checksum="valid_isbn_13",
        applicability_basis="print",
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
        TargetSnapshot("ebook", "Current title", (), fields=fields),
        (title, isbn_claim(), second),
    )
    operations: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        operations.append(json.loads(request.content)["operationName"])
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_answer(request, [], []),
        )

    observation = (
        HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
        )
        .observe(plan)
        .observation
    )
    assert [
        "BooksByTitleAuthor",
        "MetadataEvidenceByIsbn",
        "MetadataEvidenceByIsbn",
    ] == sorted(operations)
    assert 3 == len(observation.lanes)
    assert {ProviderStatus.NO_MATCH} == {lane.status for lane in observation.lanes}


@pytest.mark.parametrize(
    ("payload", "status", "attempt_category", "diagnostic_category"),
    (
        (
            {"errors": [{"message": "declared"}]},
            ProviderStatus.UNAVAILABLE,
            "provider_declared_error",
            "provider_declared_error",
        ),
        (
            {"data": {"editions": "invalid", "books": [], "tags": []}},
            ProviderStatus.MALFORMED,
            "response_malformed",
            "malformed_response",
        ),
    ),
    ids=("query_rejection", "response_rejection"),
)
def test_hardcover_discovery_lane_keeps_query_and_response_rejections_distinct(
    payload: dict[str, object],
    status: ProviderStatus,
    attempt_category: str,
    diagnostic_category: str,
) -> None:
    plan = metadata_discovery_plan(TargetSnapshot("ebook", None, ()), (isbn_claim(),))
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200, headers={"content-type": "application/json"}, json=payload
                )
            )
        ),
        65_536,
    )

    provider_result = provider.observe(plan)
    observation = (provider_result).observation

    assert (status,) == tuple(lane.status for lane in observation.lanes)
    assert provider_result.evidence.attempt_records is not None
    assert (attempt_category,) == tuple(
        record.category for record in provider_result.evidence.attempt_records
    )
    assert (diagnostic_category,) == tuple(
        diagnostic.category.value for diagnostic in observation.lanes[0].diagnostics
    )


def test_hardcover_binds_rejection_diagnostics_to_each_discovery_lane() -> None:
    second = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780140328721",
        canonical="9780140328721",
        excerpt="Print ISBN 9780140328721",
        applicability="print",
        checksum="valid_isbn_13",
        applicability_basis="print",
    )
    plan = metadata_discovery_plan(
        TargetSnapshot("ebook", None, ()), (isbn_claim(), second)
    )
    responses = iter(
        (
            {"errors": [{"message": "declared"}]},
            {"data": {"editions": "invalid", "books": [], "tags": []}},
        )
    )
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=next(responses),
                )
            )
        ),
        65_536,
    )

    observation = (provider.observe(plan)).observation

    assert {
        (lane.status.value, tuple(value.category.value for value in lane.diagnostics))
        for lane in observation.lanes
    } == {
        ("unavailable", ("provider_declared_error",)),
        ("malformed", ("malformed_response",)),
    }
    assert observation.request_accounting.initial_dispatches == 2
    assert observation.request_accounting.logical_requests == 2


@pytest.mark.parametrize("oversized", (False, True), ids=("within_bound", "over_bound"))
def test_hardcover_oversized_lane_stops_remaining_requests_at_exact_bound(
    oversized: bool,
) -> None:
    claims = (
        isbn_claim(),
        LocalClaim.create(
            kind=ClaimKind.ISBN,
            observed="9780140328721",
            canonical="9780140328721",
            excerpt="Print ISBN 9780140328721",
            applicability="print",
            checksum="valid_isbn_13",
            applicability_basis="print",
        ),
    )
    plan = metadata_discovery_plan(TargetSnapshot("ebook", None, ()), claims)
    payload = json.dumps(
        hardcover_envelope([], []),
        separators=(",", ":"),
    ).encode()

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=payload + (b" " if oversized else b""),
        )

    observation = (
        HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(transport=httpx.MockTransport(handler)),
            len(payload),
        )
        .observe(plan)
        .observation
    )
    assert (1 if oversized else 2) == len(requests)
    assert (
        {ProviderStatus.OVERSIZED, ProviderStatus.INCOMPLETE}
        if oversized
        else {ProviderStatus.NO_MATCH}
    ) == {lane.status for lane in observation.lanes}
    if oversized:
        incomplete = next(
            lane
            for lane in observation.lanes
            if lane.status is ProviderStatus.INCOMPLETE
        )
        assert [diagnostic.to_data() for diagnostic in incomplete.diagnostics] == [
            {
                "category": "oversized_response",
                "component": "provider",
                "count": 1,
                "current": None,
                "retryable": False,
                "stage": "response",
            }
        ]


def test_hardcover_dispatch_count_skip_keeps_its_lookup_diagnostic(
    monkeypatch: MonkeyPatch,
) -> None:
    second = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780140328721",
        canonical="9780140328721",
        excerpt="Print ISBN 9780140328721",
        applicability="print",
        checksum="valid_isbn_13",
        applicability_basis="print",
    )
    plan = metadata_discovery_plan(
        TargetSnapshot("ebook", None, ()), (isbn_claim(), second)
    )
    monkeypatch.setattr(hardcover_metadata, "_MAX_ATTEMPTS_PER_OBSERVATION", 1)
    observation = (
        HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        200,
                        headers={"content-type": "application/json"},
                        json=hardcover_envelope([], []),
                    )
                )
            ),
            65_536,
        )
        .observe(plan)
        .observation
    )

    assert [ProviderStatus.NO_MATCH, ProviderStatus.INCOMPLETE] == [
        lane.status for lane in observation.lanes
    ]
    incomplete = observation.lanes[1]
    assert [diagnostic.to_data() for diagnostic in incomplete.diagnostics] == [
        {
            "category": "lookup_construction",
            "component": "provider",
            "count": 1,
            "current": None,
            "retryable": False,
            "stage": "lookup",
        }
    ]


def test_hardcover_deadline_skip_keeps_its_request_diagnostic() -> None:
    second = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780140328721",
        canonical="9780140328721",
        excerpt="Print ISBN 9780140328721",
        applicability="print",
        checksum="valid_isbn_13",
        applicability_basis="print",
    )
    plan = metadata_discovery_plan(
        TargetSnapshot("ebook", None, ()), (isbn_claim(), second)
    )
    pacer_now = [0.0]

    def handler(_: httpx.Request) -> httpx.Response:
        pacer_now[0] = 1.0
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_envelope([], []),
        )

    observation = (
        HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            pacer=hardcover_metadata.HardcoverPacer(
                clock=lambda: pacer_now[0], sleep=lambda _: None
            ),
            clock=lambda: 0.0,
        )
        .observe(plan, deadline=1.0)
        .observation
    )

    assert [ProviderStatus.NO_MATCH, ProviderStatus.INCOMPLETE] == [
        lane.status for lane in observation.lanes
    ]
    incomplete = observation.lanes[1]
    assert [diagnostic.to_data() for diagnostic in incomplete.diagnostics] == [
        {
            "category": "timeout",
            "component": "provider",
            "count": 1,
            "current": None,
            "retryable": False,
            "stage": "request",
        }
    ]


def test_hardcover_conflicting_cover_lane_retains_candidates_without_descriptors() -> (
    None
):
    claims = (
        isbn_claim(),
        LocalClaim.create(
            kind=ClaimKind.ISBN,
            observed="9780140328721",
            canonical="9780140328721",
            excerpt="Print ISBN 9780140328721",
            applicability="print",
            checksum="valid_isbn_13",
            applicability_basis="print",
        ),
    )
    plan = metadata_discovery_plan(TargetSnapshot("ebook", None, ()), claims)
    shared = {
        "id": 1,
        "book_id": 10,
        "isbn_10": "0306406152",
        "isbn_13": "9780140328721",
        "image": {"url": "https://assets.hardcover.app/accepted.jpg"},
    }
    accepted = hardcover_envelope(
        [shared],
        [
            {
                "id": 10,
                "title": "Current title",
                "image": {"url": "https://assets.hardcover.app/work.jpg"},
            }
        ],
    )
    conflicting = hardcover_envelope(
        [
            {
                "id": 2,
                "book_id": 20,
                "isbn_10": "0306406152",
                "isbn_13": "9780140328721",
                "image": {"url": "https://assets.hardcover.app/orphan.jpg"},
            },
            {
                **shared,
                "image": {"url": "https://assets.hardcover.app/conflict.jpg"},
            },
        ],
        [
            {
                "id": 20,
                "title": "Other title",
                "image": {"url": "https://assets.hardcover.app/orphan-work.jpg"},
            },
            {
                "id": 10,
                "title": "Current title",
                "image": {"url": "https://assets.hardcover.app/work.jpg"},
            },
        ],
    )
    responses = iter((accepted, conflicting))
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=next(responses),
                )
            )
        ),
        65_536,
    )

    provider_result = provider.observe(plan)
    observation = (provider_result).observation

    assert {ProviderStatus.CANDIDATES} == {lane.status for lane in observation.lanes}
    assert provider_result.evidence.attempt_records is not None
    assert [record.category for record in provider_result.evidence.attempt_records] == [
        "none",
        "none",
    ]
    assert provider_result.evidence.attempt_records is not None
    assert [record.outcome for record in provider_result.evidence.attempt_records] == [
        "response_received",
        "response_received",
    ]
    assert observation.request_accounting.initial_dispatches == 2
    assert observation.request_accounting.logical_requests == 2
    assert {
        cover_source_id(CoverSourceKind.HARDCOVER, "catalogue:edition:1"),
        cover_source_id(CoverSourceKind.HARDCOVER, "catalogue:work:10:default"),
    } == {descriptor.source_id for descriptor in provider_result.cover_descriptors}


def test_hardcover_converges_differing_isbn_applicability_and_shared_cover() -> None:
    title = title_claim()
    ebook = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="0306406152",
        canonical="0306406152",
        excerpt="eBook ISBN 0306406152",
        applicability="ebook",
        checksum="valid_isbn_10",
        applicability_basis="ebook",
    )
    print_only = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780140328721",
        canonical="9780140328721",
        excerpt="Print ISBN 9780140328721",
        applicability="print",
        checksum="valid_isbn_13",
        applicability_basis="print",
    )
    fields = tuple(
        TargetField(
            TargetDestination.AUTHORS,
            TargetFieldState.VALUE,
            ("Ada Example",),
        )
        if field.destination is TargetDestination.AUTHORS
        else field
        for field in default_target_fields("Current title")
    )
    plan = metadata_discovery_plan(
        TargetSnapshot("ebook", "Current title", (), fields=fields),
        (title, ebook, print_only),
    )
    payload = hardcover_envelope(
        [
            {
                "id": 1,
                "book_id": 10,
                "isbn_10": "0306406152",
                "isbn_13": "9780140328721",
                "asin": "B012345678",
                "subtitle": "Edition subtitle",
                "image": {"url": "https://assets.hardcover.app/edition.jpg"},
            }
        ],
        [
            {
                "id": 10,
                "title": "Current title",
                "image": {"url": "https://assets.hardcover.app/work.jpg"},
                "contributions": [
                    {
                        "id": 1,
                        "contribution": "Author",
                        "author": {"id": 1, "name": "Ada Example"},
                    }
                ],
            }
        ],
    )
    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
        65_536,
    )
    provider_result = provider.observe(plan)
    observation = (provider_result).observation

    assert ProviderStatus.CANDIDATES == observation.status
    assert 1 == len(observation.candidates)
    assert {ProviderStatus.CANDIDATES} == {lane.status for lane in observation.lanes}
    assert (
        tuple(
            sorted(
                lane.identity
                for lane in plan.lanes
                if lane.kind is ProviderQueryKind.ISBN
            )
        )
        == observation.convergence[0].lane_identities
    )
    lanes = {lane.matched_family: lane for lane in observation.lanes}
    assert (ebook.reference,) == lanes["9780306406157"].input_references
    assert (print_only.reference,) == lanes["9780140328721"].input_references
    assert 2 == len(
        {
            candidate.reference
            for lane in observation.lanes
            for candidate in lane.candidates
        }
    )

    isbn_claims = tuple(
        claim
        for claim in observation.candidates[0].claims
        if claim.kind is ClaimKind.ISBN and claim.value is not None
    )
    assert {
        "9780306406157": {"ebook"},
        "9780140328721": {"print"},
    } == {
        family: {
            claim.applicability
            for claim in isbn_claims
            if isbn_family(claim.value) == family
        }
        for family in ("9780306406157", "9780140328721")
    }
    assert {
        "9780306406157": {ebook.reference},
        "9780140328721": {print_only.reference},
    } == {
        family: {
            link.local_reference
            for claim in isbn_claims
            if isbn_family(claim.value) == family
            for link in claim.links
            if link.outcome is Comparison.AGREEMENT
        }
        for family in ("9780306406157", "9780140328721")
    }
    assert all(
        {ebook.reference, print_only.reference}
        == {link.local_reference for link in claim.links}
        for claim in isbn_claims
    )
    assert {"ambiguous"} == {
        claim.applicability
        for claim in observation.candidates[0].claims
        if claim.kind in {ClaimKind.ASIN, ClaimKind.SUBTITLE}
    }
    assert 2 == len(provider_result.cover_descriptors)
    assert 2 == len({value.source_id for value in provider_result.cover_descriptors})
    # Every Hardcover cover is fetched from its asset host with no redirect
    # (#1380).
    assert {CoverRedirects.NONE} == {
        value.redirects for value in provider_result.cover_descriptors
    }
    edition_cover = next(
        value
        for value in provider_result.cover_descriptors
        if value.provenance is not None
        and value.provenance.edition_identity is not None
    )
    assert (
        CoverDesignation.EXACT_EDITION
        == cast(CoverProvenance, edition_cover.provenance).designation
    )


@pytest.mark.parametrize(
    ("status_code", "expected"),
    (
        (401, ProviderStatus.AUTHENTICATION),
        (403, ProviderStatus.AUTHORIZATION),
        (429, ProviderStatus.RATE_LIMITED),
        (503, ProviderStatus.UNAVAILABLE),
    ),
    ids=("authentication", "authorization", "rate_limited", "unavailable"),
)
def test_hardcover_transport_status_is_terminal_and_not_retried(
    status_code: int, expected: ProviderStatus
) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status_code)

    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(handler)),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )
    assert (
        provider.observe(isbn_lookup((isbn_claim(),)))
    ).observation.status == expected
    assert (
        provider.observe(isbn_lookup((isbn_claim(),)))
    ).observation.status == ProviderStatus.UNAVAILABLE
    assert calls == ([1, 1, 1] if status_code == 503 else [1])


@pytest.mark.parametrize(
    ("rows", "expected"),
    (
        ([], ProviderStatus.NO_MATCH),
        (
            [{"id": 1, "book_id": 1, "isbn_10": None, "isbn_13": None}],
            ProviderStatus.CANDIDATES,
        ),
        (
            [
                {"id": 2, "book_id": 2, "isbn_10": None, "isbn_13": None},
                {"id": 1, "book_id": 1, "isbn_10": None, "isbn_13": None},
            ],
            ProviderStatus.CANDIDATES,
        ),
    ),
    ids=("zero", "one", "multiple"),
)
def test_zero_one_and_multiple_candidates_are_neutral(
    rows: list[dict[str, object]], expected: ProviderStatus
) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json=hardcover_envelope(
                    rows, [{"id": row["book_id"], "title": None} for row in rows]
                ),
            )
        )
    )
    observation = (
        HardcoverMetadataProvider("catalogue", client, 65_536)
        .observe(isbn_lookup((isbn_claim(),)))
        .observation
    )
    assert observation.status == expected
    assert len(observation.candidates) == len(rows)
    assert [candidate.identity for candidate in observation.candidates] == sorted(
        candidate.identity for candidate in observation.candidates
    )


def test_candidate_work_identity_is_joined_bounded_and_provider_local() -> None:
    same_work = hardcover_metadata._parse_candidates(
        json.dumps(
            hardcover_envelope(
                [
                    {"id": 2, "book_id": 10, "isbn_10": None, "isbn_13": None},
                    {"id": 1, "book_id": 10, "isbn_10": None, "isbn_13": None},
                ],
                [{"id": 10, "title": None}],
            )
        ).encode(),
        "catalogue",
        (),
    )
    assert [candidate.identity for candidate in same_work] == [
        "hardcover-edition-0000000001",
        "hardcover-edition-0000000002",
    ]
    assert {candidate.work_identity for candidate in same_work} == {
        "hardcover-work-0000000010"
    }
    structurally_bound = hardcover_metadata._parse_candidates(
        json.dumps(
            hardcover_envelope(
                [
                    {
                        "id": 1,
                        "book_id": 10,
                        "isbn_10": None,
                        "isbn_13": None,
                    }
                ],
                [
                    {
                        "id": 10,
                        "title": None,
                        "contributions": [
                            {
                                "id": 1,
                                "contribution": "Author",
                                "author": {
                                    "id": 7,
                                    "name": "Ada Example",
                                },
                            }
                        ],
                    }
                ],
            )
        ).encode(),
        "catalogue",
        (),
    )[0]
    binding = structurally_bound.identity_bindings[0]
    bound_claim = next(
        claim
        for claim in structurally_bound.claims
        if claim.reference == binding.claim_reference
    )
    assert (
        binding.identity,
        binding.scope,
        binding.role,
        bound_claim.value,
    ) == (
        "hardcover-author-0000000007",
        ClaimScope.WORK,
        "author",
        "Ada Example",
    )
    different_works = hardcover_metadata._parse_candidates(
        json.dumps(
            hardcover_envelope(
                [
                    {"id": 1, "book_id": 10, "isbn_10": None, "isbn_13": None},
                    {"id": 2, "book_id": 20, "isbn_10": None, "isbn_13": None},
                ],
                [{"id": 10, "title": None}, {"id": 20, "title": None}],
            )
        ).encode(),
        "catalogue",
        (),
    )
    assert {candidate.work_identity for candidate in different_works} == {
        "hardcover-work-0000000010",
        "hardcover-work-0000000020",
    }


@pytest.mark.parametrize(
    "malformed",
    (0, True, 2_147_483_648, "10"),
    ids=("zero", "boolean", "over_bound", "text"),
)
def test_candidate_work_identity_rejects_malformed_book_ids(malformed: object) -> None:
    payload = hardcover_envelope(
        [{"id": 1, "book_id": malformed, "isbn_10": None, "isbn_13": None}],
        [{"id": 1, "title": None}],
    )
    with pytest.raises(ValueError):
        hardcover_metadata._parse_candidates(
            json.dumps(payload).encode(), "catalogue", ()
        )


def test_sparse_candidate_is_valid_but_result_cap_overflow_is_malformed() -> None:
    sparse = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json=hardcover_envelope(
                    [{"id": 1, "book_id": 1, "isbn_10": None, "isbn_13": None}],
                    [{"id": 1, "title": None}],
                ),
            )
        )
    )
    observation = (
        HardcoverMetadataProvider("catalogue", sparse, 65_536)
        .observe(isbn_lookup((isbn_claim(),)))
        .observation
    )
    assert observation.status == ProviderStatus.CANDIDATES
    assert observation.candidates[0].claims

    rows = [
        {"id": index, "book_id": index, "isbn_10": None, "isbn_13": None}
        for index in range(1, 7)
    ]
    overflow = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json=hardcover_envelope(
                    rows, [{"id": index, "title": None} for index in range(1, 7)]
                ),
            )
        )
    )
    observation = (
        HardcoverMetadataProvider("catalogue", overflow, 65_536)
        .observe(isbn_lookup((isbn_claim(),)))
        .observation
    )
    assert observation.status == ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
    assert observation.candidates == ()


def test_same_candidate_from_two_provider_connections_has_globally_unique_refs() -> (
    None
):
    payload = hardcover_envelope(
        [{"id": 1, "book_id": 1, "isbn_10": None, "isbn_13": "9780306406157"}],
        [{"id": 1, "title": "Current title"}],
    )

    def observation(
        name: str,
    ) -> tuple[ProviderResult, ProviderObservation]:
        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        )
        provider = HardcoverMetadataProvider(name, client, 65_536)
        result = provider.observe(isbn_lookup((isbn_claim(), title_claim())))
        return result, result.observation

    first_result, first = observation("catalogue")
    second_result, second = observation("secondary")
    first_references = {
        claim.reference for candidate in first.candidates for claim in candidate.claims
    }
    second_references = {
        claim.reference for candidate in second.candidates for claim in candidate.claims
    }
    assert first_references
    assert first_references.isdisjoint(second_references)
    assert {value.source_id for value in first_result.cover_descriptors}.isdisjoint(
        {value.source_id for value in second_result.cover_descriptors}
    )
    report = MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "item-1", default_target_fields("Current title")
        ),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(isbn_claim(), title_claim()),
        local_reasons=("opening_isbn",),
        providers=(first, second),
    )
    assert MetadataReport.from_json(report.to_json()) == report


@pytest.mark.parametrize(
    "hostile",
    (
        "api_key=supersecretvalue",
        "/Users/private/library/book.epub",
    ),
    ids=("credential", "private_path"),
)
def test_credential_and_private_path_provider_titles_are_malformed_without_leakage(
    hostile: str,
) -> None:
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={
                    "data": {
                        "editions": [
                            {
                                "id": 1,
                                "book_id": 1,
                                "isbn_10": None,
                                "isbn_13": "9780306406157",
                            }
                        ],
                        "books": [{"id": 1, "title": hostile}],
                    }
                },
            )
        )
    )
    observation = (
        HardcoverMetadataProvider("catalogue", client, 65_536)
        .observe(isbn_lookup((isbn_claim(),)))
        .observation
    )
    assert observation.status == ProviderStatus.MALFORMED
    assert hostile not in repr(observation)


@pytest.mark.parametrize("after_descriptor", (False, True))
def test_later_lane_failure_retains_only_the_old_boundary_descriptors(
    monkeypatch, after_descriptor
):
    second = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780140328721",
        canonical="9780140328721",
        excerpt="eBook ISBN 9780140328721",
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
    )
    plan = metadata_discovery_plan(
        TargetSnapshot("ebook", "Current title", ()), (isbn_claim(), second)
    )
    cause = RuntimeError("second lane")
    seen = []
    calls = 0

    def dispatch(request):
        nonlocal calls
        calls += 1
        if calls == 2 and not after_descriptor:
            raise cause
        family = next(
            value
            for value in json.loads(request.content)["variables"]["isbns"]
            if len(value) == 13
        )
        return httpx.Response(
            200,
            json=hardcover_answer(
                request,
                [
                    {
                        "id": calls,
                        "book_id": calls,
                        "isbn_13": family,
                        "image": {"url": f"https://assets.hardcover.app/{calls}.jpg"},
                    }
                ],
                [{"id": calls, "title": "Current title"}],
            ),
        )

    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(dispatch)),
        65536,
        clock=lambda: 0.0,
        wall_clock=lambda: 1700000000.0,
    )
    qualify = hardcover_metadata.qualify_provider_observation

    def qualification(observation, lookup):
        # This adapter-local field is the pre-1005 dispatch-boundary projection.
        seen.append(provider._cover_descriptors)
        if len(seen) == 2:
            raise cause
        return qualify(observation, lookup)

    monkeypatch.setattr(
        hardcover_metadata, "qualify_provider_observation", qualification
    )
    with pytest.raises(ProviderObservationFailure) as caught:
        provider.observe(plan)
    assert calls == 2
    assert seen[0]
    expected = seen[1] if after_descriptor else ()
    assert caught.value.snapshot.cover_descriptors == expected
    if after_descriptor:
        assert expected and expected != seen[0]
    assert caught.value.__cause__ is cause
    assert caught.value.snapshot.evidence.accessed_at == "2023-11-14T22:13:20.000000Z"


def test_an_audiobook_alternative_work_lane_is_never_dispatched_here() -> None:
    """Only Audible asks an alternative title; this adapter suppresses it."""
    plan = alternative_work_plan()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_answer(request, [], []),
        )

    observation = (
        HardcoverMetadataProvider(
            "catalogue", httpx.Client(transport=httpx.MockTransport(handler)), 65_536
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


def _recorded_observation(
    plan: MetadataDiscoveryPlan,
) -> tuple[ProviderObservation, list[str]]:
    operations: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        operations.append(json.loads(request.content)["operationName"])
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=hardcover_answer(
                request,
                [{"id": 1, "book_id": 10, "isbn_13": "9780306406157"}],
                [{"id": 10, "title": "Current title"}],
            ),
        )

    provider = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(handler)),
        65_536,
        wall_clock=lambda: 1700000000.0,
    )
    return provider.observe(plan).observation, operations


@pytest.mark.parametrize(
    "plan", (asin_plan(), fed_asin_plan()), ids=("embedded_asin", "fed_asin")
)
def test_an_asin_only_plan_asks_hardcover_nothing(
    plan: MetadataDiscoveryPlan,
) -> None:
    """Hardcover has no ASIN lookup, so it answers with no lane and no input."""
    observation, operations = _recorded_observation(plan)

    assert [] == operations
    assert ProviderStatus.INSUFFICIENT_INPUT is observation.status
    assert () == observation.lanes
    assert () == observation.input_references
    assert 0 == observation.request_accounting.logical_requests


def test_an_asin_lane_beside_served_lanes_leaves_their_answer_unchanged() -> None:
    mixed = with_asin_lane(_identifier_first_plan())
    served = replace(
        mixed,
        lanes=tuple(
            lane for lane in mixed.lanes if lane.kind is not ProviderQueryKind.ASIN
        ),
    )
    assert len(served.lanes) + 1 == len(mixed.lanes)
    expected = _recorded_observation(served)

    assert ["MetadataEvidenceByIsbn", "BooksByTitleAuthor"] == expected[1]
    assert expected == _recorded_observation(mixed)
