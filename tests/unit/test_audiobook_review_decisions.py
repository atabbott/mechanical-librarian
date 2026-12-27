"""What an owner may decide about a recording, and what may act on it.

F45 forms audiobook proposals and records the owner's decisions; F47 applies
them through the same guarded path an ebook takes. Qualified audiobook metadata uses the same explicit guarded application boundary.
A decision retained from before audiobook writes existed stays readable history
the planner refuses by name (ADR-0071, #968).
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, cast

import pytest

from mechanical_librarian.application.field_effects import (
    GuardedApplicationError,
    authority_from_decision,
)
from mechanical_librarian.application.metadata_report import (
    MetadataLookup,
    admitted_audiobook_identity,
    qualify_provider_observation,
    recording_identity_basis,
)
from mechanical_librarian.application.review_web import (
    _attention_item,
    _case_and_report,
    _decision_projection,
)
from mechanical_librarian.domain import (
    audiobook_decision_qualification,
    proposal_set,
    shadow_outcome,
)
from mechanical_librarian.domain.audiobook_decision_qualification import (
    F46_AUDIOBOOK_IDENTITIES,
    F46_PASSING_AUTOMATIC_OPTIONS,
    identity_for_effect,
    narrator_cast_disjoint,
)
from mechanical_librarian.domain.automatic_decision import (
    audiobook_title_subtitle_bundle,
)
from mechanical_librarian.domain.epub_inspection import DateEvent
from mechanical_librarian.domain.field_effect import (
    SUPPORTED_DESTINATIONS,
    project_decision_value,
)
from mechanical_librarian.domain.human_decision import (
    RECORDED_ONLY_REASON,
    DecisionScope,
    HumanDecision,
    HumanDecisionError,
)
from mechanical_librarian.domain.metadata_report import (
    AudioFacts,
    ClaimKind,
    ClaimScope,
    FieldState,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderObservation,
    ProviderQueryKind,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalSet,
    evaluate_report,
    title_strip_series_label,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.rich_metadata_preview import (
    RichMetadataPreviewError,
    project_audiobook_automatic_decision_value,
)
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import (
    ShadowFieldOutcome,
    ShadowOutcomeSet,
)
from mechanical_librarian.domain.shadow_review import (
    ShadowReviewPacket,
    ShadowReviewValueError,
)
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    asin_lane_observation,
    asserted_asin_report,
    audiobook_candidate,
    chapter_runtime_report,
    corroborated_audiobook_report,
    recorded_dispatch,
    retained_recorded_only_decision,
    synthetic_audiobook_bibliographic_report,
)
from tests.support.proposal_evidence import _fields as _proposal_fields
from tests.support.proposal_evidence import _provider as _proposal_provider
from tests.support.proposal_evidence import _report as _proposal_report
from tests.support.review_cases import _report as ebook_report
from tests.unit.test_proposal_authors import _narrator as _epub_narrator


def _case(report: MetadataReport) -> ReviewCase:
    return ReviewCase.create(evaluate_report(report), report)


@pytest.mark.parametrize(
    "variant",
    ("single", "aliases", "date_conflict", "recording_mismatch", "wrong_event"),
)
def test_recording_publication_stays_context_while_publisher_keeps_earned_authority(
    variant,
):
    base = asserted_asin_report(provider_duration="58200.000")
    providers = []
    for ordinal in range(
        2 if variant in {"aliases", "date_conflict", "wrong_event"} else 1
    ):
        name = "catalogue" if ordinal == 0 else "mirror"
        candidate = audiobook_candidate(
            base.local_claims,
            provider=name,
            duration="12000.000" if variant == "recording_mismatch" else "58200.000",
        )
        publication = ProviderClaim.create(
            provider=name,
            candidate=candidate.identity,
            kind=ClaimKind.PUBLICATION_DATE,
            value="2024-01-02"
            if ordinal and variant in {"date_conflict", "wrong_event"}
            else "2025-02-03",
            state=FieldState.VALID,
            scope=ClaimScope.EDITION,
            applicability="not_applicable",
            date_event=DateEvent.MANIFESTATION_PUBLICATION,
            raw_order=5,
        )
        publisher_claim = ProviderClaim.create(
            provider=name,
            candidate=candidate.identity,
            kind=ClaimKind.PUBLISHER,
            value="Example Audio",
            state=FieldState.VALID,
            scope=ClaimScope.EDITION,
            applicability="not_applicable",
            raw_order=6,
        )
        observation = replace(
            asin_lane_observation(base.local_claims),
            provider=name,
            candidates=(
                replace(
                    candidate,
                    claims=(
                        *candidate.claims,
                        *(
                            (publication,)
                            if not (ordinal and variant == "wrong_event")
                            else ()
                        ),
                        publisher_claim,
                    ),
                    evidence=(
                        *candidate.evidence,
                        *(
                            (
                                ProviderEvidence(
                                    ProviderEvidenceKind.FIRST_PUBLICATION_DATE,
                                    "2024-01-02",
                                    ClaimScope.WORK,
                                ),
                            )
                            if ordinal and variant == "wrong_event"
                            else ()
                        ),
                    ),
                ),
            ),
        )
        providers.append(
            qualify_provider_observation(
                observation,
                MetadataLookup(
                    ProviderQueryKind.ASIN,
                    base.local_claims,
                    work_title=base.target.current_title,
                    work_authors=("Corin Halloway",),
                    audio=base.audio,
                ),
            )
        )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=tuple(providers),
        audio=base.audio,
    )
    report = MetadataReport.from_json(report.to_json())
    proposal = evaluate_report(report)
    results = {value.destination: value for value in proposal.results}
    date = results[TargetDestination.PUBLISHED_DATE]
    publisher = results[TargetDestination.PUBLISHER]
    if variant == "recording_mismatch":
        assert not date.alternatives and not publisher.alternatives
        return
    assert len(publisher.alternatives) == 1
    assert publisher.alternatives[0].value.value == "Example Audio"
    assert len(publisher.alternatives[0].correlations) == 1
    # Recording publication remains evidence, but cannot vote on the work's original event.
    assert not date.alternatives
    assert any(
        claim.kind is ClaimKind.PUBLICATION_DATE
        and claim.date_event is DateEvent.MANIFESTATION_PUBLICATION
        for provider in report.providers
        for candidate in provider.candidates
        for claim in candidate.claims
    )
    packet = ShadowReviewPacket.create(
        ReviewCase.create(proposal, report), proposal, report
    )
    reopened = ShadowReviewPacket.from_json(packet.to_json(), report, proposal)
    decisions = decide_shadow_packet(reopened)
    if variant == "date_conflict":
        assert date.selected_alternative_id is None
        assert not any(
            value.destination == "publishedDate"
            and value.recommendation == "recommend_candidate"
            for value in decisions.decisions
        )


def _recording_with_publishers(names: tuple[str, ...]) -> MetadataReport:
    """One recording two providers describe, each naming its own publisher."""
    base = asserted_asin_report(provider_duration="58200.000")
    providers = []
    for provider, name in zip(("catalogue", "mirror"), names, strict=True):
        candidate = audiobook_candidate(
            base.local_claims, provider=provider, duration="58200.000"
        )
        publisher = ProviderClaim.create(
            provider=provider,
            candidate=candidate.identity,
            kind=ClaimKind.PUBLISHER,
            value=name,
            state=FieldState.VALID,
            scope=ClaimScope.EDITION,
            applicability="not_applicable",
            raw_order=6,
        )
        providers.append(
            qualify_provider_observation(
                replace(
                    asin_lane_observation(base.local_claims),
                    provider=provider,
                    candidates=(
                        replace(candidate, claims=(*candidate.claims, publisher)),
                    ),
                ),
                MetadataLookup(
                    ProviderQueryKind.ASIN,
                    base.local_claims,
                    work_title=base.target.current_title,
                    work_authors=("Corin Halloway",),
                    audio=base.audio,
                ),
            )
        )
    return MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=tuple(providers),
        audio=base.audio,
    )


@pytest.mark.parametrize(
    "names,disposition,reason",
    (
        (
            ("Example Audio", "Example Audio Plc"),
            "candidate",
            "unique_supported_candidate",
        ),
        (("Example Audio", "Other Audio"), "conflict", "ambiguous_eligible_actions"),
    ),
    ids=("one_company_with_and_without_plc", "two_companies"),
)
def test_a_recordings_publisher_is_filled_only_when_its_names_differ_by_plc(
    names, disposition, reason
):
    report = _recording_with_publishers(names)
    publisher = _recording_outcomes(report, ("publisher_preference",))["publisher"]
    assert (publisher.disposition, publisher.reason_code) == (disposition, reason)
    (result,) = (
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination.PUBLISHER
    )
    offered = {value.alternative_id for value in result.alternatives}
    assert len(offered) == 2
    assert publisher.candidate_id in (offered if disposition == "candidate" else {None})


def test_numeric_recording_asin_survives_actual_packet_linkage_and_reopen():
    base = asserted_asin_report(provider_duration="58200.000")
    observation = asin_lane_observation(base.local_claims)
    candidate = audiobook_candidate(
        base.local_claims, identity="audio-product-1234567890", asin="1234567890"
    )
    date = ProviderClaim.create(
        provider=observation.provider,
        candidate=candidate.identity,
        kind=ClaimKind.PUBLICATION_DATE,
        value="2025-02-03",
        state=FieldState.VALID,
        scope=ClaimScope.EDITION,
        applicability="not_applicable",
        raw_order=5,
    )
    observation = replace(
        observation, candidates=(replace(candidate, claims=(*candidate.claims, date)),)
    )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        audio=base.audio,
        providers=(
            qualify_provider_observation(
                observation,
                MetadataLookup(
                    ProviderQueryKind.ASIN,
                    base.local_claims,
                    work_title=base.target.current_title,
                    work_authors=("Corin Halloway",),
                    audio=base.audio,
                ),
            ),
        ),
    )
    report = MetadataReport.from_json(report.to_json())
    proposal = evaluate_report(report)
    packet = ShadowReviewPacket.create(
        ReviewCase.create(proposal, report), proposal, report
    )
    assert ShadowReviewPacket.from_json(packet.to_json(), report, proposal) == packet
    citation = next(
        value for value in packet.citations if value["citation_id"] == date.reference
    )
    assert citation["fact"]["linkage"]["identifier_facts"][0]["value"] == "1234567890"
    for invalid in (
        "123456789",
        "12345678901",
        "123456789!",
        "１２３４５６７８９０",
        "B000000001",
    ):
        document = json.loads(packet.to_json())
        changed = next(
            value
            for value in document["citations"]
            if value["citation_id"] == date.reference
        )
        changed["fact"]["linkage"]["identifier_facts"][0]["value"] = invalid
        with pytest.raises(ShadowReviewValueError):
            ShadowReviewPacket.from_json(
                json.dumps(
                    document, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ),
                report,
                proposal,
            )


@pytest.mark.parametrize(
    "duration, supported", (("58200.000", True), ("12000.000", False))
)
def test_recording_support_is_recomputed_through_packet_reopen(duration, supported):
    report = asserted_asin_report(provider_duration=duration)
    proposal = evaluate_report(report)
    case = ReviewCase.create(proposal, report)
    packet = ShadowReviewPacket.create(case, proposal, report)
    reopened = ShadowReviewPacket.from_json(packet.to_json(), report, proposal)
    summaries = [
        candidate["decision_summary"]
        for result in reopened.proposals
        for candidate in result["candidates"]
    ]
    assert any(summary["recording_support"] for summary in summaries) is supported
    decisions = decide_shadow_packet(reopened)
    if supported:
        narrator = next(
            value for value in decisions.decisions if value.destination == "narrators"
        )
        assert narrator.recommendation == "recommend_candidate"
        assert narrator.reason_code == "unique_supported_candidate"
    else:
        assert not any(
            value.destination == "narrators"
            and value.recommendation == "recommend_candidate"
            for value in decisions.decisions
        )


@pytest.mark.parametrize(
    "state, role, local_asin, supported",
    (
        (FieldState.MALFORMED, "narrator", None, False),
        (FieldState.VALID, "translator", "B0SYNE7P1K", False),
        (FieldState.VALID, "translator", None, False),
        (FieldState.VALID, "narrator", None, True),
    ),
)
def test_incomplete_or_mixed_narrator_credits_cannot_gain_packet_authority(
    state, role, local_asin, supported
):
    base = asserted_asin_report(provider_duration="58200.000", local_asin=local_asin)
    observation = asin_lane_observation(base.local_claims)
    candidate = observation.candidates[0]
    extra = ProviderClaim.create(
        provider=observation.provider,
        candidate=candidate.identity,
        kind=ClaimKind.CONTRIBUTOR,
        value=None if state is FieldState.MALFORMED else "Other Contributor",
        state=state,
        scope=ClaimScope.WORK,
        applicability="not_applicable",
        role=role,
        raw_order=5,
    )
    observation = replace(
        observation, candidates=(replace(candidate, claims=(*candidate.claims, extra)),)
    )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        audio=base.audio,
        providers=(
            qualify_provider_observation(
                observation,
                MetadataLookup(
                    ProviderQueryKind.ASIN,
                    base.local_claims,
                    work_title=base.target.current_title,
                    work_authors=("Corin Halloway",),
                    audio=base.audio,
                ),
            ),
        ),
    )
    proposal = evaluate_report(report)
    case = ReviewCase.create(proposal, report)
    packet = ShadowReviewPacket.create(case, proposal, report)
    reopened = ShadowReviewPacket.from_json(packet.to_json(), report, proposal)
    if state is FieldState.MALFORMED or (role == "translator" and local_asin is None):
        # A translator credit fails exact work admission, so on a fed lane the
        # answer keeps only its ASIN and nothing reaches the packet (#1257).
        result = next(
            value
            for value in proposal.results
            if value.destination is TargetDestination.NARRATORS
        )
        assert state is not FieldState.MALFORMED or result.reasons == (
            "no_supported_evidence",
        )
        assert not any(
            value["destination"] == "narrators" for value in reopened.proposals
        )
        assert not any(
            value.destination == "narrators"
            for value in decide_shadow_packet(reopened).decisions
        )
        return
    narrator = next(
        value for value in reopened.proposals if value["destination"] == "narrators"
    )
    assert narrator["candidates"]
    assert (
        any(
            value["decision_summary"]["recording_support"]
            for value in narrator["candidates"]
        )
        is supported
    )
    decision = next(
        value
        for value in decide_shadow_packet(reopened).decisions
        if value.destination == "narrators"
    )
    assert (decision.recommendation == "recommend_candidate") is supported


def _accept(case: ReviewCase, destination: TargetDestination) -> HumanDecision:
    proposal = next(
        value for value in case.proposals if value["destination"] == destination.value
    )
    result = proposal["result"]
    assert type(result) is dict
    alternatives = result["alternatives"]
    assert type(alternatives) is list
    selected = alternatives[0]["value"]
    return HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination=destination.value,
        actor="owner",
        outcome="accept",
        selected_value=selected,
        idempotency_key="review-decision-0001",
        occurred_at=1_000,
    )


def test_an_admitted_recording_is_a_case_the_owner_can_decide() -> None:
    """The unit outcome: a recording produces the same case an ebook does."""
    case = _case(admitted_audiobook_report())

    assert "audiobook" == case.media_kind
    assert {TargetDestination.ASIN.value, TargetDestination.NARRATORS.value} == {
        value["destination"] for value in case.actionable
    }


def test_a_recording_decision_applies_exactly_as_an_ebook_one_does() -> None:
    case = _case(admitted_audiobook_report())

    decision = _accept(case, TargetDestination.ASIN)

    assert "apply" == decision.application
    # The posture is bound into the decision's identity, so it cannot be
    # edited off the retained fact without breaking the document.
    assert decision == HumanDecision.from_json(decision.to_json())
    projected = _decision_projection(decision)
    assert "apply" == projected["application"]
    assert projected["application_reason"] is None
    authority = authority_from_decision(decision)
    assert authority is not None
    assert "human" == authority.origin
    assert decision.decision_id == authority.decision_id


def test_an_ebook_decision_is_unchanged_and_still_applies() -> None:
    case = _case(ebook_report())

    decision = _accept(case, TargetDestination.TITLE)

    assert "ebook" == case.media_kind
    assert "apply" == decision.application
    assert _decision_projection(decision)["application_reason"] is None


def test_the_guarded_planner_refuses_a_retained_decision_by_name() -> None:
    """A silent `None` is what an unaccepted decision returns; this is not that.

    The scheduler and the pending-write SQL both filter a retained document out
    long before the planner sees it, so reaching this seam is a defect and it
    says which one.
    """
    decision = retained_recorded_only_decision(
        _case(admitted_audiobook_report()), TargetDestination.ASIN
    )

    with pytest.raises(GuardedApplicationError) as raised:
        authority_from_decision(decision)

    assert "recorded_only" == raised.value.code


def test_no_automatic_authority_is_ever_offered_a_recording() -> None:
    """A61: the automatic lane abstains, whatever the recording's fields say.

    The narrator alternative is exactly the shape a qualified policy option
    acts on for an ebook, and it is still left to the owner.
    """
    report = admitted_audiobook_report()
    case = _case(report)
    proposal_set = evaluate_report(report)
    packet = ShadowReviewPacket.create(case, proposal_set, report)

    assert "audiobook" == case.media_kind
    # The packet still forms -- the owner's own preview reads it -- and the
    # projection seam is what refuses to publish an outcome from it.
    assert packet.review_case_id == case.review_case_id


def test_a_retained_recorded_only_decision_is_history_on_a_recording_only() -> None:
    """The posture is re-derived from the case, not trusted from the document.

    An F45 document re-sealed with every digest validates against itself; it
    still has to agree with the case it names. A recording may carry it as
    history, an ebook case never could, and no owner may submit one as new
    work on either medium.
    """
    case = _case(admitted_audiobook_report())
    retained = retained_recorded_only_decision(case, TargetDestination.ASIN)

    assert "recorded_only" == retained.application
    assert RECORDED_ONLY_REASON == _decision_projection(retained)["application_reason"]
    assert "recorded, not applied" in RECORDED_ONLY_REASON
    assert "before audiobook writes were available" in RECORDED_ONLY_REASON
    # Readable history: the retained document still validates against the case
    # it was decided on.
    retained.validate_for(case)

    # It is never new work, on the case it names or any other.
    with pytest.raises(HumanDecisionError) as submitted:
        retained.validate_new_for(case)

    assert "stale" == str(submitted.value)

    # P2-2: the browse projection holds the proposal document rather than the
    # case, and clears attention from what it validates, so it has to reach the
    # same verdict from what it has.
    browse: dict[str, object] = {
        "target_fingerprint": case.target_fingerprint,
        "proposal_set_id": case.proposal_set_id,
        "proposal_document": case.proposal_document,
        "results": [
            value.to_data()
            for value in ProposalSet.from_json(case.proposal_document).results
        ],
    }
    retained.validate_in(DecisionScope.of_browse_case(case.review_case_id, browse))


def test_a_retained_recorded_only_decision_is_stale_against_an_ebook_case() -> None:
    """`recorded_only` was never an ebook posture, so it cannot become one."""
    case = _case(ebook_report())
    retained = retained_recorded_only_decision(case, TargetDestination.TITLE)

    assert "ebook" == case.media_kind
    with pytest.raises(HumanDecisionError) as raised:
        retained.validate_for(case)

    assert "stale" == str(raised.value)

    browse: dict[str, object] = {
        "target_fingerprint": case.target_fingerprint,
        "proposal_set_id": case.proposal_set_id,
        "proposal_document": case.proposal_document,
        "results": [
            value.to_data()
            for value in ProposalSet.from_json(case.proposal_document).results
        ],
    }
    with pytest.raises(HumanDecisionError) as browsed:
        retained.validate_in(DecisionScope.of_browse_case(case.review_case_id, browse))

    assert "stale" == str(browsed.value)


def test_an_asserted_asin_outside_the_band_admits_no_recording() -> None:
    """P1-1: a retained candidate is not an admission.

    An ASIN lane fed by a target assertion keeps its candidate in the demoted
    work shape when the runtime band rejects it, so presence alone would form
    proposals for a product this recording is not (ADR-0061).
    """
    report = asserted_asin_report(provider_duration="12000.000")

    assert admitted_audiobook_identity(report) is False


def test_an_asserted_asin_inside_the_band_admits_the_recording() -> None:
    report = asserted_asin_report(provider_duration="58200.000")

    assert admitted_audiobook_identity(report) is True


def test_the_items_own_asin_is_no_exemption_from_the_band() -> None:
    """An embedded identifier naming a different cut is what the band settles."""
    report = asserted_asin_report(
        provider_duration="12000.000", local_asin="B0SYNE7P1K"
    )

    assert admitted_audiobook_identity(report) is False


def test_the_items_own_asin_inside_the_band_admits_the_recording() -> None:
    report = asserted_asin_report(
        provider_duration="58200.000", local_asin="B0SYNE7P1K"
    )

    assert admitted_audiobook_identity(report) is True


def _epub_narrator_case() -> ReviewCase:
    """One EPUB case whose narrator field the owner can still decide.

    Two independent sources state one cast, so the corroboration guard lets the
    proposal through and the API would accept a decision on it even though the
    rail omits the field for an EPUB.
    """
    report = _proposal_report(
        fields=_proposal_fields(),
        providers=(
            _proposal_provider(
                "hardcover",
                "edition-1",
                (_epub_narrator("hardcover", "edition-1"),),
                authority="hardcover",
            ),
            _proposal_provider(
                "open-library",
                "edition-2",
                (_epub_narrator("open-library", "edition-2"),),
                authority="open_library",
            ),
        ),
    )
    return _case(report)


def test_an_epub_narrator_decision_now_becomes_a_plannable_value() -> None:
    """P1-2: a decided narrator cast is a write on both media.

    The EPUB path is the exposed one, so it is where the fifteenth destination
    joining the guarded envelope is proven from the decision inward.
    """
    case = _epub_narrator_case()
    decision = _accept(case, TargetDestination.NARRATORS)

    assert "ebook" == case.media_kind
    assert "apply" == decision.application
    assert "narrators" in SUPPORTED_DESTINATIONS
    assert ["Nia Narrator"] == project_decision_value(
        decision.destination, decision.selected_value
    )


def test_the_attention_lens_lists_the_field_the_library_row_counted() -> None:
    """P1-3: the lens and the count answer the same question.

    A recording's ASIN is a settled `propose_change`, and the membership query
    holds no medium-specific reason, so the lens leaves it out exactly as it
    would an ebook's (#1249). When a shared reason does put it on the page --
    here a policy Ask -- the lens lists the field its own row counted.
    """
    report = admitted_audiobook_report()
    case = _case(report)
    asin = next(
        value
        for value in case.proposals
        if value["destination"] == TargetDestination.ASIN.value
    )
    result = asin["result"]
    assert type(result) is dict
    assert "propose_change" == result["outcome"]
    facts = _case_and_report(case.to_json(), report.to_json())

    assert _attention_item(*facts, TargetDestination.ASIN.value, 1) is None
    item = _attention_item(
        *facts, TargetDestination.ASIN.value, 1, policy_attention=True
    )

    assert item is not None
    assert TargetDestination.ASIN.value == item["destination"]
    assert 1 == item["work_attention_count"]
    assert "m4b" == item["media_kind"]


def test_a_shadow_disposition_never_drops_a_recording_from_the_attention_lens() -> None:
    """The lens pages exactly the rows the membership query counted.

    `automatic_outcome` here is the latest shadow disposition the projection
    wrote, not a durable decision: it carries `manual`, `ignore`,
    `unsupported`, `keep_current`, `candidate` or `abstention`. The query that
    selected this row -- a series fill its policy routes to Ask -- already
    excluded every field a durable automatic decision settled, so none of
    those dispositions may remove the recording's field from the page --
    doing so would report a total the page is shorter than (#967).
    """
    report = corroborated_audiobook_report()
    case = _case(report)
    destination = TargetDestination.SERIES.value

    facts = _case_and_report(case.to_json(), report.to_json())
    assert _attention_item(*facts, destination, 1, policy_attention=True) is not None
    for disposition in (
        "abstention",
        "candidate",
        "ignore",
        "keep_current",
        "manual",
        "unsupported",
    ):
        assert (
            _attention_item(
                *facts,
                destination,
                1,
                automatic_outcome=disposition,
                policy_attention=True,
            )
            is not None
        ), disposition


def test_a_chapter_basis_admits_against_an_author_without_its_producer() -> None:
    """The chapter route compares the record's author without its suffix (#1880)."""
    from mechanical_librarian.domain.metadata_report import target_performance_claims

    base = chapter_runtime_report()
    fields = tuple(
        TargetField(
            TargetDestination.AUTHORS,
            TargetFieldState.VALUE,
            ("Corin Halloway - Graphic Audio",),
        )
        if field.destination is TargetDestination.AUTHORS
        else field
        for field in base.target.fields
    )
    report = MetadataReport.create(
        target=replace(base.target, fields=fields),
        file=base.file,
        local_claims=(*target_performance_claims(fields), *base.local_claims),
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
    )

    assert recording_identity_basis(report) == recording_identity_basis(base)
    assert recording_identity_basis(report) is not None


def test_missing_provider_runtime_uses_complete_local_asin_chapters() -> None:
    report = chapter_runtime_report()
    assert admitted_audiobook_identity(report)
    assert recording_identity_basis(report) == {
        "basis": "chapter_runtime_and_structure",
        "provider": "catalogue",
        "candidate": "audible-product-B0SYNE7P1K",
    }
    reopened = MetadataReport.from_json(report.to_json())
    assert recording_identity_basis(reopened) == recording_identity_basis(report)
    case = _case(reopened)
    assert {p["destination"] for p in case.actionable} == {"asin", "narrators"}
    decision = _accept(case, TargetDestination.NARRATORS)
    assert decision.outcome == "accept"
    assert decision.actor == "owner"


@pytest.mark.parametrize(
    "state,value",
    (
        ("malformed", None),
        ("valid", "0.000"),
        ("valid", "2000.000"),
        ("valid", "4000.000"),
    ),
)
def test_missing_runtime_fallback_refuses_invalid_or_conflicting_duration(
    state, value
) -> None:
    assert not admitted_audiobook_identity(
        chapter_runtime_report(
            provider_duration=value, duration_state=FieldState(state)
        )
    )


def test_existing_runtime_admission_keeps_null_chapter_attribution() -> None:
    report = chapter_runtime_report(
        provider_duration="1740.000",
        duration_state=FieldState.VALID,
        chapter_rows_omitted=True,
    )
    assert admitted_audiobook_identity(report)
    assert recording_identity_basis(report) is None


def test_target_only_asin_can_use_complete_chapter_fallback() -> None:
    assert admitted_audiobook_identity(
        chapter_runtime_report(asin_basis="target_metadata")
    )


@pytest.mark.parametrize(
    "local_duration,omitted", ((None, False), ("0.000", False), ("1748.000", True))
)
def test_missing_local_runtime_and_omitted_rows_cannot_admit(
    local_duration, omitted
) -> None:
    assert not admitted_audiobook_identity(
        chapter_runtime_report(
            local_duration=local_duration, chapter_rows_omitted=omitted
        )
    )


def test_cross_provider_runtime_conflict_blocks_chapter_fallback() -> None:
    first = chapter_runtime_report()
    other = chapter_runtime_report(
        provider="registry",
        provider_duration="2000.000",
        duration_state=FieldState.VALID,
    )
    report = MetadataReport.create(
        target=first.target,
        file=first.file,
        local_claims=first.local_claims,
        local_reasons=first.local_reasons,
        providers=(*first.providers, *other.providers),
        audio=first.audio,
    )
    assert not admitted_audiobook_identity(report)
    assert not admitted_audiobook_identity(MetadataReport.from_json(report.to_json()))


@pytest.mark.parametrize(
    "mutation",
    (
        "missing_duration",
        "missing_asin_link",
        "unbound_asin_lane",
        "wrong_asin_lane",
        "foreign_authority",
    ),
)
def test_chapter_fallback_needs_retained_matched_local_asin_evidence(
    mutation: str,
) -> None:
    from dataclasses import replace

    from mechanical_librarian.domain.metadata_report import ClaimKind, ProviderQueryKind

    base = chapter_runtime_report()
    observation = base.providers[0]
    candidate = observation.candidates[0]
    if mutation == "missing_duration":
        candidate = replace(
            candidate,
            claims=tuple(
                c for c in candidate.claims if c.kind is not ClaimKind.DURATION
            ),
        )
    elif mutation == "missing_asin_link":
        candidate = replace(
            candidate,
            claims=tuple(
                replace(c, links=()) if c.kind is ClaimKind.ASIN else c
                for c in candidate.claims
            ),
        )
    if mutation in {"missing_duration", "missing_asin_link"}:
        observation = replace(observation, candidates=(candidate,))
    elif mutation == "wrong_asin_lane":
        from mechanical_librarian.application.metadata_report import (
            _asin_discovery_lane,
        )
        from mechanical_librarian.domain.metadata_report import (
            provider_lane_candidate_reference,
        )

        lane = observation.lanes[0]
        identity = _asin_discovery_lane("B000000002", lane.input_references).identity
        observation = replace(
            observation,
            lanes=(
                replace(
                    lane,
                    identity=identity,
                    candidates=tuple(
                        replace(
                            value,
                            reference=provider_lane_candidate_reference(
                                observation.provider,
                                identity,
                                value.edition_identity,
                                value.work_identity,
                            ),
                        )
                        for value in lane.candidates
                    ),
                ),
            ),
        )
    elif mutation == "unbound_asin_lane":
        observation = replace(
            observation,
            lanes=(),
            query_kind=ProviderQueryKind.ASIN,
            input_references=(),
        )
    else:
        # No lane outside an audiobook authority states how it kept a
        # recording (#1723), so the foreign lane carries no value.
        observation = replace(
            observation,
            authority=None,
            lanes=tuple(
                replace(
                    lane,
                    candidates=tuple(
                        replace(value, admission_basis=None)
                        for value in lane.candidates
                    ),
                )
                for lane in observation.lanes
            ),
        )
    if mutation == "wrong_asin_lane":
        # A lane that asked for another ASIN cannot have kept this product on
        # any route, so the report refuses the value it states (#1723).
        from mechanical_librarian.domain.metadata_report import ReportValueError

        with pytest.raises(ReportValueError, match="admission basis"):
            MetadataReport.create(
                target=base.target,
                file=base.file,
                local_claims=base.local_claims,
                local_reasons=base.local_reasons,
                providers=(observation,),
                audio=base.audio,
            )
        return
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=(observation,),
        audio=base.audio,
    )
    if mutation == "missing_asin_link":
        # Canonical report construction regenerates comparison links from the
        # retained values; it does not preserve a caller's omitted comparison.
        asin = next(
            c
            for c in report.providers[0].candidates[0].claims
            if c.kind is ClaimKind.ASIN
        )
        assert asin.links
        assert admitted_audiobook_identity(report)
    else:
        assert not admitted_audiobook_identity(report)
        assert (
            recording_identity_basis(MetadataReport.from_json(report.to_json())) is None
        )


