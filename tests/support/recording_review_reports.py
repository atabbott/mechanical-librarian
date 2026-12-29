"""Audiobook reports that reach review, and how a policy routes them."""

from __future__ import annotations

from dataclasses import replace

from mechanical_librarian.application.metadata_report import (
    MetadataLookup,
    qualify_provider_observation,
)
from mechanical_librarian.domain.epub_inspection import DateEvent
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    MetadataReport,
    ProviderClaim,
    ProviderQueryKind,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import (
    ShadowFieldOutcome,
    ShadowOutcomeSet,
)
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from tests.support.audiobook_reports import (
    asin_lane_observation,
    asserted_asin_report,
    recorded_dispatch,
)


def _recording_date_report(
    current: str | None, source: str = "2025-02-03"
) -> MetadataReport:
    base = asserted_asin_report(provider_duration="58200.000")
    observation = asin_lane_observation(base.local_claims)
    candidate = observation.candidates[0]
    date = ProviderClaim.create(
        provider=observation.provider,
        candidate=candidate.identity,
        kind=ClaimKind.PUBLICATION_DATE,
        value=source,
        state=FieldState.VALID,
        scope=ClaimScope.EDITION,
        applicability="not_applicable",
        date_event=DateEvent.MANIFESTATION_PUBLICATION,
        raw_order=9,
    )
    observation = replace(
        observation, candidates=(replace(candidate, claims=(*candidate.claims, date)),)
    )
    observation = qualify_provider_observation(
        observation,
        MetadataLookup(
            ProviderQueryKind.ASIN,
            base.local_claims,
            work_title=base.target.current_title,
            work_authors=("Corin Halloway",),
            audio=base.audio,
        ),
    )
    date_target = (
        TargetField(TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING)
        if current is None
        else TargetField(
            TargetDestination.PUBLISHED_DATE, TargetFieldState.VALUE, current
        )
    )
    fields = tuple(
        date_target if field.destination is TargetDestination.PUBLISHED_DATE else field
        for field in base.target.fields
    )
    return MetadataReport.create(
        target=replace(base.target, fields=fields),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=(observation,),
        audio=base.audio,
    )


