from __future__ import annotations

from typing import Any, Callable
from unittest import mock

import httpx
import pytest

import mechanical_librarian.adapters.providers.inventaire_metadata as inventaire_metadata
from mechanical_librarian._version import SOURCE_USER_AGENT, __version__
from mechanical_librarian.adapters.providers.inventaire_metadata import (
    INVENTAIRE_ENTITIES_URL,
    INVENTAIRE_SEARCH_URL,
    InventaireMetadataProvider,
    InventairePacer,
    _work_candidate,
)
from mechanical_librarian.application.metadata_report import (
    CoverRedirects,
    MetadataDiscoveryLane,
    MetadataDiscoveryPlan,
    MetadataLookup,
    qualify_provider_observation,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverDesignation,
    CoverSourceKind,
)
from mechanical_librarian.domain.metadata_report import (
    MAX_SCALAR_CHARACTERS,
    ClaimKind,
    ClaimScope,
    FieldState,
    LocalClaim,
    MetadataReport,
    ProviderQueryKind,
    ProviderStatus,
    provider_candidate_work_identity_admission,
    work_ladder_diagnostics,
)
from mechanical_librarian.domain.proposal_set import _series_from_claims
from mechanical_librarian.domain.work_identity import (
    WorkDispatchLineage,
    WorkDispatchRung,
    WorkTitleTransformationFamily,
    narrowing_work_query,
    work_query_ladder,
)
from mechanical_librarian.infrastructure.security.credentials import inventaire_client
from tests.support.audiobook_providers import alternative_work_plan
from tests.support.cover_selections import ALL_COVER_POINTERS, ALL_COVER_SELECTIONS
from tests.support.ebook_ladder import (
    SERIES_TITLED_AUTHOR,
    SERIES_TITLED_EBOOK,
    reloaded,
    series_titled_ebook_plan,
)
from tests.support.metadata_report_schemas import synthetic_report
from tests.support.report_schema_version import CURRENT_REPORT_SCHEMA


def _isbn() -> LocalClaim:
    return LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780306406157",
        canonical="9780306406157",
        excerpt="ISBN 9780306406157",
        applicability="ebook",
        basis="opening_matter",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
        scope=ClaimScope.EDITION,
    )


def _lookup() -> MetadataLookup:
    claim = _isbn()
    return MetadataLookup(
        ProviderQueryKind.ISBN,
        (claim,),
        matched_family="9780306406157",
    )


def _provider(
    handler: httpx.MockTransport,
    *,
    maximum_bytes: int = 65_536,
    clock: Callable[[], float] | None = None,
    pacer: InventairePacer | None = None,
) -> InventaireMetadataProvider:
    active_clock = (lambda: 10.0) if clock is None else clock
    return InventaireMetadataProvider(
        "inventaire",
        inventaire_client(5, transport=handler),
        maximum_bytes,
        pacer=pacer or InventairePacer(0.001, clock=active_clock, sleep=lambda _: None),
        clock=active_clock,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _: None,
        jitter=lambda: 0.5,
    )


def test_isbn_hydrates_linked_work_labels_and_repeated_query_parameters() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.host == "inventaire.io"
        assert request.headers["user-agent"] == (
            f"MechanicalLibrarian/{__version__} "
            "(+https://github.com/atabbott/mechanical-librarian)"
        )
        uris = request.url.params.get_list("uris")
        assert request.url.params.get_list("attributes") == (
            ["labels"]
            if set(uris) == {"wd:Q1860", "wd:Q200", "wd:Q300"}
            else ["claims", "labels", "image"]
        )
        if uris == ["isbn:9780306406157"]:
            entities = {
                "inv:edition-one": {
                    "uri": "inv:edition-one",
                    "labels": {"en": "Example Book"},
                    "image": {
                        "url": "/img/entities/0123456789abcdef0123456789abcdef01234567"
                    },
                    "claims": {
                        "wdt:P212": ["978-0-306-40615-7"],
                        "wdt:P629": ["wd:Q100"],
                        "wdt:P1476": ["Example Book"],
                        "wdt:P407": ["wd:Q1860"],
                        "wdt:P123": ["wd:Q200"],
                        "wdt:P577": ["2026"],
                    },
                }
            }
        elif uris == ["wd:Q100"]:
            entities = {
                "wd:Q100": {
                    "uri": "wd:Q100",
                    "labels": {"en": "Example Book"},
                    "claims": {
                        "wdt:P179": ["wd:Q300"],
                        "wdt:P1545": ["2"],
                    },
                }
            }
        else:
            assert set(uris) == {"wd:Q1860", "wd:Q200", "wd:Q300"}
            entities = {
                "wd:Q1860": {
                    "uri": "wd:Q1860",
                    "labels": {"en": "English"},
                    "claims": {},
                },
                "wd:Q200": {
                    "uri": "wd:Q200",
                    "labels": {"fromclaims": "Example Press"},
                    "claims": {},
                },
                "wd:Q300": {
                    "uri": "wd:Q300",
                    "labels": {"fr": "Fallback Series"},
                    "claims": {},
                },
            }
        redirects = (
            {"isbn:9780306406157": "inv:edition-one"}
            if uris == ["isbn:9780306406157"]
            else {}
        )
        return httpx.Response(200, json={"entities": entities, "redirects": redirects})

    provider = _provider(httpx.MockTransport(respond))
    provider_result = provider.observe(_lookup())
    observation = (provider_result).observation

    assert observation.status is ProviderStatus.CANDIDATES
    candidate = observation.candidates[0]
    assert candidate.identity == "inventaire-edition-inv-edition-one"
    assert candidate.work_identity == "inventaire-work-wd-Q100"
    values = {(claim.kind, claim.value, claim.scope) for claim in candidate.claims}
    assert (ClaimKind.ISBN, "9780306406157", ClaimScope.EDITION) in values
    assert (ClaimKind.LANGUAGE, "English", ClaimScope.EDITION) in values
    assert (ClaimKind.PUBLISHER, "Example Press", ClaimScope.EDITION) in values
    assert (ClaimKind.SERIES, "Fallback Series", ClaimScope.WORK) in values
    assert (ClaimKind.SERIES_SEQUENCE, "2", ClaimScope.WORK) in values
    assert len(requests) == 3
    assert observation.request_accounting.logical_requests == 3
    assert observation.request_accounting.initial_dispatches == 3
    assert observation.request_accounting.retry_dispatches == 0
    descriptor = provider_result.cover_descriptors[0]
    assert descriptor.kind is CoverSourceKind.INVENTAIRE
    assert descriptor.provenance is not None
    assert descriptor.provenance.designation is CoverDesignation.EXACT_EDITION
    assert descriptor.url is not None
    assert descriptor.url.startswith("https://inventaire.io/img/entities/")
    assert descriptor.redirects is CoverRedirects.NONE
    seed = synthetic_report()
    report = MetadataReport.create(
        target=seed.target,
        file=seed.file,
        local_claims=_lookup().local_claims,
        local_reasons=("opening_claims",),
        providers=(observation,),
    )
    assert report.schema_version == CURRENT_REPORT_SCHEMA
    assert report == MetadataReport.from_json(report.to_json())


@pytest.mark.parametrize("missing_isbn", (False, True))
@pytest.mark.parametrize("image_present", (False, True))
def test_work_search_hydrates_discovery_identity_before_mapping(
    missing_isbn: bool,
    image_present: bool,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.params.get_list("uris") == ["isbn:9780306406157"]:
            return httpx.Response(
                200,
                json={
                    "entities": {},
                    "redirects": {},
                    "notFound": ["isbn:9780306406157"],
                },
            )
        if str(request.url).startswith(INVENTAIRE_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": "Q100",
                            "type": "works",
                            "uri": "wd:Q100",
                            "label": "Example Book",
                            "claims": {},
                        }
                    ]
                },
            )
        if request.url.params.get_list("uris") == ["wd:Q100"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "wd:Q100": {
                            "uri": "wd:Q100",
                            "labels": {"en": "Example Book"},
                            **(
                                {
                                    "image": {
                                        "url": "/img/entities/abcdef0123456789abcdef0123456789abcdef01"
                                    }
                                }
                                if image_present
                                else {}
                            ),
                            "claims": {
                                "wdt:P1476": ["Example Book"],
                                "wdt:P50": ["wd:Q42"],
                            },
                        }
                    },
                    "redirects": {},
                },
            )
        assert request.url.params.get_list("uris") == ["wd:Q42"]
        return httpx.Response(
            200,
            json={
                "entities": {
                    "wd:Q42": {
                        "uri": "wd:Q42",
                        "labels": {"en": "Ada Example"},
                        "claims": {},
                    }
                },
                "redirects": {},
            },
        )

    lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (_isbn(),),
        title="Example Book",
        authors=("Ada Example",),
    )
    provider = _provider(httpx.MockTransport(respond))
    plan = MetadataDiscoveryPlan(
        lookup.local_claims,
        (
            MetadataDiscoveryLane(
                "lane_" + "1" * 64,
                ProviderQueryKind.WORK,
                (_isbn().reference,),
                title=lookup.title,
                authors=lookup.authors,
            ),
            MetadataDiscoveryLane(
                "lane_" + "2" * 64,
                ProviderQueryKind.ISBN,
                (_isbn().reference,),
                matched_family="9780306406157",
                canonical_isbns=("9780306406157",),
            ),
        ),
    )
    provider_result = provider.observe(plan if missing_isbn else lookup)
    observation = (provider_result).observation
    if missing_isbn:
        assert {lane.kind: lane.status for lane in observation.lanes} == {
            ProviderQueryKind.ISBN: ProviderStatus.NO_MATCH,
            ProviderQueryKind.WORK: ProviderStatus.CANDIDATES,
        }

    assert observation.status is ProviderStatus.CANDIDATES
    if not missing_isbn:
        assert (
            qualify_provider_observation(observation, lookup).status
            is ProviderStatus.CANDIDATES
        )
    assert observation.candidates[0].identity == "inventaire-work-wd-Q100"
    assert observation.candidates[0].work_identity == "inventaire-work-wd-Q100"
    assert observation.candidates[0].claims
    assert observation.candidates[0].claims[0].kind is ClaimKind.TITLE
    assert len(requests) == 3 + int(missing_isbn)
    # A work entity image remains work-scoped; no edition identity is invented.
    assert len(provider_result.cover_descriptors) == int(image_present)
    for descriptor in provider_result.cover_descriptors:
        assert descriptor.provenance is not None
        assert descriptor.provenance.designation is CoverDesignation.WORK
        assert descriptor.provenance.edition_identity is None
        assert descriptor.provenance.work_identity == "inventaire-work-wd-Q100"
        assert descriptor.redirects is CoverRedirects.NONE
        assert descriptor.user_agent == SOURCE_USER_AGENT
    from dataclasses import replace

    from mechanical_librarian.domain.metadata_report import (
        TargetDestination,
        TargetFieldState,
    )
    from mechanical_librarian.domain.proposal_set import evaluate_report

    seed = synthetic_report("Example Book")
    report = MetadataReport.create(
        target=replace(
            seed.target,
            fields=tuple(
                replace(field, state=TargetFieldState.VALUE, value=("Ada Example",))
                if field.destination is TargetDestination.AUTHORS
                else field
                for field in seed.target.fields
            ),
        ),
        file=seed.file,
        local_claims=lookup.local_claims,
        local_reasons=("opening_claims",),
        providers=(observation,),
    )
    isbn = next(
        value
        for value in evaluate_report(report).results
        if value.destination.value == "isbn"
    )
    assert isbn.outcome.value != "propose_change"
    assert requests[int(missing_isbn)].url.path == "/api/search"
    assert requests[1 + int(missing_isbn)].url.path == "/api/entities/by-uris"