def test_two_supporting_providers_use_one_deterministic_recording_source() -> None:
    first = chapter_runtime_report(provider="zulu")
    second = chapter_runtime_report(provider="alpha")
    for observations in (
        (first.providers[0], second.providers[0]),
        (second.providers[0], first.providers[0]),
    ):
        report = MetadataReport.create(
            target=first.target,
            file=first.file,
            local_claims=first.local_claims,
            local_reasons=first.local_reasons,
            providers=tuple(
                sorted(observations, key=lambda observation: observation.provider)
            ),
            audio=first.audio,
        )
        assert admitted_audiobook_identity(report)
        assert recording_identity_basis(report) == {
            "basis": "chapter_runtime_and_structure",
            "provider": "alpha",
            "candidate": "audible-product-B0SYNE7P1K",
        }


def test_multiple_local_asins_do_not_grant_chapter_admission() -> None:
    from mechanical_librarian.domain.metadata_report import ClaimKind, LocalClaim

    base = chapter_runtime_report()
    # A second embedded ASIN beside the one the lane asked for. Built here
    # rather than through the fixture, whose lane would then ask for this
    # ASIN and answer with a product that never names it (#1723).
    other = LocalClaim.create(
        kind=ClaimKind.ASIN,
        observed="B0CW1KL2QD",
        canonical="B0CW1KL2QD",
        excerpt="B0CW1KL2QD",
        applicability="not_applicable",
        basis="embedded_tag",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        occurrence=3,
    )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=(*base.local_claims, other),
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
    )
    assert not admitted_audiobook_identity(report)
    assert recording_identity_basis(report) is None


