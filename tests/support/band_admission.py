"""A recording the band-first title production admitted (#1300, ADR-0067).

Shared by the read-model, web and browser tests of why a recording review
case's recording was accepted. Every title, name and identifier is synthetic.
"""

from __future__ import annotations

from typing import Any

from mechanical_librarian.application.metadata_report import (
    MetadataLookup,
    qualify_provider_observation,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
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
    TargetSeries,
    WorkDispatchLineage,
    default_target_fields,
)
from mechanical_librarian.domain.work_identity import (
    WorkTitleTransformationFamily,
    work_query_ladder,
)
from tests.support.audiobook_reports import audiobook_candidate
from tests.support.metadata_report_doubles import single_track_audio_facts

AUTHOR = "Corin Halloway"
DECORATED = "Plain Work (Example Saga)"
INVERTED = "Example Saga Book 3 - Plain Work"


def band_claims(title: str, seconds: str) -> tuple[LocalClaim, ...]:
    return tuple(
        LocalClaim.create(
            kind=kind,
            observed=value,
            canonical=value,
            excerpt=value,
            applicability="not_applicable",
            basis="embedded_tag",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            occurrence=occurrence,
        )
        for occurrence, (kind, value) in enumerate(
            ((ClaimKind.TITLE, title), (ClaimKind.DURATION, seconds)), 1
        )
    )


def band_report(
    title: str = DECORATED,
    *,
    family: WorkTitleTransformationFamily = (
        WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME
    ),
    series: tuple[str, str] = ("Example Saga", "1"),
    local_seconds: str = "58244.201",
    target_series: tuple[TargetSeries, ...] = (),
    exact_beside: bool = False,
) -> MetadataReport:
    """One recording the band-first title production admitted (ADR-0067).

    `exact_beside` puts a second source first in report order, whose own
    product its exact title admitted at another running time.
    """
    claims = band_claims(title, local_seconds)
    audio = single_track_audio_facts("b" * 64)
    ladder = work_query_ladder(title, (AUTHOR,), audiobook=True)
    rung = next(query for query in ladder if query.transformations == (family,))

    def observe(
        provider: str, authority: str, query: Any, candidate: Any
    ) -> ProviderObservation:
        return qualify_provider_observation(
            ProviderObservation(
                provider,
                ProviderStatus.CANDIDATES,
                (),
                (candidate,),
                ProviderQueryKind.WORK,
                authority,
                dispatch_lineage=WorkDispatchLineage.from_query(query),
            ),
            MetadataLookup(
                ProviderQueryKind.WORK, claims, title, (AUTHOR,), audio=audio
            ),
        )

    observations = (
        observe(
            "catalogue",
            "audible_catalog",
            rung,
            audiobook_candidate(claims, title="Plain Work", series=series),
        ),
        *(
            (
                observe(
                    "atlas",
                    "audnexus",
                    ladder[0],
                    audiobook_candidate(
                        claims,
                        provider="atlas",
                        identity="audnexus-book-B0EXACT001",
                        asin="B0EXACT001",
                        duration="58260.000",
                        title=title,
                    ),
                ),
            )
            if exact_beside
            else ()
        ),
    )
    replaced = {
        TargetDestination.AUTHORS: TargetField(
            TargetDestination.AUTHORS, TargetFieldState.VALUE, (AUTHOR,)
        ),
        **(
            {
                TargetDestination.SERIES: TargetField(
                    TargetDestination.SERIES, TargetFieldState.VALUE, target_series
                )
            }
            if target_series
            else {}
        ),
    }
    fields = tuple(
        replaced.get(field.destination, field) for field in default_target_fields(title)
    )
    return MetadataReport.from_json(
        MetadataReport.create(
            target=TargetFacts("primary", "audio", "item-1", fields),
            file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
            local_claims=claims,
            local_reasons=("embedded_tag_duration",),
            providers=tuple(sorted(observations, key=lambda value: value.provider)),
            audio=audio,
        ).to_json()
    )