def test_latin_fold_reaches_inventaire_only_on_final_bounded_search() -> None:
    requests: list[httpx.Request] = []
    search_count = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal search_count
        requests.append(request)
        if request.url.path == "/api/search":
            search_count += 1
            return httpx.Response(
                200,
                json=(
                    {"results": []}
                    if search_count < 3
                    else {
                        "results": [{"id": "Q100", "type": "works", "uri": "wd:Q100"}]
                    }
                ),
            )
        if request.url.params.get_list("uris") == ["wd:Q100"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "wd:Q100": {
                            "uri": "wd:Q100",
                            "labels": {"en": "Cafe: Notes"},
                            "claims": {
                                "wdt:P1476": ["Cafe: Notes"],
                                "wdt:P50": ["wd:Q42"],
                            },
                        }
                    },
                    "redirects": {},
                },
            )
        assert request.url.params.get_list("uris") == ["wd:Q42"]
        return httpx.Response(
            200,
            json={
                "entities": {
                    "wd:Q42": {
                        "uri": "wd:Q42",
                        "labels": {"en": "Jose"},
                        "claims": {},
                    }
                },
                "redirects": {},
            },
        )

    observation = (
        _provider(httpx.MockTransport(respond))
        .observe(
            MetadataLookup(
                ProviderQueryKind.WORK,
                (),
                title="Caf\N{LATIN SMALL LETTER E WITH ACUTE}: Notes",
                authors=("Jos\N{LATIN SMALL LETTER E WITH ACUTE}",),
            )
        )
        .observation
    )

    searches = [request for request in requests if request.url.path == "/api/search"]
    assert [
        "Caf\N{LATIN SMALL LETTER E WITH ACUTE}: Notes Jos\N{LATIN SMALL LETTER E WITH ACUTE}",
        "Caf\N{LATIN SMALL LETTER E WITH ACUTE} Jos\N{LATIN SMALL LETTER E WITH ACUTE}",
        "Cafe Jose",
    ] == [request.url.params["search"] for request in searches]
    assert observation.dispatch_lineage is not None
    assert observation.dispatch_lineage.rung is WorkDispatchRung.PUNCTUATION_FOLDED
    assert observation.dispatch_lineage.transformations[-1] is (
        WorkTitleTransformationFamily.LATIN_COMBINING_MARKS
    )
    assert (3, 2) == (
        observation.request_accounting.initial_dispatches,
        observation.request_accounting.retry_dispatches,
    )


def test_malformed_optional_search_rows_are_diagnosed_and_ignored() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/search"
        return httpx.Response(
            200,
            json={"results": [{"type": "editions", "uri": "wd:Q1"}]},
        )

    observation = (
        _provider(httpx.MockTransport(respond))
        .observe(
            MetadataLookup(
                ProviderQueryKind.WORK,
                (_isbn(),),
                title="Example Book",
                authors=("Ada Example",),
            )
        )
        .observation
    )

    assert observation.status is ProviderStatus.NO_MATCH
    assert observation.diagnostics[0].count >= 1


@pytest.mark.parametrize(
    "redirects",
    (
        {},
        {"isbn:9780306406157": "inv:different-edition"},
        {
            "isbn:9780306406157": "inv:unrequested-edition",
            "isbn:9780000000002": "inv:unrequested-edition",
        },
    ),
    ids=("absent", "mismatched_target", "ambiguous"),
)
def test_malformed_isbn_redirects_are_rejected(redirects: dict[str, str]) -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "entities": {
                    "inv:unrequested-edition": {
                        "uri": "inv:unrequested-edition",
                        "labels": {"en": "Unrequested"},
                        "claims": {"wdt:P212": ["9780306406157"]},
                    }
                },
                "redirects": redirects,
            },
        )

    observation = _provider(httpx.MockTransport(respond)).observe(_lookup()).observation

    assert observation.status is ProviderStatus.MALFORMED


@pytest.mark.parametrize(
    "image",
    (
        "https://attacker.invalid/cover.jpg",
        {},
        {"url": "https://attacker.invalid/cover.jpg"},
        {"url": None},
    ),
)
def test_hostile_cover_path_rejects_the_candidate_projection(image) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        uris = request.url.params.get_list("uris")
        if uris == ["isbn:9780306406157"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "inv:edition-one": {
                            "uri": "inv:edition-one",
                            "image": image,
                            "labels": {"en": "Example Book"},
                            "claims": {
                                "wdt:P212": ["9780306406157"],
                                "wdt:P629": ["wd:Q100"],
                            },
                        }
                    },
                    "redirects": {"isbn:9780306406157": "inv:edition-one"},
                },
            )
        assert uris == ["wd:Q100"]
        return httpx.Response(
            200,
            json={
                "entities": {
                    "wd:Q100": {
                        "uri": "wd:Q100",
                        "labels": {"en": "Example Book"},
                        "claims": {},
                    }
                },
                "redirects": {},
            },
        )

    observation = _provider(httpx.MockTransport(respond)).observe(_lookup()).observation

    assert observation.status is ProviderStatus.MALFORMED


@pytest.mark.parametrize(
    ("label_entities", "expected_publisher"),
    (
        ({}, None),
        ({"wd:Q200": {"uri": "wd:Q200"}}, None),
        (
            {
                "wd:Q200": {
                    "uri": "wd:Q200",
                    "labels": {"en": 7, "fromclaims": "Fallback Press"},
                }
            },
            "Fallback Press",
        ),
        (
            {
                "wd:Q200": {
                    "uri": "wd:Q200",
                    "labels": {
                        "en": "x" * (MAX_SCALAR_CHARACTERS + 1),
                        "fromclaims": "Bounded Press",
                    },
                }
            },
            "Bounded Press",
        ),
        (
            {
                "wd:Q200": {
                    "uri": "wd:Q200",
                    "labels": {
                        "en": 7,
                        "fromclaims": "x" * (MAX_SCALAR_CHARACTERS + 1),
                    },
                }
            },
            None,
        ),
    ),
    ids=(
        "missing_entity",
        "absent_labels",
        "malformed_preferred_fallback",
        "oversized_preferred_fallback",
        "all_unusable",
    ),
)
def test_optional_label_failures_preserve_other_candidate_evidence(
    label_entities: dict[str, object], expected_publisher: str | None
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        uris = request.url.params.get_list("uris")
        if uris == ["isbn:9780306406157"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "inv:edition-one": {
                            "uri": "inv:edition-one",
                            "labels": {"en": "Example Book"},
                            "claims": {
                                "wdt:P212": ["9780306406157"],
                                "wdt:P1476": ["Example Book"],
                                "wdt:P123": ["wd:Q200"],
                            },
                        }
                    },
                    "redirects": {"isbn:9780306406157": "inv:edition-one"},
                },
            )
        assert uris == ["wd:Q200"]
        assert request.url.params.get_list("attributes") == ["labels"]
        return httpx.Response(200, json={"entities": label_entities, "redirects": {}})

    observation = _provider(httpx.MockTransport(respond)).observe(_lookup()).observation

    assert observation.status is ProviderStatus.CANDIDATES
    claims = observation.candidates[0].claims
    assert any(
        claim.kind is ClaimKind.TITLE and claim.value == "Example Book"
        for claim in claims
    )
    publishers = [claim.value for claim in claims if claim.kind is ClaimKind.PUBLISHER]
    assert publishers == ([] if expected_publisher is None else [expected_publisher])
    assert observation.diagnostics
    assert observation.diagnostics[0].count >= 1