def _beside_lookup(
    support: MetadataReport,
    hints: MetadataReport,
    *,
    source: ProviderObservation | None = None,
    audio: AudioFacts | None = None,
) -> MetadataReport:
    """`support`'s recording beside the products another source only looked up.

    `source` and `audio` stand in for the lookup's own observation and for the
    recording's own audio facts.
    """
    lookups = hints.providers if source is None else (source,)
    return MetadataReport.create(
        target=support.target,
        file=support.file,
        local_claims=tuple(
            sorted(
                {
                    claim.reference: claim
                    for claim in (*support.local_claims, *hints.local_claims)
                }.values(),
                key=lambda claim: claim.reference,
            )
        ),
        local_reasons=support.local_reasons,
        providers=tuple(
            sorted((*support.providers, *lookups), key=lambda p: p.provider)
        ),
        audio=audio or support.audio,
    )


@pytest.mark.parametrize("hint_provider", ("alpha", "zulu"))
@pytest.mark.parametrize(
    "duration, admitted", (("2000.000", False), ("1748.000", True))
)
def test_lookup_runtime_veto_precedes_source_selection(
    hint_provider, duration, admitted
):
    from tests.support.audiobook_reports import recording_lookup_report

    support = chapter_runtime_report(provider="middle")
    hints = recording_lookup_report(
        provider=hint_provider, asins=("B0SYNE7P1K", "B000000002"), duration=duration
    )
    reopened = MetadataReport.from_json(_beside_lookup(support, hints).to_json())
    assert admitted_audiobook_identity(reopened) is admitted
    assert bool(recording_identity_basis(reopened)) is admitted
    assert reopened.providers[0 if hint_provider == "alpha" else 1].candidates == ()
    from mechanical_librarian.domain.proposal_set import evaluate_report

    retained = reopened.providers[0 if hint_provider == "alpha" else 1]
    narrator_references = {
        claim.reference
        for candidate in retained.recording_lookup_candidates
        for claim in candidate.claims
        if claim.kind is ClaimKind.CONTRIBUTOR and claim.role == "narrator"
    }
    assert narrator_references
    narrator = next(
        result
        for result in evaluate_report(reopened).results
        if result.destination is TargetDestination.NARRATORS
    )
    offered_references = {
        reference
        for alternative in narrator.alternatives
        for reference in alternative.evidence_references
    }
    assert narrator_references.issubset(offered_references) is admitted
    if not admitted:
        assert narrator_references.isdisjoint(offered_references)


def _duration_claims(
    candidate: ProviderCandidate, *durations: str
) -> tuple[ProviderClaim, ...]:
    """One stated running time after another, in the product's own order."""
    return tuple(
        ProviderClaim.create(
            provider="alpha",
            candidate=candidate.identity,
            kind=ClaimKind.DURATION,
            value=duration,
            state=FieldState.VALID,
            scope=ClaimScope.EDITION,
            applicability="not_applicable",
            raw_order=len(candidate.claims) + index,
        )
        for index, duration in enumerate(durations)
    )


@pytest.mark.parametrize(
    ("durations", "admitted"),
    ((("1748.000",), True), (("1748.000", "2000.000"), False)),
    ids=("one_runtime", "two_runtimes"),
)
def test_every_product_of_the_recording_must_state_one_agreeing_runtime(
    durations: tuple[str, ...], admitted: bool
) -> None:
    """A product naming no ASIN is passed over, and the next is still read."""
    from tests.support.audiobook_reports import recording_lookup_report

    hints = recording_lookup_report(
        provider="alpha", asins=("B000000002", "B0SYNE7P1K"), duration="1748.000"
    )
    (source,) = hints.providers
    unnamed, named = source.recording_lookup_candidates
    changed = (
        replace(
            unnamed,
            claims=tuple(c for c in unnamed.claims if c.kind is not ClaimKind.ASIN),
        ),
        replace(
            named,
            claims=(
                *(c for c in named.claims if c.kind is not ClaimKind.DURATION),
                *_duration_claims(named, *durations),
            ),
        ),
    )
    report = _beside_lookup(
        chapter_runtime_report(provider="middle"),
        hints,
        source=replace(source, recording_lookup_candidates=changed),
    )

    assert (recording_identity_basis(report) is not None) is admitted


@pytest.mark.parametrize(
    ("duration", "admitted"),
    (
        ("1657.000", False),
        ("1658.000", True),
        ("1838.000", True),
        ("1839.000", False),
    ),
)
@pytest.mark.parametrize("stated", (None, "1748.000"), ids=("unstated", "stated"))
def test_a_lookup_is_measured_from_the_runtime_the_file_has(
    stated: str | None, duration: str, admitted: bool
) -> None:
    """The stated runtime, or the chapters' own end where the file states none."""
    from mechanical_librarian.domain.audio_inspection import (
        AudioObservation,
        AudioObservationKind,
    )
    from tests.support.audiobook_reports import recording_lookup_report

    support = chapter_runtime_report(provider="middle", local_duration=stated)
    assert support.audio is not None
    if stated is None:
        audio = replace(
            support.audio,
            observations=(
                AudioObservation(AudioObservationKind.DURATION_UNSTATED, (1,)),
            ),
        )
    else:
        # The last chapter ends within the second a chapter table may be out by.
        last = support.audio.chapters[-1]
        audio = replace(
            support.audio,
            chapters=(
                *support.audio.chapters[:-1],
                replace(last, end_milliseconds=last.end_milliseconds - 1000),
            ),
        )
    hints = recording_lookup_report(
        provider="alpha", asins=("B0SYNE7P1K",), duration=duration
    )
    report = _beside_lookup(support, hints, audio=audio)

    assert (recording_identity_basis(report) is not None) is admitted


def test_a_longer_runtime_the_chapters_account_for_is_the_same_recording() -> None:
    """The product is longer by the one opening chapter only it has."""
    from mechanical_librarian.domain.audio_inspection import AudioChapter
    from mechanical_librarian.domain.metadata_report import ProviderChapterStructure

    durations = (175, 30, 101, 203, 307, 409, 503, 607, 40)
    chapters = []
    end = 0
    for ordinal, duration in enumerate(durations[1:], 1):
        chapters.append(AudioChapter(ordinal, end, end + duration * 1000, None))
        end += duration * 1000
    runtime = sum(durations)
    report = chapter_runtime_report(
        provider_duration=f"{runtime}.000",
        duration_state=FieldState.VALID,
        local_duration=f"{end // 1000}.000",
        chapters=tuple(chapters),
        structure=ProviderChapterStructure(len(durations), runtime, durations),
    )

    assert recording_identity_basis(report) is not None


