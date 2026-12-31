"""An audiobook whose title and series only the widest Book matching offers.

The held recording is "The Vanishing Kite (Version 2)" by Jana Piper, in
"Three Islands (Audio)" number 2. Audible matches it with the same title and
names "Three Islands" number 1. Hardcover's work is "The Vanishing Kite" in
"Three Islands" number 1: only "Same title and any author" admits it, so at
that level the case's level offer substitutes the title, subtitle and series
and the book's page asks about the title and series. The data is made up and
nothing here reaches a network.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Literal

import httpx

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.application.metadata_report import (
    MetadataDiscoveryPlan,
    observe_provider,
    provider_observation,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    FileFacts,
    MetadataReport,
    ProviderObservation,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.audiobook_providers import (
    audio_claim,
    audio_target,
    local_runtime_claim,
    work_plan,
)
from tests.support.audiobook_reports import (
    recorded_dispatch,
    synthetic_audiobook_bibliographic_report,
)
from tests.support.carried_recordings import _candidate, _lane_result
from tests.support.hardcover_evidence import hardcover_answer
from tests.support.level_answers import _claim
from tests.support.metadata_report_doubles import single_track_audio_facts
from tests.support.prepared_library import current_proposal
from tests.support.work_route_reports import _with_claims

TITLE = "The Vanishing Kite (Version 2)"
AUTHOR = "Jana Piper"
NARRATOR = "Robin Keel"
WIDEST = WorkIdentityLevel.TITLE_AND_CREATOR.value


def match_at(repository: SQLiteMetadataReportRepository, level: str = WIDEST) -> None:
    """Bind this connection's Book matching level, as startup does."""
    repository.bind_current_cover_authority(
        "cover_policy_" + "1" * 64, "cover_replay_" + "2" * 64, level
    )
    repository.align_book_matching(level, 0)


def activate_policy(
    repository: SQLiteMetadataReportRepository,
    mode: Literal["preview", "automatic"] = "preview",
    *,
    ask_series: bool = False,
) -> None:
    """Enter Preview under the built-in policy, with Series on Ask me when
    `ask_series`, and confirm Automatic when `mode` is "automatic"."""
    builtin = MetadataPolicyProfile.builtin()
    destinations = dict(builtin.destinations)
    if ask_series:
        destinations["series"] = "ask"
    profile = MetadataPolicyProfile.create(
        "Series decisions", dict(builtin.options), destinations
    )
    resolved = resolve_policy(profile, "audio")
    repository.enter_shadow_preview(1, ())
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        builtin.policy_id,
        (("audio", resolved.resolved_id, resolved.canonical_json),),
        2,
        expected_active_generation=1,
    )
    if mode == "automatic":
        repository.activate_qualified_automatic(3)


def admit(repository: SQLiteMetadataReportRepository, report: MetadataReport) -> str:
    """Publish `report`, admit its case and record Automatic's outcome, as
    preparation does, over the item's current report if it has one. Returns
    the case's id."""
    current = repository._connection.execute(
        "SELECT report_id FROM current_metadata_reports WHERE connection_name=? "
        "AND library_name=? AND item_id=? AND file_identity=?",
        (
            report.target.connection,
            report.target.library,
            report.target.item,
            report.file.identity,
        ),
    ).fetchone()
    repository.publish(report, lambda: True, None if current is None else current[0])
    proposal = current_proposal(repository, report)
    repository.publish_proposal(proposal)
    case_id = str(json.loads(repository.admit_review_case(proposal))["review_case_id"])
    repository.persist_shadow_outcome(case_id, 1_000)
    return case_id


def _hardcover_work(plan: MetadataDiscoveryPlan) -> ProviderObservation:
    """Hardcover's "The Vanishing Kite", through the real adapter."""

    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["operationName"] == "AudioEditions":
            return httpx.Response(200, json={"data": {"editions": []}})
        book: dict[str, object] = {
            "id": 10,
            "title": "The Vanishing Kite",
            "description": None,
            "release_date": None,
            "image": None,
            "contributions": [
                {"id": 100, "contribution": None, "author": {"id": 7, "name": AUTHOR}}
            ],
            "book_series": [
                {"id": 1, "position": 1, "series": {"id": 3, "name": "Three Islands"}}
            ],
            "taggings": [],
        }
        return httpx.Response(200, json=hardcover_answer(request, [], [book]))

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
            observe_provider("hardcover", "hardcover", provider, plan).observation
        )


def kite_recording(
    item: str = "kite", *, hardcover: bool = True, publisher: str | None = None
) -> MetadataReport:
    """The held recording `item`. Without `hardcover` only Audible answers,
    so no level offers anything wider; with `publisher` the same book is
    read again after an edit elsewhere in its record."""
    plan = replace(
        work_plan(
            local_runtime_claim(),
            audio_claim(ClaimKind.CONTRIBUTOR, NARRATOR, 3, role="narrator"),
            audio_claim(ClaimKind.LANGUAGE, "en", 4),
            title=TITLE,
            authors=(AUTHOR,),
        ),
        audio=single_track_audio_facts(),
    )
    product = _candidate(
        "audible", ("B0RECORDED",), title=TITLE, narrator=NARRATOR, duration=None
    )
    product = replace(
        product,
        claims=tuple(
            _claim(
                product.identity,
                ClaimKind.CREATOR,
                AUTHOR,
                provider="audible",
                role="author",
                raw_order=claim.raw_order,
            )
            if claim.kind is ClaimKind.CREATOR
            else claim
            for claim in product.claims
        ),
    )
    product = _with_claims(
        product,
        (ClaimKind.SERIES, "Three Islands", None),
        (ClaimKind.SERIES_SEQUENCE, "1", None),
        (ClaimKind.LANGUAGE, "English", None),
    )
    audible = recorded_dispatch(
        provider_observation(
            "audible",
            (
                _lane_result(
                    plan, plan.lanes[0], "audible", "audible_catalog", (product,)
                ),
            ),
            authority="audible_catalog",
        )
    )
    held: dict[TargetDestination, str | tuple[str, ...] | tuple[TargetSeries, ...]] = {
        TargetDestination.SERIES: (TargetSeries("Three Islands (Audio)", "2"),),
        TargetDestination.NARRATORS: (NARRATOR,),
        TargetDestination.LANGUAGE: "English",
    }
    if publisher is not None:
        held[TargetDestination.PUBLISHER] = publisher
    target = audio_target(TITLE, (AUTHOR,))
    report = MetadataReport.create(
        target=TargetFacts(
            "primary",
            "audio",
            item,
            tuple(
                TargetField(
                    field.destination, TargetFieldState.VALUE, held[field.destination]
                )
                if field.destination in held
                else field
                for field in target.fields
            ),
        ),
        file=FileFacts(0, hashlib.sha256(item.encode()).hexdigest(), "b" * 64, "m4b"),
        audio=plan.audio,
        local_claims=plan.local_claims,
        local_reasons=("target_metadata_title",),
        providers=(audible, _hardcover_work(plan)) if hardcover else (audible,),
    )
    return MetadataReport.from_json(report.to_json())


def settled_recording(item: str, title: str) -> MetadataReport:
    """Another recording, `item`, whose one source agrees with it."""
    source = synthetic_audiobook_bibliographic_report(
        title=title, source_title=title, source_subtitle=None
    )
    return MetadataReport.create(
        target=replace(source.target, item=item),
        file=replace(source.file, identity=hashlib.sha256(item.encode()).hexdigest()),
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        audio=source.audio,
    )