@pytest.mark.parametrize(
    ("failure", "label_attempts", "category", "outcome"),
    (
        ("404", 1, "http_404", "terminal"),
        ("503", 3, "http_503", "exhausted"),
        ("timeout", 3, "transport_read_timeout", "exhausted"),
    ),
)
def test_optional_label_transport_failures_preserve_edition_evidence(
    failure: str,
    label_attempts: int,
    category: str,
    outcome: str,
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        uris = request.url.params.get_list("uris")
        if uris == ["isbn:9780306406157"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "inv:edition-one": {
                            "uri": "inv:edition-one",
                            "labels": {"en": "Example Book"},
                            "image": {
                                "url": "/img/entities/0123456789abcdef0123456789abcdef01234567"
                            },
                            "claims": {
                                "wdt:P212": ["9780306406157"],
                                "wdt:P1476": ["Example Book"],
                                "wdt:P123": ["wd:Q200"],
                                "wdt:P407": ["wd:Q1860"],
                                "wdt:P629": ["wd:Q100"],
                            },
                        }
                    },
                    "redirects": {"isbn:9780306406157": "inv:edition-one"},
                },
            )
        if uris == ["wd:Q100"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "wd:Q100": {
                            "uri": "wd:Q100",
                            "labels": {"en": "Example Book"},
                            "claims": {},
                        }
                    },
                    "redirects": {},
                },
            )
        assert set(uris) == {"wd:Q1860", "wd:Q200"}
        assert request.url.params.get_list("attributes") == ["labels"]
        if failure == "404":
            return httpx.Response(404, json={"status": 404})
        if failure == "503":
            return httpx.Response(503, json={"status": 503})
        raise httpx.ReadTimeout("synthetic timeout", request=request)

    provider = _provider(httpx.MockTransport(respond))
    provider_result = provider.observe(_lookup())
    observation = (provider_result).observation

    assert observation.status is ProviderStatus.CANDIDATES
    claims = observation.candidates[0].claims
    assert {
        (claim.kind, claim.value)
        for claim in claims
        if claim.kind in {ClaimKind.ISBN, ClaimKind.TITLE}
    } == {
        (ClaimKind.ISBN, "9780306406157"),
        (ClaimKind.TITLE, "Example Book"),
    }
    assert not any(
        claim.kind in {ClaimKind.PUBLISHER, ClaimKind.LANGUAGE} for claim in claims
    )
    assert provider_result.cover_descriptors[0].provenance is not None
    assert (
        provider_result.cover_descriptors[0].provenance.designation
        is CoverDesignation.EXACT_EDITION
    )
    assert len(requests) == 2 + label_attempts
    assert observation.request_accounting.logical_requests == 3
    assert observation.request_accounting.initial_dispatches == 3
    assert observation.request_accounting.retry_dispatches == label_attempts - 1
    assert provider_result.evidence.attempt_records is not None
    assert len(provider_result.evidence.attempt_records) == 2 + label_attempts
    assert provider_result.evidence.attempt_records is not None
    assert provider_result.evidence.attempt_records[-1].category == category
    assert provider_result.evidence.attempt_records is not None
    assert provider_result.evidence.attempt_records[-1].outcome == outcome
    assert provider_result.evidence.incomplete_causes is not None
    assert provider_result.evidence.incomplete_causes == ()
    assert observation.diagnostics == ()


@pytest.mark.parametrize(
    ("guard", "cause"),
    (("aggregate", "aggregate_bytes"), ("deadline", "deadline")),
)
def test_optional_label_predispatch_refusal_preserves_edition_evidence(
    monkeypatch: pytest.MonkeyPatch,
    guard: str,
    cause: str,
) -> None:
    now = [10.0]
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        uris = request.url.params.get_list("uris")
        if uris == ["isbn:9780306406157"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "inv:edition-one": {
                            "uri": "inv:edition-one",
                            "labels": {"en": "Example Book"},
                            "image": {
                                "url": "/img/entities/0123456789abcdef0123456789abcdef01234567"
                            },
                            "claims": {
                                "wdt:P212": ["9780306406157"],
                                "wdt:P1476": ["Example Book"],
                                "wdt:P123": ["wd:Q200"],
                                "wdt:P407": ["wd:Q1860"],
                                "wdt:P629": ["wd:Q100"],
                            },
                        }
                    },
                    "redirects": {"isbn:9780306406157": "inv:edition-one"},
                },
            )
        assert uris == ["wd:Q100"]
        return httpx.Response(
            200,
            json={
                "entities": {
                    "wd:Q100": {
                        "uri": "wd:Q100",
                        "labels": {"en": "Example Book"},
                        "claims": {},
                    }
                },
                "redirects": {},
            },
        )

    provider = _provider(
        httpx.MockTransport(respond),
        clock=lambda: now[0],
    )
    optional_label_entities = provider._optional_label_entities  # noqa: SLF001

    def refuse_optional_labels(
        uris: tuple[str, ...],
        *,
        deadline: float | None,
        detail: bool = True,
    ) -> tuple[dict[str, Any], ...]:
        if detail:
            if guard == "aggregate":
                provider._session.remaining_response_bytes = 0  # noqa: SLF001
            else:
                now[0] = 11.0
        return optional_label_entities(uris, deadline=deadline, detail=detail)

    monkeypatch.setattr(provider, "_optional_label_entities", refuse_optional_labels)
    provider_result = provider.observe(
        _lookup(),
        deadline=11.0 if guard == "deadline" else None,
    )
    observation = (provider_result).observation

    assert observation.status is ProviderStatus.CANDIDATES
    claims = observation.candidates[0].claims
    assert {
        (claim.kind, claim.value)
        for claim in claims
        if claim.kind in {ClaimKind.ISBN, ClaimKind.TITLE}
    } == {
        (ClaimKind.ISBN, "9780306406157"),
        (ClaimKind.TITLE, "Example Book"),
    }
    assert not any(
        claim.kind in {ClaimKind.PUBLISHER, ClaimKind.LANGUAGE} for claim in claims
    )
    assert provider_result.cover_descriptors[0].provenance is not None
    assert (
        provider_result.cover_descriptors[0].provenance.designation
        is CoverDesignation.EXACT_EDITION
    )
    assert provider_result.evidence.incomplete_causes is not None
    assert [
        record.cause.value for record in provider_result.evidence.incomplete_causes
    ] == [cause]
    accounting = observation.request_accounting
    assert accounting.logical_requests == 3
    assert accounting.initial_dispatches == 2
    assert accounting.retry_dispatches == 0
    assert accounting.replays == 0
    assert accounting.undispatched_incomplete == 1
    assert provider_result.evidence.attempt_records is not None
    assert len(provider_result.evidence.attempt_records) == 2
    assert len(requests) == 2
    assert observation.diagnostics == ()


def test_optional_label_absence_preserves_work_search_evidence() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/search":
            return httpx.Response(
                200,
                json={"results": [{"id": "Q100", "type": "works", "uri": "wd:Q100"}]},
            )
        uris = request.url.params.get_list("uris")
        if uris == ["wd:Q100"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "wd:Q100": {
                            "uri": "wd:Q100",
                            "labels": {"en": "Example Book"},
                            "image": {
                                "url": "/img/entities/abcdef0123456789abcdef0123456789abcdef01"
                            },
                            "claims": {
                                "wdt:P1476": ["Example Book"],
                                "wdt:P50": ["wd:Q42"],
                            },
                        }
                    },
                    "redirects": {},
                },
            )
        assert uris == ["wd:Q42"]
        return httpx.Response(404, json={"status": 404})

    lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (_isbn(),),
        title="Example Book",
        authors=("Ada Example",),
    )
    provider = _provider(httpx.MockTransport(respond))
    provider_result = provider.observe(lookup)
    observation = (provider_result).observation

    assert observation.status is ProviderStatus.CANDIDATES
    candidate = observation.candidates[0]
    assert any(
        claim.kind is ClaimKind.TITLE and claim.value == "Example Book"
        for claim in candidate.claims
    )
    authors = tuple(
        claim for claim in candidate.claims if claim.kind is ClaimKind.CREATOR
    )
    assert len(authors) == 1
    assert authors[0].role == "author"
    assert authors[0].state is FieldState.ABSENT
    assert (
        qualify_provider_observation(observation, lookup).status
        is ProviderStatus.NO_MATCH
    )
    assert provider_result.cover_descriptors[0].provenance is not None
    assert (
        provider_result.cover_descriptors[0].provenance.designation
        is CoverDesignation.WORK
    )
    assert len(requests) == 3
    assert observation.request_accounting.logical_requests == 3
    assert observation.request_accounting.initial_dispatches == 3
    assert observation.request_accounting.retry_dispatches == 0
    assert provider_result.evidence.attempt_records is not None
    assert len(provider_result.evidence.attempt_records) == 3
    assert provider_result.evidence.attempt_records is not None
    assert provider_result.evidence.attempt_records[-1].category == "http_404"
    assert provider_result.evidence.attempt_records is not None
    assert provider_result.evidence.attempt_records[-1].outcome == "terminal"
    assert observation.diagnostics == ()


