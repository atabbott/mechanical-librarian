"""Product-built stores for the library-correctness sheet and score (#2778).

Each report is published, evaluated and admitted through the repository,
automatic decisions are made by a real policy and the owner's answers are
recorded through the repository, as the review pipeline does. Synthetic
values only.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.providers.audnexus_metadata import (
    AudnexusMetadataProvider,
)
from mechanical_librarian.application.metadata_report import (
    audiobook_discovery_plan,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
    ProviderCandidate,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.audiobook_providers import (
    audio_claim,
    audio_target,
    local_runtime_claim,
    target_title_claim,
)
from tests.support.audiobook_reports import asserted_asin_report, recorded_dispatch
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.cold_start_stores import admit_report
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.proposal_evidence import (
    _claim,
    _target_work_candidate,
    _target_work_report,
)

CURRENT_TITLE = "Example Series 03 - Example Title"
SOURCE_TITLE = "Example Title"
NUMBERED_TITLE = "Example Title: Book 2"
HOSTILE = "<img src=x onerror=alert(1)>"


def title_report(
    item: str, **fields: tuple[TargetFieldState, object]
) -> MetadataReport:
    """The evidence-led title report for `item`, with these target fields."""
    source = isbn_title_report(
        titles=(SOURCE_TITLE, SOURCE_TITLE),
        provider_languages=("English", "en"),
        local_language="UND",
    )
    return MetadataReport.create(
        target=TargetFacts(
            source.target.connection,
            source.target.library,
            item,
            tuple(
                TargetField(value.destination, *fields[value.destination.value])  # type: ignore[arg-type]  # reason: each test passes a state and value the field accepts
                if value.destination.value in fields
                else value
                for value in source.target.fields
            ),
        ),
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
    )


def _title_policy(
    repository: SQLiteMetadataReportRepository, library: str
) -> ResolvedMetadataPolicy:
    """A qualified policy whose title layout is Automatic, the rest asked."""
    base = MetadataPolicyProfile.builtin()
    destinations = {
        key: "unsupported" if key == "explicit" else "ask"
        for key, _ in base.destinations
    }
    destinations["title_layout"] = "automatic"
    profile = MetadataPolicyProfile.create(
        "Correctness", dict(base.options), destinations
    )
    policy = resolve_policy(profile, library)
    repository.enter_shadow_preview(1, ())
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        base.policy_id,
        ((library, policy.resolved_id, policy.canonical_json),),
        2,
        expected_active_generation=1,
    )
    repository.activate_qualified_automatic(3)
    return policy


def _admit(
    repository: SQLiteMetadataReportRepository,
    report: MetadataReport,
    policy: ResolvedMetadataPolicy,
    *,
    admit: bool = True,
) -> str | None:
    proposal = evaluate_report(report, policy.resolved_id, dict(policy.destinations))
    repository.publish(report, lambda: True)
    repository.publish_proposal(proposal)
    if not admit:
        return None
    case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
    repository.persist_shadow_outcome(case_id, 4)
    return cast("str", case_id)


def _decide(
    repository: SQLiteMetadataReportRepository,
    case_id: str,
    destination: str,
    outcome: str,
    key: str,
) -> None:
    """Record the owner's answer on the case's field through the repository."""
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == destination
    )
    result = cast("dict[str, Any]", proposal["result"])
    repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination=destination,
            actor="owner",
            outcome=outcome,
            selected_value=result["alternatives"][0]["value"]
            if outcome == "accept"
            else None,
            idempotency_key=f"synthetic-correctness-{key}",
            occurred_at=10,
        )
    )


def decision_store(database: Path) -> None:
    """Four works under a title policy Automatic decides.

    `a`: Automatic replaces the title, and the owner accepted the language.
    `b`: the title states a volume number the sources leave out, so it asks.
    `c`: an unreadable subtitle, a marked-up description, and a pin that keeps
    Automatic off the replaced title. `d`: a report only, not a work.
    """
    repository = open_repository(database)
    try:
        policy = _title_policy(repository, title_report("a").target.library)
        first = cast("str", _admit(repository, title_report("a"), policy))
        _admit(
            repository,
            title_report("b", title=(TargetFieldState.VALUE, NUMBERED_TITLE)),
            policy,
        )
        pinned = cast(
            "str",
            _admit(
                repository,
                title_report(
                    "c",
                    subtitle=(TargetFieldState.MALFORMED, None),
                    description=(
                        TargetFieldState.VALUE,
                        "<p>One &amp; two</p><p>Three <img src=x onerror=alert(1)></p>",
                    ),
                ),
                policy,
            ),
        )
        _admit(repository, title_report("d"), policy, admit=False)
        _decide(repository, first, "language", "accept", "language-0001")
        _decide(repository, pinned, "title", "pin", "title-pin-0001")
    finally:
        repository.close()


def plain_store(database: Path, reports: list[MetadataReport]) -> None:
    repository = open_repository(database)
    try:
        for report in reports:
            admit_report(repository, report)
    finally:
        repository.close()


def _automatic_store(
    database: Path, report: MetadataReport, category: str, option: str
) -> None:
    """One work whose `category` Automatic decides with `option`."""
    repository = open_repository(database)
    try:
        _automatic_decisions(
            SimpleNamespace(repository=repository),
            report,
            category,
            option,
            qualified=True,
        )
    finally:
        repository.close()


def one_series_store(database: Path) -> None:
    """An ebook with no series whose source names one: Automatic writes it."""
    source = _target_work_candidate("catalogue", "edition-1", "work-1")
    _automatic_store(
        database,
        _target_work_report((("catalogue", "hardcover", (source,), True),)),
        "series",
        "primary_narrative",
    )


def two_series_store(database: Path) -> None:
    """An ebook with no series whose source names two: Automatic writes
    both (#3074)."""
    source = _target_work_candidate("catalogue", "edition-1", "work-1")
    candidate = ProviderCandidate(
        source.identity,
        source.work_identity,
        (
            *source.claims,
            _claim(
                "catalogue",
                "edition-1",
                ClaimKind.SERIES,
                "Second Cycle",
                scope=ClaimScope.WORK,
                order=6,
            ),
            _claim(
                "catalogue",
                "edition-1",
                ClaimKind.SERIES_SEQUENCE,
                "7",
                scope=ClaimScope.WORK,
                order=7,
            ),
        ),
    )
    _automatic_store(
        database,
        _target_work_report((("catalogue", "hardcover", (candidate,), True),)),
        "series",
        "primary_narrative",
    )


def tags_add_store(database: Path) -> None:
    """An ebook tagged "Existing" whose source adds "Espionage"."""
    _automatic_store(
        database,
        _target_work_report(
            (
                (
                    "catalogue",
                    "hardcover",
                    (_target_work_candidate("catalogue", "edition-1", "work-1"),),
                    True,
                ),
            ),
            target_tags=("Existing",),
        ),
        "tags",
        "add",
    )


def audiobook_tags_report(current: tuple[str, ...] | None = None) -> MetadataReport:
    """An audiobook two products of one recording tag "First, Shared" and
    "Shared, Second", which Automatic writes as one union."""
    base = asserted_asin_report(provider_duration="58200.000")
    target = audio_target("Synthetic Journey", ("Example Author",))
    claims = (
        target_title_claim("Synthetic Journey"),
        local_runtime_claim("58200.000"),
        audio_claim(ClaimKind.ASIN, "B000000001", 1),
        audio_claim(ClaimKind.ASIN, "B000000002", 2),
    )
    products = {
        asin: {
            "asin": asin,
            "runtimeLengthMin": 970,
            "title": "Synthetic Journey",
            "authors": [{"name": "Example Author"}],
            "genres": [{"type": "tag", "name": tag} for tag in tags],
        }
        for asin, tags in (
            ("B000000001", ("First", "Shared")),
            ("B000000002", ("Shared", "Second")),
        )
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chapters"):
            return httpx.Response(404, json={})
        return httpx.Response(200, json=products[request.url.path.split("/")[2]])

    provider = AudnexusMetadataProvider(
        "audnexus",
        httpx.Client(transport=httpx.MockTransport(handle)),
        262_144,
        5.0,
        marketplaces=("us",),
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda value: None,
        jitter=lambda: 0.0,
    )
    try:
        observation = provider.observe(
            audiobook_discovery_plan(target, claims, audio=base.audio)
        ).observation
    finally:
        provider._client.close()
    fields = tuple(
        TargetField(value.destination, TargetFieldState.VALUE, current)
        if current is not None and value.destination is TargetDestination.TAGS
        else value
        for value in target.fields
    )
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", "tags", fields),
        file=base.file,
        local_claims=claims,
        local_reasons=("target_metadata_title",),
        providers=(recorded_dispatch(observation),),
        audio=base.audio,
    )


def audiobook_tags_store(database: Path, option: str = "fill_empty") -> None:
    """The audiobook above under tags `option` Automatic; `add` keeps its
    current tag "Old" too."""
    _automatic_store(
        database,
        audiobook_tags_report(("Old",) if option == "add" else None),
        "tags",
        option,
    )
