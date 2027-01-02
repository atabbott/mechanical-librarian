"""Invented books whose titles carry series labels, and what Automatic decides
for their title and series on one read and on the next (#3087, #3097, #3099)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
    TargetFacts,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from tests.support.audiobook_reports import synthetic_audiobook_bibliographic_report
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.proposal_evidence import _claim

Series = tuple[str, str | None]


@dataclass(frozen=True)
class Decided:
    """What Automatic does with one field."""

    disposition: str
    reason: str
    value: object

    @property
    def writes(self) -> bool:
        return self.disposition == "candidate"


def ebook(
    current: str,
    *titles: str,
    series: tuple[tuple[Series, ...], ...] = (),
    held: tuple[Series, ...] = (),
) -> MetadataReport:
    """An ebook whose file and library give `current`. Each source states one of
    `titles` and the series at the same place in `series`."""
    report = isbn_title_report(
        current=current,
        titles=titles,
        target_series=tuple(TargetSeries(*value) for value in held),
    )
    providers = []
    for index, provider in enumerate(report.providers):
        candidate = provider.candidates[0]
        claims = tuple(
            _claim(
                provider.provider,
                candidate.identity,
                kind,
                value,
                scope=ClaimScope.WORK,
                order=20 + order,
            )
            for order, (name, number) in enumerate(
                series[index] if index < len(series) else ()
            )
            for kind, value in (
                (ClaimKind.SERIES, name),
                (ClaimKind.SERIES_SEQUENCE, number),
            )
            if value is not None
        )
        providers.append(
            replace(
                provider,
                candidates=(replace(candidate, claims=candidate.claims + claims),),
            )
        )
    return _report(report, providers=tuple(providers))


def audiobook(
    current: str,
    title: str,
    *,
    series: tuple[str, str] | None = None,
    held: Series | None = None,
) -> MetadataReport:
    """An audiobook titled `current` whose sources state `title` and `series`."""
    return synthetic_audiobook_bibliographic_report(
        title=current,
        source_title=title,
        source_subtitle=None,
        source_series=series,
        target_series=held,
    )


def read_again(report: MetadataReport, **values: object) -> MetadataReport:
    """The same book once the library holds these field values; its file and the
    sources are as they were."""
    target = report.target
    fields = tuple(
        TargetField(field.destination, TargetFieldState.VALUE, values[name])  # type: ignore[arg-type]  # reason: the caller names a field and gives that field's value.
        if (name := field.destination.value) in values
        else field
        for field in target.fields
    )
    return _report(
        report,
        target=TargetFacts(target.connection, target.library, target.item, fields),
    )


def decided(report: MetadataReport) -> Mapping[str, Decided]:
    """Title and series under Automatic, as one read decides them."""
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    destinations |= {"title_layout": "automatic", "series": "automatic"}
    policy = resolve_policy(
        MetadataPolicyProfile.create(
            "Title and series", dict(DEFAULT_OPTIONS), destinations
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
        media_kind="ebook" if report.audio is None else "audiobook",
        genre_list=starter_genre_list(),
    )
    offered = {
        alternative.alternative_id: alternative.value.value
        for result in proposal.results
        for alternative in result.alternatives
    }
    return {
        value.destination: Decided(
            value.disposition,
            value.reason_code,
            offered.get(value.candidate_id) if value.candidate_id else None,
        )
        for value in outcome.outcomes
        if value.destination in {"title", "series"}
    }


def _report(report: MetadataReport, **changes: object) -> MetadataReport:
    facts = {
        "target": report.target,
        "providers": report.providers,
        "audio": report.audio,
    } | changes
    return MetadataReport.create(
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        **facts,  # type: ignore[arg-type]  # reason: each name keeps the type the report gives it.
    )