@pytest.mark.parametrize(
    "named",
    (("Q301", "Q302"), ("Q301",), ("Q302",), None),
    ids=("both", "first", "second", "labels_refused"),
)
def test_a_work_in_two_series_never_gives_its_number_to_the_one_it_could_name(
    named: tuple[str, ...] | None,
) -> None:
    """Inventaire states one number for the work, not one for each series, so
    the number has no owner however many of the names resolve (#2530)."""
    names = {"Q301": "Example World", "Q302": "Example Watch"}

    def respond(request: httpx.Request) -> httpx.Response:
        uris = request.url.params.get_list("uris")
        if request.url.path == "/api/search":
            return httpx.Response(
                200,
                json={"results": [{"id": "Q100", "type": "works", "uri": "wd:Q100"}]},
            )
        if uris == ["wd:Q100"]:
            entities: dict[str, object] = {
                "wd:Q100": {
                    "uri": "wd:Q100",
                    "labels": {"en": "Example Book"},
                    "claims": {
                        "wdt:P1476": ["Example Book"],
                        "wdt:P50": ["wd:Q42"],
                        "wdt:P179": ["wd:Q301", "wd:Q302"],
                        "wdt:P1545": ["8"],
                    },
                }
            }
        elif named is None:
            return httpx.Response(404, json={"status": 404})
        else:
            entities = {
                f"wd:{key}": {
                    "uri": f"wd:{key}",
                    "labels": {"en": name},
                    "claims": {},
                }
                for key, name in (("Q42", "Ada Example"), *names.items())
                if key == "Q42" or key in named
            }
        return httpx.Response(200, json={"entities": entities, "redirects": {}})

    observation = (
        _provider(httpx.MockTransport(respond))
        .observe(
            MetadataLookup(
                ProviderQueryKind.WORK,
                (_isbn(),),
                title="Example Book",
                authors=("Ada Example",),
            )
        )
        .observation
    )

    claims = observation.candidates[0].claims
    series = tuple(claim for claim in claims if claim.kind is ClaimKind.SERIES)
    assert [claim.value for claim in series] == [
        names[key] if named and key in named else None for key in ("Q301", "Q302")
    ]
    # No number stands beside a name, where it would read as that series' own.
    assert not [c for c in claims if c.kind is ClaimKind.SERIES_SEQUENCE]
    assert (
        _series_from_claims(
            tuple(
                claim
                for claim in claims
                if claim.kind in {ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE}
            )
        )
        is None
    )


@pytest.mark.parametrize("order", (("Q301", "Q302"), ("Q302", "Q301")))
def test_a_title_numbered_in_one_of_two_series_still_matches(
    order: tuple[str, str],
) -> None:
    """The unstated number refuses no title, wherever its series is listed."""
    title, authors = "Example Book (Example Watch, Book 8)", ("Ada Example",)
    candidate = _work_candidate(
        "inventaire",
        {
            "uri": "wd:Q100",
            "labels": {"en": "Example Book"},
            "claims": {
                "wdt:P1476": ["Example Book"],
                "wdt:P50": ["wd:Q42"],
                "wdt:P179": [f"wd:{key}" for key in order],
                "wdt:P1545": ["8"],
            },
        },
        (),
        {
            "wd:Q42": "Ada Example",
            "wd:Q301": "Example World",
            "wd:Q302": "Example Watch",
        },
    )
    admitted = [
        provider_candidate_work_identity_admission(
            candidate,
            title,
            authors,
            dispatch_lineage=WorkDispatchLineage(query.rung, query.transformations),
        ).admitted
        for query in work_query_ladder(title, authors)
        if query.transformations
    ]
    assert admitted and all(admitted)


def test_mixed_label_keys_omit_only_the_dependent_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _provider(
        httpx.MockTransport(
            lambda request: (_ for _ in ()).throw(AssertionError(request.url))
        )
    )

    def request(
        _url: str,
        params: dict[str, str] | httpx.QueryParams,
        *,
        deadline: float | None,
        query_retry: bool = False,
    ) -> dict[str, object]:
        del deadline, query_retry
        query = httpx.QueryParams(params)
        uris = query.get_list("uris")
        if uris == ["isbn:9780306406157"]:
            return {
                "entities": {
                    "inv:edition-one": {
                        "uri": "inv:edition-one",
                        "labels": {"en": "Example Book"},
                        "image": {
                            "url": "/img/entities/0123456789abcdef0123456789abcdef01234567"
                        },
                        "claims": {
                            "wdt:P212": ["9780306406157"],
                            "wdt:P1476": ["Example Book"],
                            "wdt:P123": ["wd:Q200"],
                            "wdt:P629": ["wd:Q100"],
                        },
                    }
                },
                "redirects": {"isbn:9780306406157": "inv:edition-one"},
            }
        if uris == ["wd:Q100"]:
            return {
                "entities": {
                    "wd:Q100": {
                        "uri": "wd:Q100",
                        "labels": {"en": "Example Book"},
                        "claims": {},
                    }
                },
                "redirects": {},
            }
        assert uris == ["wd:Q200"]
        return {
            "entities": {
                "wd:Q200": {
                    "uri": "wd:Q200",
                    "labels": {1: "numeric key", "en": 7},
                }
            },
            "redirects": {},
        }

    monkeypatch.setattr(provider, "_request", request)

    provider_result = provider.observe(_lookup())
    observation = (provider_result).observation

    assert observation.status is ProviderStatus.CANDIDATES
    claims = observation.candidates[0].claims
    assert any(
        claim.kind is ClaimKind.ISBN and claim.value == "9780306406157"
        for claim in claims
    )
    assert any(
        claim.kind is ClaimKind.TITLE and claim.value == "Example Book"
        for claim in claims
    )
    assert not any(claim.kind is ClaimKind.PUBLISHER for claim in claims)
    assert provider_result.cover_descriptors
    assert observation.diagnostics[0].count == 2


def test_rate_limit_without_recovery_window_is_terminal() -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.url == httpx.URL(INVENTAIRE_ENTITIES_URL).copy_add_param(
            "uris", "isbn:9780306406157"
        ).copy_add_param("attributes", "claims").copy_add_param(
            "attributes", "labels"
        ).copy_add_param("attributes", "image").copy_add_param("lang", "en")
        return httpx.Response(429, json={"status": 429})

    observation = _provider(httpx.MockTransport(respond)).observe(_lookup()).observation

    assert observation.status is ProviderStatus.RATE_LIMITED
    assert calls == 1


def test_a_long_retry_after_is_recorded_though_the_429_is_not_retried() -> None:
    # An hour's wait stays terminal for the request, but the hour is recorded
    # so recovery can wait that long instead of its default (#2432).
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429, headers={"retry-after": "3600"}, json={"status": 429}
        )

    result = _provider(httpx.MockTransport(respond)).observe(_lookup())

    assert result.observation.status is ProviderStatus.RATE_LIMITED
    assert calls == 1
    records = result.evidence.attempt_records
    assert records is not None
    assert ("http_429", 3_600.0, "terminal") == (
        records[-1].category,
        records[-1].delay_seconds,
        records[-1].outcome,
    )


@pytest.mark.parametrize(
    ("status_code", "expected"),
    ((302, ProviderStatus.UNAVAILABLE), (404, ProviderStatus.NO_MATCH)),
    ids=("redirect", "ordinary_absence"),
)
def test_redirect_and_absence_are_terminal_typed_states(
    status_code: int, expected: ProviderStatus
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            status_code,
            headers={"location": "https://attacker.invalid/redirect"},
            json={"status": status_code},
        )

    observation = _provider(httpx.MockTransport(respond)).observe(_lookup()).observation

    assert observation.status is expected
    assert len(requests) == 1


def test_oversized_response_is_rejected_before_mapping() -> None:
    def respond(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"padding": "x" * 512})

    observation = (
        _provider(httpx.MockTransport(respond), maximum_bytes=128)
        .observe(_lookup())
        .observation
    )

    assert observation.status is ProviderStatus.OVERSIZED


def test_pacer_enforces_one_shared_request_start_second() -> None:
    now = [10.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    pacer = InventairePacer(clock=lambda: now[0], sleep=sleep)

    assert pacer.wait(None) is True
    assert pacer.wait(None) is True
    assert sleeps == [1.0]


def test_transient_request_stops_after_three_attempts() -> None:
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(503, json={"status": 503})
        return httpx.Response(404, json={"status": 404})

    observation = _provider(httpx.MockTransport(respond)).observe(_lookup()).observation

    assert observation.status is ProviderStatus.NO_MATCH
    assert calls == 3
    assert observation.request_accounting.logical_requests == 1
    assert observation.request_accounting.initial_dispatches == 1
    assert observation.request_accounting.retry_dispatches == 2


def test_identifier_candidate_without_work_identity_preserves_work_search() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/search":
            return httpx.Response(200, json={"results": []})
        return httpx.Response(
            200,
            json={
                "entities": {
                    "inv:edition-one": {
                        "uri": "inv:edition-one",
                        "labels": {"en": "Example Book"},
                        "claims": {
                            "wdt:P212": ["9780306406157"],
                            "wdt:P1476": ["Example Book"],
                        },
                    }
                },
                "redirects": {"isbn:9780306406157": "inv:edition-one"},
            },
        )

    claim = _isbn()
    plan = MetadataDiscoveryPlan(
        (claim,),
        (
            MetadataDiscoveryLane(
                "lane_" + "1" * 64,
                ProviderQueryKind.WORK,
                (claim.reference,),
                title="Example Book",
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
    observation = _provider(httpx.MockTransport(respond)).observe(plan).observation

    assert observation.status is ProviderStatus.CANDIDATES
    assert [request.url.path for request in requests] == [
        "/api/entities/by-uris",
        "/api/search",
    ]
    # An edition that names no work states no relation to one.
    assert observation.candidates[0].work_identity == "unresolved"
    assert observation.candidates[0].evidence == ()
    assert observation.request_accounting.logical_requests == 2
    assert observation.request_accounting.initial_dispatches == 2


def test_exact_missing_isbn_is_no_match() -> None:
    observation = (
        _provider(
            httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    json={
                        "entities": {},
                        "redirects": {},
                        "notFound": ["isbn:9780306406157"],
                    },
                )
            )
        )
        .observe(_lookup())
        .observation
    )
    assert observation.status is ProviderStatus.NO_MATCH
    assert observation.candidates == ()
    assert observation.input_references == (_isbn().reference,)


@pytest.mark.parametrize(
    "missing",
    (
        None,
        "isbn:9780306406157",
        {},
        [],
        ["isbn:9780000000002"],
        ["isbn:9780306406157", "isbn:9780306406157"],
        [1],
    ),
)
def test_missing_isbn_envelope_requires_exact_negative_membership(
    missing: object,
) -> None:
    observation = (
        _provider(
            httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    json={"entities": {}, "redirects": {}, "notFound": missing},
                )
            )
        )
        .observe(_lookup())
        .observation
    )
    assert observation.status is ProviderStatus.MALFORMED
    assert observation.candidates == ()