@pytest.mark.parametrize("origin", ("library", "echoed_sidecar"))
@pytest.mark.parametrize(("language", "admitted"), (("en", True), ("de", False)))
def test_chapters_never_admit_a_product_in_another_language(
    origin: str, language: str, admitted: bool
) -> None:
    """The library's language, or a sidecar's that repeats the target's (#1481)."""
    from mechanical_librarian.domain.audio_inspection import AudioInspectionField
    from mechanical_librarian.domain.metadata_report import (
        AudioSidecarBinding,
        AudioSidecarDigest,
        AudioSidecarKind,
    )

    base = chapter_runtime_report()
    assert base.audio is not None
    (source,) = base.providers
    (product,) = source.candidates
    product = replace(
        product,
        claims=(
            *product.claims,
            ProviderClaim.create(
                provider=source.provider,
                candidate=product.identity,
                kind=ClaimKind.LANGUAGE,
                value=language,
                state=FieldState.VALID,
                scope=ClaimScope.EDITION,
                applicability="not_applicable",
                raw_order=len(product.claims),
            ),
        ),
    )
    target, audio = base.target, base.audio
    if origin == "echoed_sidecar":
        target = replace(
            target,
            fields=tuple(
                TargetField(field.destination, TargetFieldState.VALUE, "en")
                if field.destination is TargetDestination.LANGUAGE
                else field
                for field in target.fields
            ),
        )
        audio = replace(
            audio,
            sidecars=(
                AudioSidecarDigest(
                    "book.opf",
                    "c" * 64,
                    AudioSidecarKind.OPF,
                    AudioSidecarBinding.TRACK,
                    echoed=(AudioInspectionField.LANGUAGE,),
                ),
            ),
        )
    report = MetadataReport.create(
        target=target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=(replace(source, candidates=(product,)),),
        audio=audio,
        library_languages=("en",) if origin == "library" else (),
    )

    assert (recording_identity_basis(report) is not None) is admitted


@pytest.mark.parametrize("basis", ("embedded_tag", "target_metadata"))
def test_unlaned_chapter_support_requires_actual_local_asin_references(
    basis: str,
) -> None:
    from dataclasses import replace

    from mechanical_librarian.domain.metadata_report import ProviderQueryKind

    base = chapter_runtime_report(asin_basis=basis)
    source = base.providers[0]
    observation = replace(
        source,
        lanes=(),
        query_kind=ProviderQueryKind.ASIN,
        input_references=source.lanes[0].input_references,
    )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=(observation,),
        audio=base.audio,
    )
    assert admitted_audiobook_identity(report) is (basis == "embedded_tag")
    assert admitted_audiobook_identity(MetadataReport.from_json(report.to_json())) is (
        basis == "embedded_tag"
    )


@pytest.mark.parametrize(
    "current,desired,operation",
    [
        (None, ["Example Narrator"], "fill"),
        (["Example Narrator"], ["Example Narrator"], "preserve"),
        (["Example Narrator"], ["EXAMPLE NARRATOR"], "normalize"),
        (["Example Narrator"], ["Example Narrator", "Another Narrator"], "add"),
        (["Different Narrator"], ["Example Narrator"], "replace"),
        (
            ["Example Narrator", "Other Narrator"],
            ["Example Narrator", "Another Narrator"],
            "replace",
        ),
    ],
)
def test_narrator_qualification_names_actual_effect(current, desired, operation):
    assert identity_for_effect(
        "narrators", "contributor_names", "canonical", current, desired
    ) == ("contributor_names:canonical:audiobook_narrators_" + operation)


_KEPT_SERIES = {"name": "Example Cycle", "sequence": "1"}


@pytest.mark.parametrize(
    "destination,category,option,current,desired,identity",
    (
        ("tags", "tags", "add", ["A"], ["A", "B"], "tags:add:audiobook_tags_add"),
        ("tags", "tags", "add", ["A", "X"], ["A", "B"], None),
        (
            "tags",
            "tags",
            "replace",
            ["A", "X"],
            ["A", "B"],
            "tags:replace:audiobook_tags_replace",
        ),
        (
            "genres",
            "genres",
            "add",
            ["Fantasy", "Mystery"],
            ["Fantasy", "Horror"],
            None,
        ),
        (
            "series",
            "series",
            "add_qualified",
            [_KEPT_SERIES, {"name": "Other Cycle", "sequence": "2"}],
            [_KEPT_SERIES, {"name": "Another Cycle", "sequence": "3"}],
            None,
        ),
        (
            "series",
            "series",
            "add_qualified",
            [{"name": "Cycle d'E\u0301te\u0301", "sequence": "2"}],
            [{"name": "Cycle d'Été", "sequence": "2"}, _KEPT_SERIES],
            "series:add_qualified:audiobook_series_add",
        ),
        (
            "isbn",
            "isbn_form",
            "prefer_isbn13",
            "0306406152",
            "9780306406157",
            "isbn_form:prefer_isbn13:audiobook_isbn_normalize",
        ),
        (
            "isbn",
            "isbn_form",
            "prefer_isbn13",
            "0306406152",
            "9781861972712",
            "isbn_form:prefer_isbn13:audiobook_isbn_replace",
        ),
        (
            "isbn",
            "isbn_form",
            "prefer_isbn13",
            "12345",
            "9781861972712",
            "isbn_form:prefer_isbn13:audiobook_isbn_replace_invalid",
        ),
        (
            "isbn",
            "isbn_form",
            "preserve_exact",
            "1234567890128",
            "9781861972712",
            "isbn_form:preserve_exact:audiobook_isbn_replace_invalid",
        ),
        (
            "explicit",
            "explicit",
            "adult_product",
            None,
            True,
            "explicit:adult_product:audiobook_explicit_fill",
        ),
        ("explicit", "explicit", "adult_product", None, "yes", None),
        ("explicit", "explicit", "adult_product", False, 1, None),
        (
            "explicit",
            "explicit",
            "adult_product",
            False,
            True,
            "explicit:adult_product:audiobook_explicit_replace",
        ),
        (
            "explicit",
            "explicit",
            "adult_product",
            None,
            None,
            "explicit:adult_product:audiobook_explicit_preserve",
        ),
        ("explicit", "explicit", "adult_product", True, None, None),
        (
            "language",
            "language_rendering",
            "display_name",
            "und",
            "English",
            "language_rendering:display_name:audiobook_language_fill",
        ),
        (
            "subtitle",
            "subtitle",
            "fill_empty",
            "",
            "A Subtitle",
            "subtitle:fill_empty:audiobook_subtitle_fill",
        ),
        (
            "series",
            "series",
            "replace_qualified",
            [{"name": "EXAMPLE CYCLE", "sequence": "2"}],
            [{"name": "Example Cycle", "sequence": "2"}],
            "series:replace_qualified:audiobook_series_normalize",
        ),
        (
            "asin",
            "asin",
            "preserve_exact",
            "not-an-asin",
            "B0EXAMPLE1",
            "asin:preserve_exact:audiobook_asin_replace_invalid",
        ),
        (
            "asin",
            "asin",
            "preserve_exact",
            "B000000001",
            "B0EXAMPLE1",
            "asin:preserve_exact:audiobook_asin_replace_recording",
        ),
    ),
    ids=(
        "tags-add-keeps-every-member",
        "tags-add-drops-a-member",
        "tags-replace-drops-a-member",
        "genres-add-drops-a-member",
        "series-add-drops-a-member",
        "series-add-beside-separate-accents",
        "isbn-same-book",
        "isbn-another-book",
        "isbn-invalid-is-replaced",
        "isbn-ean-is-replaced",
        "explicit-boolean",
        "explicit-text",
        "explicit-number",
        "explicit-boolean-changed",
        "explicit-both-absent",
        "explicit-cleared",
        "language-unknown-is-filled",
        "subtitle-empty-text-is-filled",
        "series-respelt-is-normalized",
        "asin-invalid-is-replaced",
        "asin-another-recording-is-replaced",
    ),
)
def test_qualification_names_the_effect_on_the_retained_value(
    destination, category, option, current, desired, identity
):
    """An add keeps every current member, an ISBN normalizes only within one
    book, and an explicit flag is a boolean; anything else is the replace or
    the refusal it really is. An unknown language or empty text holds nothing
    to keep, and an ASIN replacement says whether the incumbent was invalid
    or another recording's."""
    assert (
        identity_for_effect(destination, category, option, current, desired) == identity
    )


def test_replacing_an_invalid_isbn_is_outside_the_passing_set():
    """A record must name the replacement before Automatic makes it (#2429)."""
    assert (
        not {
            identity
            for identity in F46_AUDIOBOOK_IDENTITIES
            if identity.endswith(":audiobook_isbn_replace_invalid")
        }
        & F46_PASSING_AUTOMATIC_OPTIONS
    )
    assert {
        "isbn_form:preserve_exact:audiobook_isbn_replace_invalid",
        "isbn_form:prefer_isbn13:audiobook_isbn_replace_invalid",
    } <= F46_AUDIOBOOK_IDENTITIES


def test_rich_effect_reconstruction_rejects_fill_identity_for_replacement():
    candidate = {"kind": "text", "value": "A supported source description."}
    # A placeholder incumbent is missing knowledge, so filling it is a fill
    # under either option and never a replacement (#1317).
    assert (
        project_audiobook_automatic_decision_value(
            "description",
            "description_fill",
            "replace_safe_plain_text:audiobook_description_fill",
            candidate,
            "Chapter 1",
        )
        == candidate
    )
    with pytest.raises(
        RichMetadataPreviewError, match="rich automatic operation is unqualified"
    ):
        project_audiobook_automatic_decision_value(
            "description",
            "description_fill",
            "replace_safe_plain_text:audiobook_description_replace",
            candidate,
            "Chapter 1",
        )

    header_led = "About the book\nA supported source description."
    with pytest.raises(
        RichMetadataPreviewError, match="rich automatic operation is unqualified"
    ):
        project_audiobook_automatic_decision_value(
            "description",
            "description_fill",
            "replace_safe_plain_text:audiobook_description_fill",
            candidate,
            header_led,
        )
    assert (
        project_audiobook_automatic_decision_value(
            "description",
            "description_fill",
            "replace_safe_plain_text:audiobook_description_replace",
            candidate,
            header_led,
        )
        == candidate
    )

    with pytest.raises(
        RichMetadataPreviewError, match="rich automatic projection is invalid"
    ):
        project_audiobook_automatic_decision_value(
            "description",
            "description_fill",
            "replace_safe_plain_text:audiobook_description_replace",
            candidate,
            "An existing description.",
        )


def test_series_add_effect_retains_bound_members_and_rejects_forged_fill():
    current = [{"name": "Existing Cycle", "sequence": "3"}]
    candidate = {
        "kind": "series",
        "value": [{"name": "Example Cycle", "sequence": "2"}],
    }
    expected = {"kind": "series", "value": [*current, *candidate["value"]]}
    assert (
        project_audiobook_automatic_decision_value(
            "series",
            "series",
            "add_qualified:audiobook_series_add",
            candidate,
            current,
        )
        == expected
    )
    with pytest.raises(RichMetadataPreviewError, match="operation is unqualified"):
        project_audiobook_automatic_decision_value(
            "series",
            "series",
            "add_qualified:audiobook_series_fill",
            candidate,
            current,
        )
    assert (
        identity_for_effect(
            "series", "series", "source_order", current, candidate["value"]
        )
        is None
    )


@pytest.mark.parametrize("empty", (False, True))
def test_asserted_asin_work_fields_do_not_require_matching_current_title_or_authors(
    empty,
):
    base = asserted_asin_report(provider_duration="58200.000")
    fields = tuple(
        TargetField(field.destination, TargetFieldState.MISSING)
        if empty
        and field.destination in {TargetDestination.TITLE, TargetDestination.AUTHORS}
        else TargetField(
            TargetDestination.TITLE, TargetFieldState.VALUE, "Wrong synthetic title"
        )
        if field.destination is TargetDestination.TITLE
        else TargetField(
            TargetDestination.AUTHORS, TargetFieldState.VALUE, ("Different Author",)
        )
        if field.destination is TargetDestination.AUTHORS
        else field
        for field in base.target.fields
    )
    report = MetadataReport.create(
        target=replace(base.target, fields=fields),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
    )
    proposal = evaluate_report(report)
    packet = ShadowReviewPacket.create(
        ReviewCase.create(proposal, report), proposal, report
    )
    restored = ShadowReviewPacket.from_json(packet.to_json(), report, proposal)
    decisions = {
        value.destination: value for value in decide_shadow_packet(restored).decisions
    }
    assert decisions["title"].recommendation == "recommend_candidate"
    assert decisions["authors"].recommendation == "recommend_candidate"


@pytest.mark.parametrize(
    "source,option,eligible",
    (
        ("2025-02-03", "full_date", True),
        ("2025-02-03", "year", True),
        ("2025", "full_date", True),
        ("2025-02", "full_date", True),
        ("2025-02-30", "full_date", False),
        ("2025-02-03T10:00:00Z", "full_date", False),
        (None, "full_date", False),
    ),
)
def test_audio_date_qualification_retains_supported_precision(source, option, eligible):
    identity = identity_for_effect(
        "publishedDate", "date_precision", option, None, source
    )
    assert identity == (
        f"date_precision:{option}:audiobook_publisheddate_fill" if eligible else None
    )