def _audiosilo_consumer_report(
    *,
    malformed=None,
    runtime=970,
    populated=True,
    multiple_series=True,
    independent_asin=True,
):
    """A synthetic embedded-ASIN positive keeps complete-set effect proof independent of runtime alone."""
    from mechanical_librarian.application.metadata_report import (
        audiobook_asin_feed_plan,
        audiobook_discovery_plan,
    )
    from mechanical_librarian.domain.metadata_report import TargetFacts, TargetSeries
    from tests.support.audiobook_providers import (
        audio_claim,
        audio_target,
        target_asin_claim,
    )
    from tests.support.audiosilo_answers import _json, _provider

    base = asserted_asin_report(provider_duration="58200.000")
    target = audio_target("Synthetic Expedition", ("Synthetic Author",))
    target = replace(
        target,
        fields=tuple(
            TargetField(TargetDestination.ASIN, TargetFieldState.VALUE, "B000000001")
            if field.destination is TargetDestination.ASIN
            else field
            for field in target.fields
        ),
    )
    local = (
        audio_claim(ClaimKind.TITLE, "Synthetic Expedition"),
        audio_claim(ClaimKind.CREATOR, "Synthetic Author", 2, role="author"),
        audio_claim(ClaimKind.ASIN, "B000000001", 3)
        if independent_asin
        else target_asin_claim("B000000001"),
        audio_claim(ClaimKind.DURATION, "58200.000", 4),
    )
    initial_plan = audiobook_discovery_plan(target, local)
    plan = (
        initial_plan
        if independent_asin
        else audiobook_asin_feed_plan(target, initial_plan, ())
    )
    assert plan is not None
    assert any(lane.kind is ProviderQueryKind.ASIN for lane in plan.lanes)
    assert any(local[2].reference in lane.input_references for lane in plan.lanes)
    assert local[2].basis == ("embedded_tag" if independent_asin else "target_metadata")
    work = {
        "id": "synthetic-work",
        "title": "Synthetic Expedition",
        "authors": [{"name": "Synthetic Author"}, {"name": "Second Author"}],
        "language": "en",
        "series": [
            {"name": "First Cycle", "sequence": 2},
            {"name": "Shared Universe", "sequence": 7},
        ],
        "recordings": [
            {
                "id": "synthetic-recording",
                "narrators": [{"name": "First Narrator"}, {"name": "Second Narrator"}],
                "runtime_min": runtime,
                "asin": [{"region": "us", "asin": "B000000001"}],
                "chapter_count": 0,
            }
        ],
    }
    if not multiple_series:
        work["series"] = work["series"][:1]
    if malformed == "authors":
        work["authors"][1] = {}
    elif malformed == "narrators":
        work["recordings"][0]["narrators"][1] = {}
    elif malformed == "series":
        work["series"][1] = {"name": "Shared Universe", "sequence": []}
    observation = (
        _provider(
            lambda request: _json(
                {
                    "work": {"id": "synthetic-work"},
                    "recording_id": "synthetic-recording",
                }
                if request.url.path.endswith("/lookup")
                else work
            )
        )
        .observe(plan)
        .observation
    )
    fields = tuple(
        TargetField(
            field.destination,
            TargetFieldState.VALUE,
            (TargetSeries("Old Cycle", "1"),)
            if field.destination is TargetDestination.SERIES
            else ("Old Narrator",)
            if field.destination is TargetDestination.NARRATORS
            else ("Old Author",),
        )
        if populated
        and field.destination
        in {
            TargetDestination.AUTHORS,
            TargetDestination.NARRATORS,
            TargetDestination.SERIES,
        }
        else TargetField(field.destination, TargetFieldState.MISSING)
        if field.destination
        in {
            TargetDestination.AUTHORS,
            TargetDestination.NARRATORS,
            TargetDestination.SERIES,
        }
        else field
        for field in target.fields
    )
    report = MetadataReport.create(
        target=TargetFacts("primary", "audio", "synthetic-work", fields),
        file=base.file,
        local_claims=local,
        local_reasons=base.local_reasons,
        providers=(recorded_dispatch(observation),),
        audio=base.audio,
    )
    return MetadataReport.from_json(report.to_json())


def _recording_outcomes(
    report: MetadataReport,
    automatic: tuple[str, ...],
    options: dict[str, str] | None = None,
    *,
    ignored: tuple[str, ...] = (),
) -> dict[str, ShadowFieldOutcome]:
    """Project one recording's case under a policy routing `automatic` to Automatic."""
    from mechanical_librarian.domain.metadata_policy import (
        DEFAULT_OPTIONS,
        OPTION_CATALOGUE,
        MetadataPolicyProfile,
        human_review_destinations,
        resolve_policy,
    )

    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    destinations.update(dict.fromkeys(automatic, "automatic"))
    destinations.update(dict.fromkeys(ignored, "ignore"))
    policy = resolve_policy(
        MetadataPolicyProfile.create(
            "F46 tranche", {**DEFAULT_OPTIONS, **(options or {})}, destinations
        ),
        report.target.library,
    )
    proposal = evaluate_report(
        report, policy.resolved_id, human_review_destinations(policy)
    )
    case = ReviewCase.create(proposal, report)
    outcome = ShadowOutcomeSet.create(
        case,
        decide_shadow_packet(ShadowReviewPacket.create(case, proposal, report)),
        policy,
        2,
        report,
        proposal,
        media_kind="audiobook",
        genre_list=starter_genre_list(),
    )
    return {value.destination: value for value in outcome.outcomes}


def _routing(outcome: ShadowFieldOutcome) -> tuple[str, str, str | None]:
    return outcome.policy_destination, outcome.disposition, outcome.policy_option