@pytest.mark.parametrize(
    "entities,redirects",
    (
        ({}, {"isbn:9780306406157": "inv:edition-one"}),
        ({"inv:edition-one": {"uri": "inv:edition-one", "claims": {}}}, {}),
    ),
)
def test_negative_isbn_contradictions_fail_before_absence(
    entities: dict[str, object], redirects: dict[str, str]
) -> None:
    observation = (
        _provider(
            httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    json={
                        "entities": entities,
                        "redirects": redirects,
                        "notFound": ["isbn:9780306406157"],
                    },
                )
            )
        )
        .observe(_lookup())
        .observation
    )
    assert observation.status is ProviderStatus.MALFORMED


@pytest.mark.parametrize(
    "matching,unresolved,expected,count",
    (
        (1, False, ProviderStatus.CANDIDATES, 1),
        (0, False, ProviderStatus.NO_MATCH, 0),
        (2, False, ProviderStatus.CANDIDATES, 2),
        (3, False, ProviderStatus.CANDIDATE_LIMIT_EXCEEDED, 0),
        (1, True, ProviderStatus.CANDIDATE_LIMIT_EXCEEDED, 0),
    ),
)
def test_three_search_rows_prune_only_explicit_wrong_work(
    matching: int, unresolved: bool, expected: ProviderStatus, count: int
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/search":
            assert request.url.params["limit"] == "3"
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"id": f"Q{index}", "type": "works", "uri": f"wd:Q{index}"}
                        for index in range(3)
                    ]
                },
            )
        uris = request.url.params.get_list("uris")
        if uris == ["wd:Q42"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "wd:Q42": {
                            "uri": "wd:Q42",
                            "labels": {"en": "Ada Example"},
                            "claims": {},
                        }
                    },
                    "redirects": {},
                },
            )
        assert uris == ["wd:Q0", "wd:Q1", "wd:Q2"]
        return httpx.Response(
            200,
            json={
                "entities": {
                    f"wd:Q{index}": {
                        "uri": f"wd:Q{index}",
                        "claims": {
                            "wdt:P1476": [
                                "Example Book" if index < matching else "Other Book"
                            ],
                            "wdt:P50": []
                            if unresolved and index >= matching
                            else ["wd:Q42"],
                        },
                        "image": {"url": "/img/entities/" + str(index) * 40},
                    }
                    for index in range(3)
                },
                "redirects": {},
            },
        )

    lookup = MetadataLookup(
        ProviderQueryKind.WORK, (), title="Example Book", authors=("Ada Example",)
    )
    provider = _provider(httpx.MockTransport(respond))
    provider_result = provider.observe(lookup)
    observation = (provider_result).observation
    assert observation.status is expected
    assert len(observation.candidates) == count
    searches = [request for request in requests if request.url.path == "/api/search"]
    assert len(searches) == (
        2 if expected is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED else 1
    )
    qualified = qualify_provider_observation(observation, lookup)
    assert qualified.status is (ProviderStatus.NO_MATCH if matching == 2 else expected)
    if matching == 1 and not unresolved:
        assert {
            descriptor.provenance.work_identity
            for descriptor in provider_result.cover_descriptors
            if descriptor.provenance is not None
        } == {"inventaire-work-wd-Q0"}
        assert qualified.dispatch_lineage == observation.dispatch_lineage
    assert observation.request_accounting.initial_dispatches == 3
    assert observation.request_accounting.retry_dispatches == (
        1 if len(searches) == 2 else 0
    )


@pytest.mark.parametrize("second_label", (None, {"en": 123}, {"en": "Other Author"}))
def test_incomplete_or_different_p50_authors_cannot_become_single_author(
    second_label: object,
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search":
            return httpx.Response(
                200, json={"results": [{"id": "Q1", "uri": "wd:Q1", "type": "works"}]}
            )
        if request.url.params.get_list("uris") == ["wd:Q1"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "wd:Q1": {
                            "uri": "wd:Q1",
                            "claims": {
                                "wdt:P1476": ["Example Book"],
                                "wdt:P50": ["wd:Q42", "wd:Q43"],
                            },
                        }
                    },
                    "redirects": {},
                },
            )
        return httpx.Response(
            200,
            json={
                "entities": {
                    "wd:Q42": {"uri": "wd:Q42", "labels": {"en": "Ada Example"}},
                    "wd:Q43": {"uri": "wd:Q43", "labels": second_label},
                },
                "redirects": {},
            },
        )

    lookup = MetadataLookup(
        ProviderQueryKind.WORK, (), title="Example Book", authors=("Ada Example",)
    )
    observation = _provider(httpx.MockTransport(respond)).observe(lookup).observation
    assert (
        qualify_provider_observation(observation, lookup).status
        is ProviderStatus.NO_MATCH
    )
    if second_label != {"en": "Other Author"}:
        authors = [
            claim
            for claim in observation.candidates[0].claims
            if claim.kind is ClaimKind.CREATOR
        ]
        assert len(authors) == 2
        assert all(claim.role == "author" for claim in authors)
        assert sum(claim.state is FieldState.ABSENT for claim in authors) == 1


@pytest.mark.parametrize("key", ["wdt:P1476", "wdt:P1680"])
def test_http_title_rejection_retains_identifier(key: str) -> None:
    entity = {
        "uri": "inv:edition-one",
        "labels": {"en": "Example Book"},
        "claims": {"wdt:P212": ["9780306406157"], key: ["Example\u200b Book"]},
    }
    observation = (
        _provider(
            httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    json={
                        "entities": {"inv:edition-one": entity},
                        "redirects": {"isbn:9780306406157": "inv:edition-one"},
                    },
                )
            )
        )
        .observe(_lookup())
        .observation
    )
    assert observation.status is ProviderStatus.CANDIDATES
    claims = observation.candidates[0].claims
    kind = ClaimKind.TITLE if key == "wdt:P1476" else ClaimKind.SUBTITLE
    assert any(
        claim.kind is kind
        and claim.state is FieldState.MALFORMED
        and claim.value is None
        for claim in claims
    )
    assert any(
        claim.kind is ClaimKind.ISBN and claim.value == "9780306406157"
        for claim in claims
    )


def test_entity_label_title_rejection_uses_same_ingress() -> None:
    candidate = _work_candidate(
        "inventaire",
        {"uri": "wd:Q100", "claims": {}},
        (),
        {"wd:Q100": "Example\u200b Book"},
    )
    assert candidate.claims[0].kind is ClaimKind.TITLE
    assert candidate.claims[0].state is FieldState.MALFORMED
    assert candidate.claims[0].value is None


@pytest.mark.parametrize("rows", (1, 3))
@pytest.mark.parametrize(
    "target_author", ("Ada Example", "Example, Ada", "Other Author")
)
def test_complete_discovery_preserves_negative_only_creator_equivalence(
    rows, target_author
):
    from tests.support.genre_reports import inventaire_genre_report

    report, requests = inventaire_genre_report(
        "Ada Example", rows, target_author=target_author
    )
    observation = MetadataReport.from_json(report.to_json()).providers[0]
    expected = (
        ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
        if rows == 3 and target_author != "Other Author"
        else ProviderStatus.CANDIDATES
        if target_author == "Ada Example"
        else ProviderStatus.NO_MATCH
    )
    assert observation.status is expected
    assert len(observation.candidates) == (
        1 if rows == 1 and target_author == "Ada Example" else 0
    )
    assert len(requests) == (
        4 if expected is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED else 3
    )
    assert observation.request_accounting.initial_dispatches == 3
    assert observation.request_accounting.retry_dispatches == (
        1 if expected is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED else 0
    )
    assert observation.lanes
    assert report.schema_version == CURRENT_REPORT_SCHEMA