@pytest.mark.parametrize(
    "current,desired,operation",
    (
        ("en", "eng", "normalize"),
        ("en", "English", "normalize"),
        ("eng", "english", "normalize"),
        ("English", "ENGLISH", "normalize"),
        ("en-US", "english", "replace"),
        ("en-GB", "en", "replace"),
        ("en-Latn", "eng", "replace"),
        ("en-US", "en-GB", "replace"),
        ("fr", "english", "replace"),
        # Two names no language table recognizes are not one language.
        ("Elvish", "Dothraki", "replace"),
        # "French" names the class "fr" names (#1314).
        ("French", "fr", "normalize"),
    ),
)
def test_audio_language_operation_preserves_script_and_region(
    current, desired, operation
):
    assert (
        identity_for_effect(
            "language", "language_rendering", "display_name", current, desired
        )
        == "language_rendering:display_name:audiobook_language_" + operation
    )


@pytest.mark.parametrize(
    "name,sequence,operation",
    (
        ("EXAMPLE CYCLE", "2", "preserve"),
        ("Another Cycle", "2", "add"),
        ("Example Cycle", "3", "add"),
    ),
)
def test_audio_series_add_preserves_equivalent_existing_pair(name, sequence, operation):
    current = [{"name": "EXAMPLE CYCLE", "sequence": "2"}]
    candidate = {"kind": "series", "value": [{"name": name, "sequence": sequence}]}
    result = project_audiobook_automatic_decision_value(
        "series",
        "series",
        "add_qualified:audiobook_series_" + operation,
        candidate,
        current,
    )
    assert result["value"] == (
        current if operation == "preserve" else [*current, *candidate["value"]]
    )
    if sequence != "2":
        with pytest.raises(RichMetadataPreviewError, match="operation is unqualified"):
            project_audiobook_automatic_decision_value(
                "series",
                "series",
                "add_qualified:audiobook_series_preserve",
                candidate,
                current,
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


@pytest.mark.parametrize("destination", ("genres", "tags"))
@pytest.mark.parametrize("new_member", (False, True))
def test_audio_taxonomy_add_retains_equivalent_incumbent(destination, new_member):
    current = ["SCIENCE FICTION & FANTASY"]
    desired = ["Science Fiction & Fantasy", *(["Mystery"] if new_member else [])]
    operation = "add" if new_member else "preserve"
    result = project_audiobook_automatic_decision_value(
        destination,
        destination,
        "add:audiobook_" + destination + "_" + operation,
        {"kind": "list", "value": desired},
        current,
    )
    assert result == {
        "kind": "list",
        "value": [*current, *(["Mystery"] if new_member else [])],
    }


@pytest.mark.parametrize("field", ("series", "genres", "tags"))
@pytest.mark.parametrize("new_member", (False, True))
def test_audio_add_actual_preview_matches_effect_reconstruction(field, new_member):
    from mechanical_librarian.domain.metadata_policy import (
        DEFAULT_OPTIONS,
        OPTION_CATALOGUE,
        MetadataPolicyProfile,
        human_review_destinations,
        resolve_policy,
    )
    from mechanical_librarian.domain.metadata_report import TargetSeries
    from mechanical_librarian.domain.rich_metadata_preview import (
        compile_rich_metadata_preview,
    )

    report = corroborated_audiobook_report()
    destination = TargetDestination(field)
    current: tuple[TargetSeries, ...] | tuple[str, ...]
    if field == "series":
        current = (TargetSeries("READING ORDER", "2"),)
        if new_member:
            current = (TargetSeries("Another Cycle", "3"),)
    else:
        current = ("SCIENCE FICTION & FANTASY",)
        providers = []
        for provider in report.providers:
            candidates = []
            for candidate in provider.candidates:
                extra = tuple(
                    ProviderClaim.create(
                        provider=provider.provider,
                        candidate=candidate.identity,
                        kind=ClaimKind.GENRE if field == "genres" else ClaimKind.TAG,
                        value=value,
                        state=FieldState.VALID,
                        scope=ClaimScope.WORK,
                        applicability="not_applicable",
                        raw_order=20 + ordinal,
                    )
                    for ordinal, value in enumerate(
                        (
                            "Science Fiction & Fantasy",
                            *(["Mystery"] if new_member else []),
                        )
                    )
                )
                candidates.append(
                    replace(candidate, claims=(*candidate.claims, *extra))
                )
            providers.append(replace(provider, candidates=tuple(candidates)))
        report = MetadataReport.create(
            target=report.target,
            file=report.file,
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=tuple(providers),
            audio=report.audio,
        )
    target = replace(
        report.target,
        fields=tuple(
            TargetField(destination, TargetFieldState.VALUE, current)
            if item.destination is destination
            else item
            for item in report.target.fields
        ),
    )
    report = MetadataReport.create(
        target=target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        audio=report.audio,
    )
    options = dict(DEFAULT_OPTIONS)
    option = "add_qualified" if field == "series" else "add"
    options[field] = option
    policy = resolve_policy(
        MetadataPolicyProfile.create(
            "Example policy",
            options,
            {
                name: "unsupported" if name == "explicit" else "ask"
                for name in OPTION_CATALOGUE
            },
        ),
        report.target.library,
    )
    proposal = evaluate_report(
        report, policy.resolved_id, human_review_destinations(policy)
    )
    preview = next(
        item
        for item in compile_rich_metadata_preview(policy, report, proposal).fields
        if item.field == field
    )
    assert preview.outcome == ("projected" if new_member else "no_op")
    selected_candidate = next(
        item
        for result in proposal.results
        if result.destination is destination
        for item in result.alternatives
    )
    operation = "add" if new_member else "preserve"
    effect = project_audiobook_automatic_decision_value(
        field,
        field,
        option + ":audiobook_" + field + "_" + operation,
        selected_candidate.value.to_data(),
        current,
    )
    preview_value = preview.desired_value
    assert type(preview_value) is list or type(preview_value) is tuple
    assert effect["value"] == list(preview_value)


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
    from tests.unit.test_audiosilo_provider import _json, _provider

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


@pytest.mark.parametrize("malformed", (None, "authors", "narrators", "series"))
@pytest.mark.parametrize("populated", (False, True))
def test_audiosilo_complete_sets_survive_or_refuse_at_reopened_effect_boundary(
    tmp_path, malformed, populated
):
    from mechanical_librarian.adapters.persistence.field_effect_validation import (
        _automatic_decision_value,
    )
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.domain.automatic_decision import (
        AutomaticDecision,
        AutomaticSafetyState,
    )
    from mechanical_librarian.domain.metadata_policy import human_review_destinations
    from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
    from tests.unit.test_shadow_outcome_persistence import _audiobook_preview

    report = _audiosilo_consumer_report(malformed=malformed, populated=populated)
    path = tmp_path / "reports.sqlite"
    repository = open_repository(path)
    case_id, resolved = _audiobook_preview(
        repository,
        report,
        ("contributor_names", "series"),
        selected_options={
            "contributor_names": "canonical",
            "series": "replace_qualified",
        },
    )
    stored = repository.persist_shadow_outcome(case_id, 4)
    repository.close()
    repository = open_repository(path)
    outcome = ShadowOutcomeSet.from_json(stored)
    proposal = evaluate_report(
        report, resolved.resolved_id, human_review_destinations(resolved)
    )
    case = ReviewCase.create(proposal, report)
    decisions = [
        AutomaticDecision.from_json(value)
        for value in repository.get_review_case_decisions(case_id)
    ]
    for field in ("authors", "narrators", "series"):
        matching = [decision for decision in decisions if decision.destination == field]
        if field == "authors":
            # Valid competing complete sets stay manual; malformed provider authors
            # supply no competing set and cannot erase the explicit local author.
            if malformed == "authors" and not populated:
                assert len(matching) == 1
                assert _automatic_decision_value(
                    matching[0], case, report, proposal, outcome
                ) == {"kind": "list", "value": ["Synthetic Author"]}
            else:
                assert not matching
                author_outcome = next(
                    item for item in outcome.outcomes if item.destination == "authors"
                )
                assert author_outcome.disposition not in {"candidate", "keep_current"}
            continue
        if field == malformed or (malformed == "authors" and field != "series"):
            assert not matching
            continue
        assert len(matching) == 1, field
        value = _automatic_decision_value(matching[0], case, report, proposal, outcome)[
            "value"
        ]
        assert (
            value
            == {
                "authors": ["Synthetic Author", "Second Author"],
                "narrators": ["First Narrator", "Second Narrator"],
                "series": [
                    {"name": "First Cycle", "sequence": "2"},
                    {"name": "Shared Universe", "sequence": "7"},
                ],
            }[field]
        )
    assert repository.automatic_safety_state() == AutomaticSafetyState(False, None, ())
    assert repository.persist_shadow_outcome(case_id, 5) == stored
    repository.close()


@pytest.mark.parametrize(
    "variant", ("supported", "wrong_recording", "series_display", "malformed")
)
def test_recording_work_subtitle_reaches_manual_sql_case_only(tmp_path, variant):
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.metadata_report import (
        TargetSnapshot,
        audiobook_discovery_plan,
    )
    from mechanical_librarian.domain.automatic_decision import (
        AutomaticDecision,
        AutomaticSafetyState,
    )
    from mechanical_librarian.domain.metadata_policy import human_review_destinations
    from tests.unit.test_audnexus_provider import _json, _provider
    from tests.unit.test_shadow_outcome_persistence import _audiobook_preview

    base = _audiosilo_consumer_report(populated=False)
    target = TargetSnapshot(
        "audiobook", base.target.current_title, (), fields=base.target.fields
    )
    plan = audiobook_discovery_plan(target, base.local_claims)
    assert any(
        claim.basis == "embedded_tag"
        and claim.kind is ClaimKind.ASIN
        and any(claim.reference in lane.input_references for lane in plan.lanes)
        for claim in base.local_claims
    )
    assert plan is not None
    subtitle = {
        "supported": "A Synthetic Expedition",
        "wrong_recording": "A Synthetic Expedition",
        "series_display": "First Cycle, Book 2",
        "malformed": [],
    }[variant]
    raw = {
        "asin": "B000000001",
        "title": "Synthetic Expedition",
        "subtitle": subtitle,
        "authors": [{"name": "Synthetic Author"}],
        "narrators": [{"name": "First Narrator"}],
        "runtimeLengthMin": 100 if variant == "wrong_recording" else 970,
        "seriesPrimary": {"name": "First Cycle", "position": "2"},
    }
    observation = (
        _provider(
            lambda request: (
                _json({}, 404) if request.url.path.endswith("/chapters") else _json(raw)
            )
        )
        .observe(plan)
        .observation
    )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=(recorded_dispatch(observation),),
        audio=base.audio,
    )
    report = MetadataReport.from_json(report.to_json())
    path = tmp_path / "reports.sqlite"
    repository = open_repository(path)
    case_id, resolved = _audiobook_preview(
        repository,
        report,
        ("contributor_names",),
        selected_options={"title_layout": "preserve"},
    )
    proposal = evaluate_report(
        report, resolved.resolved_id, human_review_destinations(resolved)
    )
    result = next(
        value
        for value in proposal.results
        if value.destination is TargetDestination.SUBTITLE
    )
    assert bool(result.alternatives) is (variant == "supported")
    if variant == "supported":
        assert result.alternatives[0].value.value == "A Synthetic Expedition"
        assert result.alternatives[0].scope.value == "work"
    if variant == "wrong_recording":
        assert case_id is None
        assert not any(result.alternatives for result in proposal.results)
        repository.close()
        return
    stored = repository.persist_shadow_outcome(case_id, 4)
    repository.close()
    repository = open_repository(path)
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    subtitle_result = next(
        value["result"]
        for value in case.proposals
        if value["destination"] == "subtitle"
    )
    assert bool(subtitle_result["alternatives"]) is (variant == "supported")
    assert not any(
        AutomaticDecision.from_json(value).destination == "subtitle"
        for value in repository.get_review_case_decisions(case_id)
    )
    assert repository.automatic_safety_state() == AutomaticSafetyState(False, None, ())
    assert repository.persist_shadow_outcome(case_id, 5) == stored
    repository.close()


@pytest.mark.parametrize("runtime", (970, 100))
def test_audiosilo_single_series_fill_requires_actual_recording_admission(
    tmp_path, runtime
):
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.domain.automatic_decision import (
        AutomaticDecision,
        AutomaticSafetyState,
    )
    from tests.unit.test_shadow_outcome_persistence import _audiobook_preview

    report = _audiosilo_consumer_report(
        runtime=runtime, populated=False, multiple_series=False
    )
    repository = open_repository(tmp_path / "reports.sqlite")
    case_id, _ = _audiobook_preview(
        repository,
        report,
        ("contributor_names", "series"),
        selected_options={"contributor_names": "canonical", "series": "add_qualified"},
    )
    if runtime == 100:
        assert case_id is None
        assert not any(
            result.alternatives for result in evaluate_report(report).results
        )
        repository.close()
        return
    repository.persist_shadow_outcome(case_id, 4)
    decisions = [
        AutomaticDecision.from_json(value)
        for value in repository.get_review_case_decisions(case_id)
    ]
    for field in ("narrators", "series"):
        matching = [value for value in decisions if value.destination == field]
        assert bool(matching) is (field == "series" or runtime == 970)
        if matching:
            assert matching[0].policy_option.endswith("_fill")
    assert repository.automatic_safety_state() == AutomaticSafetyState(False, None, ())
    repository.close()