@pytest.mark.parametrize(
    "shape", ("absent", "null", "missing_binding", "unknown_media")
)
def test_isbn_without_image_reaches_persisted_authority(tmp_path, shape):
    from contextlib import closing
    from unittest.mock import Mock, patch

    from mechanical_librarian.adapters.cover_evidence_observer import (
        CoverEvidenceObserver,
    )
    from mechanical_librarian.adapters.persistence.cover_artifacts import (
        CoverArtifactStore,
    )
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.configuration import (
        ProviderConnectionConfiguration,
    )
    from mechanical_librarian.application.metadata_report import TargetSnapshot
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase
    from mechanical_librarian.domain.cover_evidence import CoverSourceState
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.audiobook_reports import publish_audiobook_preview
    from tests.support.proposal_evidence import _publication_local_isbn

    requests = []

    def respond(request):
        requests.append(request)
        uris = request.url.params.get_list("uris")
        if uris == ["isbn:9780306406157"]:
            claims = {"wdt:P212": ["9780306406157"]}
            if shape != "missing_binding":
                claims["wdt:P629"] = ["wd:Q100"]
            entity: dict[str, object] = {
                "uri": "inv:edition-one",
                "labels": {"en": "Example Book"},
                "claims": claims,
            }
            if shape == "null":
                entity["image"] = None
            entities = {"inv:edition-one": entity}
            redirects = {"isbn:9780306406157": "inv:edition-one"}
        else:
            assert uris == ["wd:Q100"]
            entities = {
                "wd:Q100": {
                    "uri": "wd:Q100",
                    "labels": {"en": "Example Book"},
                    "claims": {},
                }
            }
            redirects = {}
        return httpx.Response(200, json={"entities": entities, "redirects": redirects})

    local = _publication_local_isbn() if shape == "unknown_media" else _isbn()
    result = _provider(httpx.MockTransport(respond)).observe(
        MetadataLookup(ProviderQueryKind.ISBN, (local,), matched_family="9780306406157")
    )
    assert result.observation.status is ProviderStatus.CANDIDATES
    assert len(requests) == (1 if shape == "missing_binding" else 2)
    assert len(result.cover_descriptors) == int(shape != "missing_binding")
    for descriptor in result.cover_descriptors:
        assert descriptor.url is None
        assert descriptor.terminal_state is CoverSourceState.ABSENT
        assert descriptor.provenance is not None
        assert descriptor.provenance.designation is CoverDesignation.EXACT_EDITION
        candidate = result.observation.candidates[0]
        assert descriptor.provenance.edition_identity == candidate.identity
        assert descriptor.provenance.work_identity == candidate.work_identity
    target = Mock()
    with patch(
        "mechanical_librarian.adapters.cover_evidence_observer.fetch_remote_cover"
    ) as fetch:
        observer = CoverEvidenceObserver(
            target,
            CoverArtifactStore(tmp_path / "artifacts"),
            (ProviderConnectionConfiguration("inventaire", True, True, None),),
        )
        snapshot = TargetSnapshot("ebook", "Example Book", (), None)
        current = observer.observe_current(snapshot, ())
        covers = observer.observe(
            snapshot,
            (result.observation,),
            current,
            result.cover_descriptors,
        )
    fetch.assert_not_called()
    target.read_cover.assert_not_called()
    assert all(cover.state is CoverSourceState.ABSENT for cover in covers)
    assert all(cover.artifact is None for cover in covers)
    seed = synthetic_report("Example Book")
    report = MetadataReport.create(
        target=seed.target,
        file=seed.file,
        local_claims=(local,),
        local_reasons=("opening_claims",),
        providers=(result.observation,),
        cover_sources=covers,
    )
    assert MetadataReport.from_json(report.to_json()) == report
    proposal = evaluate_report(report)
    isbn = next(
        value for value in proposal.results if value.destination.value == "isbn"
    )
    eligible = shape in {"absent", "null"}
    assert (isbn.outcome.value == "propose_change") is eligible
    cover = next(
        value for value in proposal.results if value.destination.value == "cover"
    )
    assert cover.selected_alternative_id is None
    assert cover.alternatives == ()
    if eligible:
        with closing(open_repository(tmp_path / "state.sqlite")) as repository:
            case_id, _ = publish_audiobook_preview(repository, report, ("isbn_form",))
            repository.persist_shadow_outcome(case_id, 4)
        with closing(open_repository(tmp_path / "state.sqlite")) as repository:
            detail = InspectCurrentReviewCase(repository).run(case_id)
            field = next(
                value for value in detail["fields"] if value["destination"] == "isbn"
            )
            assert field["automatic_decision"]["selected_value"] == {
                "kind": "text",
                "value": "9780306406157",
            }
            assert (
                repository._connection.execute(
                    "SELECT (SELECT count(*) FROM " + ALL_COVER_SELECTIONS + ") + "
                    "(SELECT count(*) FROM " + ALL_COVER_POINTERS + ") + "
                    "(SELECT count(*) FROM field_effects)"
                ).fetchone()[0]
                == 0
            )


def test_an_audiobook_alternative_work_lane_is_never_dispatched_here() -> None:
    """Only Audible asks an alternative title; this adapter suppresses it."""
    plan = alternative_work_plan()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"results": []})

    observation = _provider(httpx.MockTransport(handler)).observe(plan).observation

    assert requests
    assert not any(
        "Real" in str(request.url) or b"Real" in request.content for request in requests
    )
    assert [None] == [
        next(lane for lane in plan.lanes if lane.identity == value.identity).title_basis
        for value in observation.lanes
    ]
    assert len(requests) == observation.request_accounting.logical_requests


def test_works_found_out_of_identity_order_are_all_candidates() -> None:
    """#1498: the search's relevance order is not an observation's order.

    `wd:Q99` ranks first but its identity sorts after `wd:Q100`'s, so the
    lookup once raised from inside the adapter and ended unavailable.
    """

    def work(uri: str) -> dict[str, Any]:
        return {
            "uri": uri,
            "labels": {"en": "Example Book"},
            "claims": {"wdt:P1476": ["Example Book"], "wdt:P50": ["wd:Q42"]},
        }

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(INVENTAIRE_SEARCH_URL):
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"id": "Q99", "type": "works", "uri": "wd:Q99"},
                        {"id": "Q100", "type": "works", "uri": "wd:Q100"},
                    ]
                },
            )
        uris = request.url.params.get_list("uris")
        if uris == ["wd:Q42"]:
            return httpx.Response(
                200,
                json={
                    "entities": {
                        "wd:Q42": {
                            "uri": "wd:Q42",
                            "labels": {"en": "Ada Example"},
                            "claims": {},
                        }
                    },
                    "redirects": {},
                },
            )
        assert uris == ["wd:Q99", "wd:Q100"]
        return httpx.Response(
            200,
            json={"entities": {uri: work(uri) for uri in uris}, "redirects": {}},
        )

    lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (_isbn(),),
        title="Example Book",
        authors=("Ada Example",),
    )

    observation = _provider(httpx.MockTransport(respond)).observe(lookup).observation

    assert observation.status is ProviderStatus.CANDIDATES
    assert (
        "inventaire-work-wd-Q100",
        "inventaire-work-wd-Q99",
    ) == tuple(value.identity for value in observation.candidates)


def test_a_provider_503_is_still_unavailable_and_recovered() -> None:
    """#1498: the provider being down is not an adapter fault."""
    from mechanical_librarian.application.provider_recovery_policy import (
        provider_recovery_decision,
    )

    lookup = MetadataLookup(
        ProviderQueryKind.WORK,
        (_isbn(),),
        title="Example Book",
        authors=("Ada Example",),
    )
    provider = _provider(httpx.MockTransport(lambda _request: httpx.Response(503)))

    observation = provider.observe(lookup).observation

    assert observation.status is ProviderStatus.UNAVAILABLE
    assert "adapter_fault" not in {
        value.category.value for value in observation.diagnostics
    }
    assert ("transient", None) == provider_recovery_decision(observation, now=0)


def test_an_inventaire_ebook_lane_records_every_search_it_sent() -> None:
    """#1499: an ebook WORK lane that admits nothing keeps its ladder."""
    plan = series_titled_ebook_plan()
    sent: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/search"
        sent.append(request.url.params["search"])
        return httpx.Response(200, json={"results": []})

    observation = _provider(httpx.MockTransport(respond)).observe(plan).observation

    ladder = work_query_ladder(SERIES_TITLED_EBOOK, (SERIES_TITLED_AUTHOR,))
    assert 2 == len(ladder) == len(sent)
    assert all(query.title in value for query, value in zip(ladder, sent, strict=True))
    (lane,) = (
        lane for lane in observation.lanes if lane.kind is ProviderQueryKind.WORK
    )
    assert ProviderStatus.NO_MATCH is lane.status
    assert (
        tuple(WorkDispatchLineage.from_query(query) for query in ladder)
        == lane.exhausted_dispatch
    )
    assert work_ladder_diagnostics(2, 0) == lane.diagnostics
    assert observation == reloaded(plan, observation)


def _stated_isbn_edition(*values: str) -> dict[str, Any]:
    return {
        "uri": "inv:edition-one",
        "labels": {"en": "Example Book"},
        "claims": {"wdt:P212": list(values), "wdt:P1476": ["Example Book"]},
    }


def test_an_edition_ean_13_outside_978_979_is_skipped_not_fatal() -> None:
    # A product code with a valid EAN-13 check digit is no ISBN (#2452): it
    # costs only that value, never the edition (#2429).
    candidate = inventaire_metadata._edition_candidate(
        "inventaire",
        _stated_isbn_edition("978-0-306-40615-7", "1234567890128"),
        None,
        (_isbn(),),
        {},
    )

    assert ["9780306406157"] == [
        claim.value for claim in candidate.claims if claim.kind is ClaimKind.ISBN
    ]


def test_an_edition_isbn_with_a_wrong_check_digit_is_a_malformed_claim() -> None:
    # Unlike an EAN-13, it is kept as a malformed claim and costs only itself
    # (#2734).
    candidate = inventaire_metadata._edition_candidate(
        "inventaire",
        _stated_isbn_edition("978-0-306-40615-7", "9780306406158"),
        None,
        (_isbn(),),
        {},
    )

    assert [
        ("9780306406157", FieldState.VALID),
        (None, FieldState.MALFORMED),
    ] == [
        (claim.value, claim.state)
        for claim in candidate.claims
        if claim.kind is ClaimKind.ISBN
    ]