def test_target_only_incomplete_authors_do_not_gain_recording_authority():
    from mechanical_librarian.domain.proposal_set import (
        provider_candidate_represents_target_recording,
    )

    report = _audiosilo_consumer_report(populated=False, independent_asin=False)
    assert not any(
        provider_candidate_represents_target_recording(report, provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
    )
    proposal = evaluate_report(report)
    packet = ShadowReviewPacket.create(
        ReviewCase.create(proposal, report), proposal, report
    )
    assert not any(
        decision.recommendation == "recommend_candidate"
        for decision in decide_shadow_packet(packet).decisions
    )


@pytest.mark.parametrize("option", ("preserve", "canonical"))
def test_final_author_target_precedes_lookup_and_normalization_authority(
    tmp_path, option
):
    from contextlib import closing

    from mechanical_librarian.adapters.persistence.field_effect_validation import (
        _automatic_decision_value,
    )
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.metadata_report import (
        TargetSnapshot,
        audiobook_asin_feed_plan,
        audiobook_discovery_plan,
    )
    from mechanical_librarian.domain.automatic_decision import AutomaticDecision
    from mechanical_librarian.domain.metadata_policy import human_review_destinations
    from mechanical_librarian.domain.proposal_set import (
        provider_candidate_represents_target_work,
    )
    from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
    from tests.support.audiobook_reports import publish_audiobook_preview
    from tests.unit.test_audnexus_provider import _json, _provider

    base = _audiosilo_consumer_report(populated=False, independent_asin=False)
    from tests.support.audiobook_providers import audio_claim

    # Normalization requires a coherent complete set; competing-set refusal is
    # covered by the Audiosilo persistence matrix above.
    local_claims = base.local_claims + (
        audio_claim(ClaimKind.CREATOR, "Second Author", 5, role="author"),
    )
    target = replace(
        base.target,
        fields=tuple(
            TargetField(
                field.destination,
                TargetFieldState.VALUE,
                ("SYNTHETIC AUTHOR", "SECOND AUTHOR"),
            )
            if field.destination is TargetDestination.AUTHORS
            else field
            for field in base.target.fields
        ),
    )
    snapshot = TargetSnapshot(
        "audiobook", target.current_title, (), fields=target.fields
    )
    discovery = audiobook_discovery_plan(snapshot, local_claims, audio=base.audio)
    feed = audiobook_asin_feed_plan(snapshot, discovery, ())
    assert feed is not None
    raw = {
        "asin": "B000000001",
        "title": "Synthetic Expedition",
        "authors": [{"name": "Synthetic Author"}, {"name": "Second Author"}],
        "narrators": [{"name": "First Narrator"}],
        "runtimeLengthMin": 970,
        "language": "english",
        "subtitle": "A Synthetic Journey",
    }
    provider = _provider(
        lambda request: (
            _json({}, 404) if request.url.path.endswith("/chapters") else _json(raw)
        )
    )
    try:
        observed = recorded_dispatch(provider.observe(feed).observation)
    finally:
        provider._client.close()
    report = MetadataReport.create(
        target=target,
        file=base.file,
        local_claims=local_claims,
        local_reasons=base.local_reasons,
        providers=(observed,),
        audio=base.audio,
    )
    report = MetadataReport.from_json(report.to_json())
    assert all(
        claim.basis == "target_metadata"
        for claim in report.local_claims
        if claim.kind is ClaimKind.ASIN
    )
    assert len(observed.candidates) == 1
    assert provider_candidate_represents_target_work(
        report, observed, observed.candidates[0]
    )
    database = tmp_path / "normalization.sqlite"
    with closing(open_repository(database)) as repository:
        case_id, resolved = publish_audiobook_preview(
            repository,
            report,
            ("contributor_names",),
            selected_options={"contributor_names": option},
        )
        raw_outcome = repository.persist_shadow_outcome(case_id, 4)
        outcome = json.loads(raw_outcome)
        selected = next(
            member
            for member in outcome["outcomes"]
            if member["destination"] == "authors"
        )
        assert selected["disposition"] == "keep_current"
        assert set(selected["citation_ids"]) == {
            claim.reference
            for claim in (*observed.candidates[0].claims, *local_claims)
            if claim.kind in {ClaimKind.CREATOR, ClaimKind.CONTRIBUTOR}
        }
        documents = repository.get_review_case_decisions(case_id)
    with closing(open_repository(database)) as repository:
        assert repository.get_review_case_decisions(case_id) == documents
        decision = next(
            AutomaticDecision.from_json(document)
            for document in documents
            if json.loads(document)["destination"] == "authors"
        )
        assert decision.policy_option == f"{option}:audiobook_authors_preserve"
        proposal = evaluate_report(
            report, resolved.resolved_id, human_review_destinations(resolved)
        )
        case = ReviewCase.create(proposal, report)
        assert (
            _automatic_decision_value(
                decision,
                case,
                report,
                proposal,
                ShadowOutcomeSet.from_json(raw_outcome),
            )
            is None
        )


def test_a_recording_cover_with_only_preparation_reads_as_an_ebooks_does(
    tmp_path,
) -> None:
    """Cover preparation alone is no owner choice, on either medium (#1249).

    With a cover service bound and nothing prepared, a recording's cover has
    no keep or accept action, so it is neither an optional choice nor
    attention: it reads `unsupported`, as an ebook's identical cover does.
    """
    from contextlib import closing

    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase
    from tests.support.audiobook_reports import publish_audiobook_preview

    class _NothingPrepared:
        def project_for_review(self, *_: object) -> tuple[None, str]:
            return None, "inactive"

    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository, admitted_audiobook_report(), ("isbn_form",)
        )
        detail = InspectCurrentReviewCase(
            repository, cast(Any, _NothingPrepared())
        ).run(case_id)
    cover = next(f for f in detail["fields"] if f["destination"] == "cover")

    assert (cover["classification"], cover["needs_attention"], cover["editable"]) == (
        "unsupported",
        False,
        False,
    )


def _recording_outcomes(
    report: MetadataReport,
    automatic: tuple[str, ...],
    options: dict[str, str] | None = None,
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
    )
    return {value.destination: value for value in outcome.outcomes}


def _routing(outcome: ShadowFieldOutcome) -> tuple[str, str, str | None]:
    return outcome.policy_destination, outcome.disposition, outcome.policy_option


@pytest.mark.parametrize("category", ("title_layout", "subtitle"))
def test_a_subtitle_not_split_from_the_title_answers_to_its_own_policy(category):
    """The title is not split for this subtitle, so it follows Subtitle
    whichever control is Automatic (#2729)."""
    report = synthetic_audiobook_bibliographic_report(
        title="Synthetic Journey",
        source_title="Synthetic Journey",
        source_subtitle="A Voyage Beyond the Shore",
    )
    subtitle = _recording_outcomes(report, (category,))["subtitle"]
    assert subtitle.policy_category == "subtitle"


def test_an_unsupported_policy_leaves_a_rich_field_unsupported():
    explicit = _recording_outcomes(admitted_audiobook_report(), ())["explicit"]
    assert (explicit.policy_destination, explicit.disposition) == (
        "unsupported",
        "unsupported",
    )
    assert explicit.reason_code == "unsupported_destination"


_SERIES_STRIP: dict[str, Any] = {
    "title": "Saltmarsh: Saltmarsh Chronicles, Book 1",
    "source_title": "Saltmarsh",
    "source_subtitle": None,
}


@pytest.mark.parametrize(
    "current,desired,series_names,removed",
    (
        (
            "Saltmarsh: Saltmarsh Chronicles, Book 1",
            "Saltmarsh",
            (),
            "Saltmarsh Chronicles, Book 1",
        ),
        (
            "Saltmarsh - Saltmarsh Chronicles",
            "Saltmarsh",
            ("The Saltmarsh Chronicles",),
            "Saltmarsh Chronicles",
        ),
        ("Saltmarsh; Ember Saga 2", "Saltmarsh", ("Ember Saga",), "Ember Saga 2"),
        (
            "Tidewater Hollow (Lantern Cycle #1)",
            "Tidewater Hollow",
            (),
            "Lantern Cycle #1",
        ),
        ("Tidewater Hollow [Book 1]", "Tidewater Hollow", (), "Book 1"),
        ("Book 2: The Drowned Bell", "The Drowned Bell", (), "Book 2"),
        (
            "Saltmarsh Chronicles, Saltmarsh",
            "Saltmarsh",
            ("Saltmarsh Chronicles",),
            "Saltmarsh Chronicles",
        ),
        ("Saltmarsh - Saltmarsh Chronicles", "Saltmarsh", (), None),
        ("Title (Unabridged)", "Title", (), None),
        ("Synthetic Journey: A Tale of Courage", "Synthetic Journey", (), None),
        ("Saltmarsh Rising", "Saltmarsh", ("Saltmarsh",), None),
        ("Saltmarsh: Saltmarsh Chronicles, Book 1", "Saltmarsh Book 1", (), None),
        (
            "Saltmarsh: Saltmarsh Chronicles, Book 1",
            "Saltmarsh: Saltmarsh Chronicles, Book 1",
            (),
            None,
        ),
        (None, "Saltmarsh", (), None),
        ("Saltmarsh: Book 1", ["Saltmarsh"], (), None),
        # A blank side of a boundary is no strip, never an invalid title.
        ("[Saltmarsh]", "Saltmarsh", (), None),
        ("(Saltmarsh)", "Saltmarsh", (), None),
        (",Saltmarsh", "Saltmarsh", (), None),
        ("Saltmarsh;", "Other", (), None),
        # Removed text no title key reads is no strip, so callers can key it.
        ("Saltmarsh - \\Book 1", "Saltmarsh", (), None),
        # A leading enclosure is a boundary like a trailing one.
        ("(Book 1) Saltmarsh", "Saltmarsh", (), "Book 1"),
        # A strip on both sides of the kept title reads each removed side.
        (
            "Saltmarsh Chronicles, Book 1 - Saltmarsh (Unabridged)",
            "Saltmarsh",
            (),
            "Saltmarsh Chronicles, Book 1",
        ),
        (
            "Saltmarsh Chronicles, Book 1 - Saltmarsh (Unabridged)",
            "Saltmarsh",
            ("Saltmarsh Chronicles",),
            "Saltmarsh Chronicles, Book 1",
        ),
        (
            "Ember Chronicles, Book 1: Ember (Dramatized Adaptation)",
            "Ember",
            (),
            "Ember Chronicles, Book 1",
        ),
        (
            "Ember Chronicles, Book 1 - Ember - A Novel",
            "Ember",
            (),
            "Ember Chronicles, Book 1",
        ),
        (
            "A Novel: Saltmarsh (Unabridged)",
            "Saltmarsh",
            ("Saltmarsh Chronicles",),
            None,
        ),
        # A label nested in the removed text, or a case series named inside it.
        (
            "Saltmarsh: Saltmarsh Chronicles, Book 1 (Unabridged)",
            "Saltmarsh",
            (),
            "Saltmarsh Chronicles, Book 1 (Unabridged)",
        ),
        (
            "Saltmarsh (Saltmarsh Chronicles, Book 1) (Unabridged)",
            "Saltmarsh",
            (),
            "(Saltmarsh Chronicles, Book 1) (Unabridged)",
        ),
        (
            "Saltmarsh: Book 1 of the Saltmarsh Chronicles",
            "Saltmarsh",
            ("Saltmarsh Chronicles",),
            "Book 1 of the Saltmarsh Chronicles",
        ),
        (
            "Saltmarsh: A Novel (Unabridged)",
            "Saltmarsh",
            ("Saltmarsh Chronicles",),
            None,
        ),
        ("Saltmarsh (Unabridged)", "Saltmarsh", ("Saltmarsh Chronicles",), None),
        # An underscore then a space splits parts like a colon (#1616).
        (
            "Saltmarsh_ A Saltmarsh Chronicles Novel",
            "Saltmarsh",
            ("Saltmarsh Chronicles",),
            "A Saltmarsh Chronicles Novel",
        ),
        ("Saltmarsh_ A Saltmarsh Chronicles Novel", "Saltmarsh", (), None),
        (
            "Saltmarsh_ Saltmarsh Chronicles, Book 1",
            "Saltmarsh",
            (),
            "Saltmarsh Chronicles, Book 1",
        ),
        ("Saltmarsh_ Rising Tide", "Saltmarsh", ("Saltmarsh Chronicles",), None),
        # The library may hold a spaced dash as no-break or doubled spaces (#2670).
        ("Saltmarsh\u00a0-\u00a0Book 1", "Saltmarsh", (), "Book 1"),
        ("01  -  Saltmarsh", "Saltmarsh", (), "01"),
        ("Salt_marsh: Book 1", "Salt_marsh", (), "Book 1"),
        # A format character shows nothing, so it neither hides the title it
        # sits in nor stops the comparison early (#2515).
        ("Ti\u2060tle (Saga)", "Title", ("Saga",), "Saga"),
        ("Title (Saga)", "Ti\u2060tle", ("Saga",), "Saga"),
        ("\u200b" * 40 + "Title: Saga", "Title", ("Saga",), "Saga"),
    ),
)
def test_title_strip_series_label_reads_exactly_one_removed_segment(
    current, desired, series_names, removed
):
    assert title_strip_series_label(current, desired, series_names) == removed


@pytest.mark.parametrize("desired", ("Saltmarsh", "a"))
@pytest.mark.parametrize(
    "current", ("a:" * 256, "x()" * 170), ids=("separators", "enclosures")
)
def test_a_crafted_title_is_keyed_near_linearly_in_its_breaks(
    current, desired, monkeypatch
):
    keyed = {"count": 0}

    def counted(key: Any) -> Any:
        def wrapper(value: str) -> str:
            keyed["count"] += 1
            return cast(str, key(value))

        return wrapper

    for name in ("title_identity_key", "series_name_equivalence_key"):
        monkeypatch.setattr(proposal_set, name, counted(getattr(proposal_set, name)))
    breaks = len(proposal_set._TITLE_PART_BOUNDARY.findall(current))
    assert title_strip_series_label(current, desired, ("Ember Saga",)) is None
    # Keying every pair of breaks would cost about breaks * breaks / 2 keys.
    assert 0 < keyed["count"] <= 8 * breaks


def test_a_two_sided_series_losing_strip_is_asked(monkeypatch):
    report = synthetic_audiobook_bibliographic_report(
        title="Saltmarsh Chronicles, Book 1 - Saltmarsh (Unabridged)",
        source_title="Saltmarsh",
        source_subtitle=None,
    )
    title = _recording_outcomes(report, ("title_layout",))["title"]
    assert _routing(title) == ("ask", "manual", "title_and_subtitle")
    # Without the guard the same strip is the qualified automatic replacement.
    monkeypatch.setattr(shadow_outcome, "title_strip_series_label", lambda *_args: None)
    assert _routing(_recording_outcomes(report, ("title_layout",))["title"]) == (
        _REPLACED_TITLE
    )


@pytest.mark.parametrize(
    "title", ("[Saltmarsh]", "(Saltmarsh)"), ids=("brackets", "parentheses")
)
def test_a_wholly_enclosed_title_projects_as_at_the_base(title, monkeypatch):
    report = synthetic_audiobook_bibliographic_report(
        title=title, source_title="Saltmarsh", source_subtitle=None
    )
    routing = _routing(_recording_outcomes(report, ("title_layout",))["title"])
    monkeypatch.setattr(shadow_outcome, "title_strip_series_label", lambda *_args: None)
    assert routing == _routing(_recording_outcomes(report, ("title_layout",))["title"])
    assert routing[0] == "automatic"


@pytest.mark.parametrize(
    "variant,routing",
    (
        ("series_empty", ("ask", "manual", "title_and_subtitle")),
        (
            "series_populated",
            (
                "automatic",
                "candidate",
                "title_and_subtitle:audiobook_title_replace",
            ),
        ),
    ),
)
def test_a_title_strip_deleting_an_unpreserved_series_label_is_asked(
    variant, routing, monkeypatch
):
    report = synthetic_audiobook_bibliographic_report(
        **_SERIES_STRIP,
        target_series=(
            ("Saltmarsh Chronicles", "1") if variant == "series_populated" else None
        ),
    )
    title = _recording_outcomes(report, ("title_layout",))["title"]
    assert not title.combination_ids
    assert _routing(title) == routing
    # Without the guard the same strip is the qualified automatic replacement.
    monkeypatch.setattr(shadow_outcome, "title_strip_series_label", lambda *_args: None)
    assert _routing(_recording_outcomes(report, ("title_layout",))["title"]) == (
        "automatic",
        "candidate",
        "title_and_subtitle:audiobook_title_replace",
    )


_REPLACED_TITLE = (
    "automatic",
    "candidate",
    "title_and_subtitle:audiobook_title_replace",
)

_UNDERSCORE_STRIP: dict[str, Any] = {
    "title": "Saltmarsh_ A Saltmarsh Chronicles Novel",
    "source_title": "Saltmarsh",
    "source_subtitle": None,
}


@pytest.mark.parametrize(
    "variant,routing",
    (
        ("series_empty", ("ask", "manual", "title_and_subtitle")),
        ("series_populated", _REPLACED_TITLE),
        ("named_by_a_subtitle_label", ("ask", "manual", "title_and_subtitle")),
    ),
)
def test_an_underscore_strip_deleting_an_unpreserved_series_label_is_asked(
    variant, routing, monkeypatch
):
    """ "Title_ A <Series> Novel" loses its label after the underscore, read as a
    part like a colon; the series may be named only by a subtitle label (#1616)."""
    variants: dict[str, dict[str, Any]] = {
        "series_empty": {"source_series": ("Saltmarsh Chronicles", "1")},
        "series_populated": {
            "source_series": ("Saltmarsh Chronicles", "1"),
            "target_series": ("Saltmarsh Chronicles", "1"),
        },
        "named_by_a_subtitle_label": {
            "source_subtitle": "Saltmarsh Chronicles, Book 1"
        },
    }
    report = synthetic_audiobook_bibliographic_report(
        **{**_UNDERSCORE_STRIP, **variants[variant]}
    )
    automatic = ("title_layout", "subtitle")
    assert _routing(_recording_outcomes(report, automatic)["title"]) == routing
    # Without the guard the same strip is the qualified automatic replacement.
    monkeypatch.setattr(shadow_outcome, "title_strip_series_label", lambda *_args: None)
    assert _routing(_recording_outcomes(report, automatic)["title"]) == (
        _REPLACED_TITLE
    )


@pytest.mark.parametrize(
    "variant,routing",
    (
        ("series_not_elected", ("ask", "manual", "title_and_subtitle")),
        ("series_elected", _REPLACED_TITLE),
        ("series_populated", _REPLACED_TITLE),
    ),
)
def test_a_combined_title_strip_asks_unless_its_series_is_kept_or_elected(
    variant, routing, monkeypatch
):
    """A sourced series binds the title into a combination with it, the shape
    every real recording title replacement takes, and the guard reads it."""
    report = synthetic_audiobook_bibliographic_report(
        **_SERIES_STRIP,
        source_series=("Saltmarsh Chronicles", "1"),
        target_series=(
            ("Saltmarsh Chronicles", "1") if variant == "series_populated" else None
        ),
    )
    automatic = (
        ("title_layout", "series") if variant == "series_elected" else ("title_layout",)
    )
    outcomes = _recording_outcomes(report, automatic)
    title = outcomes["title"]
    assert title.combination_ids
    assert _routing(title) == routing
    if variant != "series_populated":
        series = outcomes["series"]
        assert series.combination_ids == title.combination_ids
        assert _routing(series) == (
            ("automatic", "candidate", "primary_narrative:audiobook_series_fill")
            if variant == "series_elected"
            else ("ask", "manual", "primary_narrative:audiobook_series_fill")
        )
    # Without the guard, as at the base, the unelected strip was Automatic.
    monkeypatch.setattr(shadow_outcome, "title_strip_series_label", lambda *_args: None)
    assert _routing(_recording_outcomes(report, automatic)["title"]) == (
        _REPLACED_TITLE
    )


@pytest.mark.parametrize(
    "variant",
    ("unabridged", "subtitle_without_label"),
)
def test_title_strips_that_delete_no_series_label_keep_their_authority(variant):
    variants: dict[str, dict[str, Any]] = {
        "unabridged": {
            "title": "Saltmarsh (Unabridged)",
            "source_title": "Saltmarsh",
            "source_subtitle": None,
        },
        "subtitle_without_label": {"source_subtitle": None},
    }
    report = synthetic_audiobook_bibliographic_report(**variants[variant])
    title = _recording_outcomes(report, ("title_layout",))["title"]
    assert _routing(title) == (
        "automatic",
        "candidate",
        "title_and_subtitle:audiobook_title_replace",
    )


@pytest.mark.parametrize("split", (False, True))
def test_a_paired_layout_carries_the_stripped_series_label_to_its_subtitle(split):
    """The title and subtitle pair moves the removed segment into the subtitle
    fill the same outcome set elects; without that fill the label is lost."""
    report = synthetic_audiobook_bibliographic_report(
        **{**_SERIES_STRIP, "source_subtitle": "Saltmarsh Chronicles, Book 1"}
    )
    outcomes = _recording_outcomes(
        report,
        ("title_layout", "subtitle"),
        {"title_layout": "title_and_subtitle", "subtitle": "corroborated_split"}
        if split
        else None,
    )
    title = outcomes["title"]
    assert title.combination_ids
    if split:
        assert _routing(outcomes["subtitle"]) == (
            "automatic",
            "candidate",
            "corroborated_split:audiobook_subtitle_fill",
        )
        assert outcomes["subtitle"].combination_ids == title.combination_ids
        assert _routing(title) == _REPLACED_TITLE
        assert audiobook_title_subtitle_bundle((title, outcomes["subtitle"]))
        # A subtitle split from another combination never joins the pair.
        other = ("bibliographic_combination_" + "0" * 64,)
        moved = {**outcomes["subtitle"]._identity_data(), "combination_ids": [*other]}
        elsewhere = replace(
            outcomes["subtitle"],
            outcome_id="shadow_outcome_" + shadow_outcome._digest(moved),
            combination_ids=other,
        )
        assert audiobook_title_subtitle_bundle((title, elsewhere)) is None
    else:
        assert _routing(title) == ("ask", "manual", "title_and_subtitle")


@pytest.mark.parametrize(
    "local,product,disjoint",
    (
        (("Rory Sample",), ("Jane Doe",), True),
        ((), ("Jane Doe",), False),
        (("Rory Sample",), (), False),
        (("Rory Sample", "Jane Doe"), ("Jane Doe",), False),
        (("Jane Doe",), ("Jane Doe", "Rory Sample"), False),
        (("Jane Doe",), ("Jane Doe",), False),
        (("Jane Q. Doe",), ("Jane Doe",), False),
        (("Ann O’Brien",), ("Ann O'Brien",), False),
        (("Wren Sample, Ivo Placeholder",), ("Wren Sample",), False),
        (("Wren Sample, Ivo Placeholder",), ("Ivo Placeholder", "Carl Cast"), False),
        (("Wren Sample, Ivo Placeholder",), ("Carl Cast",), True),
        (("Wren Sample",), ("Wren Sample & Ivo Placeholder",), False),
        # A shared surname alone names nobody both casts credit.
        (("John Doe",), ("Jane Doe",), True),
    ),
)
def test_narrator_cast_disjoint_needs_two_casts_sharing_nobody(
    local, product, disjoint
):
    assert narrator_cast_disjoint(local, product) is disjoint


@pytest.mark.parametrize(
    "local,product,asked",
    (
        (("Rory Sample",), ("Jane Doe",), True),
        ((), ("Jane Doe",), False),
        (("Rory Sample",), ("Jane Doe", "Rory Sample"), False),
        (("Jane Doe",), ("Jane Doe",), False),
        (("Jane Q. Doe",), ("Jane Doe",), False),
        (("Wren Sample, Ivo Placeholder",), ("Wren Sample",), False),
        (("Wren Sample, Ivo Placeholder",), ("Ivo Placeholder", "Carl Cast"), False),
        (("Wren Sample, Ivo Placeholder",), ("Carl Cast",), True),
        (("John Doe",), ("Jane Doe",), True),
    ),
)
def test_a_narrator_replacement_disjoint_from_the_files_own_cast_is_asked(
    local, product, asked, monkeypatch
):
    report = synthetic_audiobook_bibliographic_report(
        source_narrators=product,
        target_narrators=("Old Reader",),
        local_narrators=local,
    )
    automatic = (
        "automatic",
        "candidate",
        "canonical:audiobook_narrators_replace",
    )
    narrators = _recording_outcomes(
        report, ("contributor_names",), {"contributor_names": "canonical"}
    )["narrators"]
    assert _routing(narrators) == (
        ("ask", "manual", "canonical") if asked else automatic
    )
    monkeypatch.setattr(
        audiobook_decision_qualification,
        "narrator_cast_disjoint",
        lambda *_args: False,
    )
    assert (
        _routing(
            _recording_outcomes(
                report, ("contributor_names",), {"contributor_names": "canonical"}
            )["narrators"]
        )
        == automatic
    )


@pytest.mark.parametrize(
    "source,second,target,routing",
    (
        (
            ("A Writer", "B Writer"),
            None,
            ("B Writer", "A Writer"),
            ("automatic", "keep_current", "canonical:audiobook_authors_preserve"),
        ),
        (
            ("A Writer", "B Writer"),
            None,
            ("A Writer",),
            ("automatic", "candidate", "canonical:audiobook_authors_add"),
        ),
        # Two sources that each name the current authors in another order
        # both state the current order: one preservation, not a choice
        # between equal values (#2074).
        (
            ("A Writer", "B Writer", "C Writer"),
            ("C Writer", "A Writer", "B Writer"),
            ("B Writer", "A Writer", "C Writer"),
            ("automatic", "keep_current", "canonical:audiobook_authors_preserve"),
        ),
        (
            ("B Writer", "A Writer", "C Writer"),
            ("C Writer", "A Writer", "B Writer"),
            ("B Writer", "A Writer", "C Writer"),
            ("automatic", "keep_current", "canonical:audiobook_authors_preserve"),
        ),
    ),
    ids=("reorder", "author_added", "two_reorders", "in_order_and_reorder"),
)
def test_a_recordings_author_reorder_is_a_preservation_not_a_write(
    source, second, target, routing
):
    report = synthetic_audiobook_bibliographic_report(
        source_authors=source, second_source_authors=second, target_authors=target
    )
    authors = _recording_outcomes(
        report, ("contributor_names",), {"contributor_names": "canonical"}
    )["authors"]
    assert _routing(authors) == routing