ISBN_URI = "isbn:9780306406157"
EDITION = "inv:edition-one"


def _named(uri: str, label: str, **claims: list[str]) -> dict[str, Any]:
    """One entity with an English label; `P50` stands for the claim `wdt:P50`."""
    return {
        "uri": uri,
        "labels": {"en": label},
        "claims": {f"wdt:{key}": value for key, value in claims.items()},
    }


def _catalogue(
    *entities: dict[str, Any],
    results: object = (),
    requests: list[httpx.Request] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Answer every search with `results` and every read from `entities`."""
    held = {entity["uri"]: entity for entity in entities}

    def respond(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        if request.url.path == "/api/search":
            return httpx.Response(200, json={"results": results})
        uris = request.url.params.get_list("uris")
        redirects = {ISBN_URI: EDITION} if uris == [ISBN_URI] else {}
        return httpx.Response(
            200,
            json={
                "entities": {
                    key: held[key] for key in (redirects.get(uri, uri) for uri in uris)
                },
                "redirects": redirects,
            },
        )

    return respond


def _work_row(uri: str) -> dict[str, str]:
    return {"type": "works", "uri": uri}


def _example_lookup(
    title: str = "Example Book", authors: tuple[str, ...] = ("Ada Example",)
) -> MetadataLookup:
    return MetadataLookup(ProviderQueryKind.WORK, (), title=title, authors=authors)


def test_a_work_named_by_its_label_and_eight_authors_is_matched() -> None:
    """Eight is the most values one claim, and one labels read, may hold."""
    authors = tuple(f"Author {name}" for name in "ABCDEFGH")
    uris = [f"wd:Q{number}" for number in range(41, 49)]
    requests: list[httpx.Request] = []
    lookup = _example_lookup(authors=authors)

    observation = (
        _provider(
            httpx.MockTransport(
                _catalogue(
                    _named("wd:Q100", "Example Book", P50=uris),
                    *(_named(*pair) for pair in zip(uris, authors, strict=True)),
                    results=[_work_row("wd:Q100")],
                    requests=requests,
                )
            )
        )
        .observe(lookup)
        .observation
    )

    qualified = qualify_provider_observation(observation, lookup)
    assert qualified.status is ProviderStatus.CANDIDATES
    claims = qualified.candidates[0].claims
    assert [c.value for c in claims if c.kind is ClaimKind.TITLE] == ["Example Book"]
    assert tuple(c.value for c in claims if c.kind is ClaimKind.CREATOR) == authors
    # The search and both reads ask for the English names compared here.
    assert ["en"] * 3 == [request.url.params.get("lang") for request in requests]


@pytest.mark.parametrize(
    ("answer", "expected", "rejected"),
    (
        (
            {
                "wd:Q1860": {"labels": {"en": "English"}},
                "wd:Q200": _named("wd:Q200", "Example Press"),
            },
            {(ClaimKind.PUBLISHER, "Example Press")},
            1,
        ),
        ({"wd:Q200": _named("wd:Q1860", "Example Press")}, set(), 2),
        ([], set(), 1),
        (
            {f"wd:Q{n}": _named(f"wd:Q{n}", "Name") for n in (*range(193, 201), 1860)},
            set(),
            1,
        ),
    ),
    ids=("one_unidentified", "one_misidentified", "not_an_object", "nine_entities"),
)
def test_an_unusable_label_answer_costs_only_the_names_it_could_not_give(
    answer: object, expected: set[tuple[ClaimKind, str]], rejected: int
) -> None:
    """A label is read only from the entity that was asked for, by its own URI."""
    catalogue = _catalogue(
        _named(
            EDITION,
            "Example Book",
            P212=["9780306406157"],
            P1476=["Example Book"],
            P407=["wd:Q1860"],
            P123=["wd:Q200"],
        )
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.params.get_list("attributes") == ["labels"]:
            return httpx.Response(200, json={"entities": answer, "redirects": {}})
        return catalogue(request)

    observation = _provider(httpx.MockTransport(respond)).observe(_lookup()).observation

    assert observation.status is ProviderStatus.CANDIDATES
    claims = observation.candidates[0].claims
    assert (ClaimKind.TITLE, "Example Book") in {(c.kind, c.value) for c in claims}
    assert expected == {
        (claim.kind, claim.value)
        for claim in claims
        if claim.kind in {ClaimKind.LANGUAGE, ClaimKind.PUBLISHER}
    }
    assert [rejected] == [value.count for value in observation.diagnostics]


def test_a_failed_labels_read_does_not_stop_the_next_one() -> None:
    authors = [f"wd:Q{number}" for number in range(41, 49)]
    catalogue = _catalogue(
        _named("wd:Q100", "Example Book", P50=authors, P179=["wd:Q301"]),
        _named("wd:Q301", "Example World"),
        results=[_work_row("wd:Q100")],
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.params.get_list("uris") == authors:
            return httpx.Response(404, json={"status": 404})
        return catalogue(request)

    observation = (
        _provider(httpx.MockTransport(respond)).observe(_example_lookup()).observation
    )

    assert ["Example World"] == [
        claim.value
        for claim in observation.candidates[0].claims
        if claim.kind is ClaimKind.SERIES
    ]


_UNAVAILABLE = ProviderStatus.UNAVAILABLE
_NO_MATCH = ProviderStatus.NO_MATCH


@pytest.mark.parametrize(
    ("work", "book_authors", "status", "expected"),
    (
        ({}, ("Ada Example",), 503, _UNAVAILABLE),
        ({}, ("Ada Example",), 404, _NO_MATCH),
        # Another title is another work, whoever wrote it.
        ({"P1476": ["Other Book"]}, ("Ada Example",), 503, _NO_MATCH),
        # So is one that credits more people than the book does, or fewer.
        ({"P50": ["wd:Q42", "wd:Q43"]}, ("Ada Example",), 503, _NO_MATCH),
        ({}, ("Ada Example", "Bo Sample"), 503, _NO_MATCH),
        # Both of the book's authors, neither read.
        (
            {"P50": ["wd:Q42", "wd:Q43"]},
            ("Ada Example", "Bo Sample"),
            503,
            _UNAVAILABLE,
        ),
        # No author stated is no author unread.
        ({"P50": []}, ("Ada Example",), 503, _NO_MATCH),
    ),
    ids=(
        "unread",
        "not_held",
        "another_title",
        "one_too_many",
        "one_too_few",
        "two_unread",
        "none_stated",
    ),
)
def test_a_lookup_failed_only_where_the_unread_names_could_have_matched(
    work: dict[str, list[str]],
    book_authors: tuple[str, ...],
    status: int,
    expected: ProviderStatus,
) -> None:
    claims = {"P1476": ["Example Book"], "P50": ["wd:Q42"], "P179": ["wd:Q301"]} | work
    catalogue = _catalogue(
        _named("wd:Q100", "Example Book", **claims), results=[_work_row("wd:Q100")]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.params.get_list("attributes") == ["labels"]:
            return httpx.Response(status, json={"status": status})
        return catalogue(request)

    lookup = _example_lookup(authors=book_authors)
    observation = _provider(httpx.MockTransport(respond)).observe(lookup).observation

    assert qualify_provider_observation(observation, lookup).status is expected


def test_names_read_for_one_work_do_not_answer_for_the_unread_one() -> None:
    """Eight authors are read, the ninth fails, and only it could match (#2585)."""
    others = [f"wd:Q{number}" for number in range(41, 49)]
    catalogue = _catalogue(
        _named("wd:Q100", "Example Book", P50=others),
        _named("wd:Q200", "Example Book", P50=["wd:Q50"]),
        *(_named(uri, f"Author {uri[-2:]}") for uri in others),
        _named("wd:Q50", "Ada Example"),
        results=[_work_row("wd:Q100"), _work_row("wd:Q200")],
    )

    def status(failing: bool) -> ProviderStatus:
        def respond(request: httpx.Request) -> httpx.Response:
            if failing and request.url.params.get_list("uris") == ["wd:Q50"]:
                return httpx.Response(503, json={"status": 503})
            return catalogue(request)

        provider = _provider(httpx.MockTransport(respond))
        lookup = _example_lookup()
        return qualify_provider_observation(
            provider.observe(lookup).observation, lookup
        ).status

    assert status(True) is _UNAVAILABLE
    assert status(False) is ProviderStatus.CANDIDATES


@pytest.mark.parametrize("read", ("Stanisław Lem", "Stanislaw Lem"))
def test_an_unread_co_author_fails_the_lookup_however_the_other_is_spelled(
    read: str,
) -> None:
    """The name that was read matches without its accents (#2585)."""
    others = [f"wd:Q{number}" for number in range(50, 57)]
    catalogue = _catalogue(
        _named("wd:Q200", "Other Book", P50=[*others, "wd:Q42"]),
        _named("wd:Q100", "Example Book", P50=["wd:Q42", "wd:Q43"]),
        *(_named(uri, f"Author {uri[-2:]}") for uri in others),
        _named("wd:Q42", read),
        _named("wd:Q43", "Bo Sample"),
        results=[_work_row("wd:Q200"), _work_row("wd:Q100")],
    )

    def status(failing: bool) -> ProviderStatus:
        def respond(request: httpx.Request) -> httpx.Response:
            if failing and request.url.params.get_list("uris") == ["wd:Q43"]:
                return httpx.Response(503, json={"status": 503})
            return catalogue(request)

        lookup = _example_lookup(authors=("Stanislaw Lem", "Bo Sample"))
        observation = _provider(httpx.MockTransport(respond)).observe(lookup)
        return qualify_provider_observation(observation.observation, lookup).status

    assert status(True) is _UNAVAILABLE
    assert status(False) is ProviderStatus.CANDIDATES


def test_an_anthology_with_unread_names_is_not_tried_in_every_way() -> None:
    """Twenty authors for eight credits would be 125,970 comparisons (#2585)."""
    unread = [f"wd:Q{number}" for number in range(41, 49)]
    catalogue = _catalogue(
        _named("wd:Q100", "Example Book", P50=unread), results=[_work_row("wd:Q100")]
    )

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.params.get_list("attributes") == ["labels"]:
            return httpx.Response(503, json={"status": 503})
        return catalogue(request)

    lookup = _example_lookup(authors=tuple(f"Author {n}" for n in range(20)))
    with mock.patch.object(
        inventaire_metadata,
        "qualify_provider_observation",
        wraps=qualify_provider_observation,
    ) as qualified:
        observation = _provider(httpx.MockTransport(respond)).observe(lookup)

    assert qualify_provider_observation(observation.observation, lookup).status is (
        _NO_MATCH
    )
    assert qualified.call_count < 10


@pytest.mark.parametrize("recovers", (True, False))
def test_too_many_works_are_narrowed_before_unread_names_fail_the_lookup(
    recovers: bool,
) -> None:
    """The narrower search reads the names again, so it decides (#2585)."""
    works = ("wd:Q100", "wd:Q200", "wd:Q300")
    catalogue = _catalogue(
        *(
            _named(uri, "Example Book", P50=[f"wd:Q4{number}"])
            for number, uri in enumerate(works, 2)
        ),
        _named("wd:Q42", "Ada Example"),
        _named("wd:Q43", "Zed Other"),
        _named("wd:Q44", "Yan Other"),
        results=[_work_row(uri) for uri in works],
    )
    searches = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal searches
        searches += "search" in request.url.params
        names = request.url.params.get_list("attributes") == ["labels"]
        if names and (searches == 1 or not recovers):
            return httpx.Response(503, json={"status": 503})
        return catalogue(request)

    lookup = _example_lookup()
    observation = _provider(httpx.MockTransport(respond)).observe(lookup).observation

    assert searches == 2
    assert qualify_provider_observation(observation, lookup).status is (
        ProviderStatus.CANDIDATES if recovers else _UNAVAILABLE
    )


@pytest.mark.parametrize(
    "row",
    ({"type": "editions", "uri": "wd:Q1"}, {"type": "works", "uri": "Q1"}),
    ids=("another_type", "no_entity_uri"),
)
def test_a_search_row_that_names_no_work_is_counted_once_and_passed_over(
    row: dict[str, str],
) -> None:
    observation = (
        _provider(
            httpx.MockTransport(
                _catalogue(
                    _named("wd:Q100", "Example Book", P50=["wd:Q42"]),
                    _named("wd:Q42", "Ada Example"),
                    results=[row, _work_row("wd:Q100")],
                )
            )
        )
        .observe(_example_lookup())
        .observation
    )

    assert [value.identity for value in observation.candidates] == [
        "inventaire-work-wd-Q100"
    ]
    assert [1] == [value.count for value in observation.diagnostics]


@pytest.mark.parametrize(
    "results",
    ({}, [_work_row(f"wd:Q{number}") for number in range(1, 5)]),
    ids=("not_a_list", "more_rows_than_asked"),
)
def test_an_unreadable_search_answer_is_malformed_never_no_match(
    results: object,
) -> None:
    observation = (
        _provider(httpx.MockTransport(_catalogue(results=results)))
        .observe(_example_lookup())
        .observation
    )

    assert observation.status is ProviderStatus.MALFORMED


@pytest.mark.parametrize(
    "failure",
    (
        httpx.Response(500),
        httpx.Response(502),
        httpx.Response(504),
        httpx.Response(429, headers={"retry-after": "60"}),
    ),
    ids=("500", "502", "504", "429_within_a_minute"),
)
def test_a_server_error_or_a_short_wait_is_asked_again(failure: httpx.Response) -> None:
    answers = [
        failure,
        httpx.Response(
            200, json={"entities": {}, "redirects": {}, "notFound": [ISBN_URI]}
        ),
    ]

    result = _provider(httpx.MockTransport(lambda _: answers.pop(0))).observe(_lookup())

    assert result.observation.status is ProviderStatus.NO_MATCH
    assert result.evidence.attempt_records is not None
    assert [
        (f"http_{failure.status_code}", "retry"),
        ("none", "response_received"),
    ] == [
        (record.category, record.outcome) for record in result.evidence.attempt_records
    ]


@pytest.mark.parametrize(
    "url",
    ("https://attacker.invalid/cover.jpg", "@attacker.invalid/cover.jpg", None),
    ids=("another_origin", "credentials_form", "null"),
)
def test_an_edition_cover_outside_the_image_path_refuses_the_answer(
    url: str | None,
) -> None:
    edition = _named(
        EDITION, "Example Book", P212=["9780306406157"], P629=["wd:Q100"]
    ) | {"image": {"url": url}}

    result = _provider(
        httpx.MockTransport(_catalogue(edition, _named("wd:Q100", "Example Book")))
    ).observe(_lookup())

    assert result.observation.status is ProviderStatus.MALFORMED
    assert result.cover_descriptors == ()
    # The refused answer still names the ISBN claim it was asked with.
    assert result.observation.input_references == (_isbn().reference,)


@pytest.mark.parametrize("stated", ("0-8044-2957-X", "080442957x"))
def test_an_isbn_10_ending_in_x_is_kept(stated: str) -> None:
    claim = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780804429573",
        canonical="9780804429573",
        excerpt="ISBN 9780804429573",
        applicability="ebook",
        basis="opening_matter",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
        scope=ClaimScope.EDITION,
    )
    edition = _named(EDITION, "Example Book", P957=[stated])

    observation = (
        _provider(
            httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    json={
                        "entities": {EDITION: edition},
                        "redirects": {"isbn:9780804429573": EDITION},
                    },
                )
            )
        )
        .observe(
            MetadataLookup(
                ProviderQueryKind.ISBN, (claim,), matched_family="9780804429573"
            )
        )
        .observation
    )

    assert observation.status is ProviderStatus.CANDIDATES
    assert ["080442957X"] == [
        value.value
        for value in observation.candidates[0].claims
        if value.kind is ClaimKind.ISBN
    ]


def test_an_isbn_answer_names_only_the_claims_it_was_asked_with() -> None:
    other = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780141439518",
        canonical="9780141439518",
        excerpt="ISBN 9780141439518",
        applicability="ebook",
        basis="opening_matter",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
        scope=ClaimScope.EDITION,
    )
    lookup = MetadataLookup(
        ProviderQueryKind.ISBN, (_isbn(), other), matched_family="9780306406157"
    )
    edition = _named(EDITION, "Example Book", P212=["9780306406157"])

    observation = (
        _provider(httpx.MockTransport(_catalogue(edition))).observe(lookup).observation
    )

    assert observation.status is ProviderStatus.CANDIDATES
    assert observation.input_references == (_isbn().reference,)


def test_a_title_of_decoration_alone_is_never_searched() -> None:
    requests: list[httpx.Request] = []

    observation = (
        _provider(httpx.MockTransport(_catalogue(requests=requests)))
        .observe(_example_lookup("[retail]"))
        .observation
    )

    assert observation.status is ProviderStatus.INSUFFICIENT_INPUT
    assert requests == []


def _three_example_works() -> tuple[dict[str, Any], ...]:
    return (
        *(_named(f"wd:Q{n}", "Example Book", P50=["wd:Q42"]) for n in (1, 2, 3)),
        _named("wd:Q42", SERIES_TITLED_AUTHOR),
    )


@pytest.mark.parametrize("sent", (0, 1, 2, 3))
def test_no_request_starts_once_the_deadline_has_passed(sent: int) -> None:
    """Undisturbed, this plan sends a search, a works read, a labels read and,
    with three works answering, one narrowed search, a second apart."""
    now = [10.0]
    requests: list[httpx.Request] = []

    def sleep(seconds: float) -> None:
        now[0] += seconds

    _provider(
        httpx.MockTransport(
            _catalogue(
                *_three_example_works(),
                results=[_work_row(f"wd:Q{number}") for number in (1, 2, 3)],
                requests=requests,
            )
        ),
        clock=lambda: now[0],
        pacer=InventairePacer(1.0, clock=lambda: now[0], sleep=sleep),
    ).observe(series_titled_ebook_plan("Example Book"), deadline=10.0 + sent)

    assert len(requests) == sent


def test_a_narrowed_search_records_the_query_that_found_the_work() -> None:
    searches: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search":
            searches.append(request)
        rows = (1, 2, 3) if len(searches) == 1 else (2,)
        return _catalogue(
            *_three_example_works(),
            results=[_work_row(f"wd:Q{number}") for number in rows],
        )(request)

    observation = (
        _provider(httpx.MockTransport(respond))
        .observe(series_titled_ebook_plan("Example Book"))
        .observation
    )

    (lane,) = observation.lanes
    assert lane.status is ProviderStatus.CANDIDATES
    first, *_ = work_query_ladder("Example Book", (SERIES_TITLED_AUTHOR,))
    assert lane.dispatch_lineage == WorkDispatchLineage.from_query(
        narrowing_work_query(first)
    )


def test_a_work_that_states_no_author_holds_an_absent_author() -> None:
    candidate = _work_candidate("inventaire", _named("wd:Q100", "Example Book"), (), {})

    (author,) = (c for c in candidate.claims if c.kind is ClaimKind.CREATOR)
    assert (author.role, author.state) == ("author", FieldState.ABSENT)