_CONTRIBUTORS = {"contributor_names": "canonical"}


@pytest.mark.parametrize(
    "source,target,routing,kept",
    (
        (
            ("Sean Example",),
            ("Seán Example",),
            ("automatic", "keep_current", "canonical:audiobook_narrators_preserve"),
            ("Seán Example",),
        ),
        # A cast that also adds someone keeps its own spelling and is never
        # automatic, because it strips a current member's marks.
        (
            ("Sean Example", "New Reader"),
            ("Seán Example",),
            ("automatic", "abstention", "canonical:audiobook_narrators_replace"),
            ("Sean Example", "New Reader"),
        ),
        # A candidate that adds marks is still a replacement.
        (
            ("Seán Example",),
            ("Sean Example",),
            ("automatic", "candidate", "canonical:audiobook_narrators_replace"),
            ("Seán Example",),
        ),
    ),
    ids=("mark_strip", "membership_change", "adds_marks"),
)
def test_a_mark_stripped_narrator_keeps_the_incumbent_spelling(
    source, target, routing, kept
):
    report = synthetic_audiobook_bibliographic_report(
        source_narrators=source, target_narrators=target, local_narrators=()
    )
    narrators = _recording_outcomes(report, ("contributor_names",), _CONTRIBUTORS)[
        "narrators"
    ]
    assert _routing(narrators) == routing
    (result,) = (
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination.NARRATORS
    )
    assert [value.value.value for value in result.alternatives] == [kept]


def test_a_mark_stripped_recording_author_is_preserved():
    report = synthetic_audiobook_bibliographic_report(
        source_authors=("Zoe Sample",), target_authors=("Zoë Sample",)
    )
    authors = _recording_outcomes(report, ("contributor_names",), _CONTRIBUTORS)[
        "authors"
    ]
    assert _routing(authors) == (
        "automatic",
        "keep_current",
        "canonical:audiobook_authors_preserve",
    )


@pytest.mark.parametrize(
    "source,target",
    (
        (("Narrated by Example Reader",), ("Example Reader",)),
        (("Read by Example Reader", "Other Reader"), ()),
        (("Narrator: Example Reader",), ("Old Reader",)),
    ),
    ids=("replace", "fill", "label"),
)
def test_a_credit_prefixed_narrator_candidate_is_never_automatic(source, target):
    report = synthetic_audiobook_bibliographic_report(
        source_narrators=source, target_narrators=target
    )
    narrators = _recording_outcomes(report, ("contributor_names",), _CONTRIBUTORS)[
        "narrators"
    ]
    assert narrators.disposition == "abstention"
    assert narrators.reason_code == "candidate_credit_prefixed"
    assert not narrators.combination_ids
    # The candidate stays the provider's exact text for the owner to choose.
    (result,) = (
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination.NARRATORS
    )
    assert [value.value.value for value in result.alternatives] == [source]


def test_a_credit_prefixed_incumbent_is_still_cleaned_by_a_plain_cast():
    report = synthetic_audiobook_bibliographic_report(
        source_narrators=("Example Reader",),
        target_narrators=("Narrated by Example Reader",),
    )
    narrators = _recording_outcomes(report, ("contributor_names",), _CONTRIBUTORS)[
        "narrators"
    ]
    assert _routing(narrators) == (
        "automatic",
        "candidate",
        "canonical:audiobook_narrators_replace",
    )


_PROMOTIONAL: dict[str, dict[str, Any]] = {
    "promotional_candidate": {
        "source_title": "Synthetic Journey: Now a Major Motion Picture",
        "source_subtitle": None,
    },
    "promotional_incumbent": {
        "title": "Synthetic Journey: The Number One Bestseller",
        "source_title": "Synthetic Journey",
        "source_subtitle": None,
    },
}


@pytest.mark.parametrize(
    "variant,disposition",
    (("promotional_candidate", "abstention"), ("promotional_incumbent", "candidate")),
)
def test_a_promotional_title_candidate_is_never_automatic(variant, disposition):
    report = synthetic_audiobook_bibliographic_report(**_PROMOTIONAL[variant])
    title = _recording_outcomes(report, ("title_layout",))["title"]
    assert _routing(title) == (
        "automatic",
        disposition,
        "title_and_subtitle:audiobook_title_replace",
    )
    if disposition == "abstention":
        assert title.reason_code == "candidate_promotional_title"


@pytest.mark.parametrize(
    "source,target,local,reason",
    (
        (
            ("Sean Example", "New Reader"),
            ("Seán Example",),
            ("Rory Sample",),
            "insufficient_support",
        ),
        (
            ("Sean Example", "New Reader"),
            ("Seán Example",),
            ("Seán Example",),
            "candidate_strips_marks",
        ),
        (
            ("Sean Example", "New Reader"),
            ("Seán Example", "Old Reader"),
            ("Seán Example",),
            "insufficient_support",
        ),
    ),
    ids=("disjoint_local", "accented_local", "replaced_member"),
)
def test_a_mark_stripping_cast_change_is_never_written_automatically(
    source, target, local, reason
):
    report = synthetic_audiobook_bibliographic_report(
        source_narrators=source, target_narrators=target, local_narrators=local
    )
    narrators = _recording_outcomes(report, ("contributor_names",), _CONTRIBUTORS)[
        "narrators"
    ]
    assert narrators.disposition in {"abstention", "manual"}
    # A file tag that differs from the current cast is a proposed change of
    # its own and lacks support, so the support reason explains the refusal;
    # one equal to the current cast proposes nothing and leaves the accent rule.
    assert narrators.reason_code == reason
    (result,) = (
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination.NARRATORS
    )
    # The provider cast is offered as sourced, never respelled.
    assert source in [value.value.value for value in result.alternatives]


def test_a_pure_strip_beside_the_files_accented_tag_is_one_preservation():
    report = synthetic_audiobook_bibliographic_report(
        source_narrators=("Sean Example",),
        target_narrators=("Seán Example",),
        local_narrators=("Seán Example",),
    )
    narrators = _recording_outcomes(report, ("contributor_names",), _CONTRIBUTORS)[
        "narrators"
    ]
    assert _routing(narrators) == (
        "automatic",
        "keep_current",
        "canonical:audiobook_narrators_preserve",
    )
    (result,) = (
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination.NARRATORS
    )
    # The respelled provider cast and the file's own tag are one alternative.
    assert [value.value.value for value in result.alternatives] == [("Seán Example",)]
    assert len(result.alternatives[0].evidence_references) >= 2


@pytest.mark.parametrize("destination", ("narrators", "authors"))
def test_a_cast_repeating_a_member_in_two_spellings_is_never_written(destination):
    members = ("Sean Example", "Seán Example")
    report = (
        synthetic_audiobook_bibliographic_report(
            source_narrators=members, target_narrators=("Seán Example",)
        )
        if destination == "narrators"
        else synthetic_audiobook_bibliographic_report(
            source_authors=members, target_authors=("Seán Example",)
        )
    )
    outcome = _recording_outcomes(report, ("contributor_names",), _CONTRIBUTORS)[
        destination
    ]
    assert outcome.disposition in {"abstention", "manual"}
    assert outcome.reason_code == "candidate_strips_marks"
    (result,) = (
        value
        for value in evaluate_report(report).results
        if value.destination.value == destination
    )
    assert [value.value.value for value in result.alternatives] == [members]


@pytest.mark.parametrize(
    "variant,destination,automatic,message",
    (
        (
            {
                "source_narrators": ("Narrated by Example Reader",),
                "target_narrators": ("Example Reader",),
            },
            "narrators",
            "contributor_names",
            'The proposed value starts with a credit label such as "Narrated by", so '
            "it is never written for you.",
        ),
        (
            {
                "source_narrators": ("Sean Example", "New Reader"),
                "target_narrators": ("Seán Example",),
            },
            "narrators",
            "contributor_names",
            "The proposed value drops accents or other marks from the one you "
            "already have, so it is never written for you.",
        ),
        (
            {
                "source_narrators": ("Sean Example", "New Reader"),
                "target_narrators": ("Seán Example",),
                "local_narrators": ("Seán Example",),
            },
            "narrators",
            "contributor_names",
            "The proposed value drops accents or other marks from the one you "
            "already have, so it is never written for you.",
        ),
        (
            {
                "source_narrators": ("Sean Example", "New Reader"),
                "target_narrators": ("Seán Example",),
                "local_narrators": ("Rory Sample",),
            },
            "narrators",
            "contributor_names",
            "Not enough sources agree to choose a value for you.",
        ),
        (
            _PROMOTIONAL["promotional_candidate"],
            "title",
            "title_layout",
            'The proposed title carries an announcement such as "Now a Major '
            'Motion Picture", so it is never written for you.',
        ),
        # The current title holds both halves, so the subtitle is the other half
        # of a split the owner is asked about (#2766).
        (
            {
                "title": "Saltmarsh: Saltmarsh Chronicles, Book 3",
                "source_title": "Saltmarsh",
                "source_subtitle": "Saltmarsh Chronicles, Book 3",
            },
            "subtitle",
            "subtitle",
            "The proposed subtitle only repeats the series, so it is never "
            "written for you.",
        ),
    ),
    ids=(
        "credit_prefixed",
        "strips_marks",
        "strips_marks_beside_the_files_accented_tag",
        "insufficient_support_beside_an_unsupported_tag",
        "promotional_title",
        "series_restating_subtitle",
    ),
)
def test_a_degraded_candidate_tells_the_owner_why_it_was_withheld(
    tmp_path, variant, destination, automatic, message
):
    from contextlib import closing

    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase
    from tests.support.audiobook_reports import publish_audiobook_preview

    with closing(open_repository(tmp_path / "degraded.sqlite3")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository,
            synthetic_audiobook_bibliographic_report(**variant),
            (automatic,),
            selected_options=_CONTRIBUTORS
            if automatic == "contributor_names"
            else None,
        )
        repository.persist_shadow_outcome(case_id, 4)
        field = next(
            value
            for value in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if value["destination"] == destination
        )
    assert field["automatic_decision"] is None
    assert field["automatic_withheld_reason"] == message
    if destination == "subtitle":
        # The withheld subtitle stays an optional choice, offered unchanged,
        # as a withheld marketing subtitle does (#1317, #1616).
        assert field["proposed_values"] == [
            {"kind": "text", "value": variant["source_subtitle"]}
        ]
        assert "accept" in field["decision_actions"]
        assert not field["needs_attention"]
    else:
        assert field["needs_attention"]


def _confirmed_promotional_title_report():
    from tests.support.proposal_evidence import _claim, _fields, _provider, _report

    title = "Synthetic Journey: Now a Major Motion Picture"
    source = _provider(
        "catalogue",
        "edition-1",
        (
            _claim(
                "catalogue", "edition-1", ClaimKind.TITLE, title, scope=ClaimScope.WORK
            ),
            _claim(
                "catalogue",
                "edition-1",
                ClaimKind.SUBTITLE,
                "A Novel",
                scope=ClaimScope.EDITION,
                applicability="ebook",
                order=1,
            ),
        ),
    )
    return _report(
        fields=_fields(
            title,
            subtitle=TargetField(TargetDestination.SUBTITLE, TargetFieldState.MISSING),
        ),
        providers=(source,),
    )


@pytest.mark.parametrize(
    "report,destination,automatic,message",
    (
        (
            _confirmed_promotional_title_report,
            "title",
            "title_layout",
            'The current title carries an announcement such as "Now a Major '
            'Motion Picture", so it is never confirmed for you.',
        ),
        (
            lambda: synthetic_audiobook_bibliographic_report(
                source_narrators=("Narrated by Example Reader",),
                target_narrators=("Narrated by Example Reader",),
            ),
            "narrators",
            "contributor_names",
            'The current value starts with a credit label such as "Narrated by", so '
            "it is never confirmed for you.",
        ),
    ),
    ids=("promotional_title", "credit_prefixed_cast"),
)
def test_a_confirmed_degraded_incumbent_is_explained_as_the_current_value(
    tmp_path, report, destination, automatic, message
):
    from contextlib import closing

    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase
    from tests.support.audiobook_reports import publish_audiobook_preview

    with closing(open_repository(tmp_path / "incumbent.sqlite3")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository,
            report(),
            (automatic,),
            selected_options=_CONTRIBUTORS
            if automatic == "contributor_names"
            else None,
        )
        repository.persist_shadow_outcome(case_id, 4)
        field = next(
            value
            for value in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if value["destination"] == destination
        )
    # Nothing is proposed, so the sentence speaks of the value itself and the
    # field neither confirms it automatically nor queues an empty choice.
    assert field["automatic_decision"] is None
    assert field["automatic_withheld_reason"] == message
    assert field["proposed_values"] == []
    assert field["decision_actions"] == []
    assert not field["needs_attention"]
