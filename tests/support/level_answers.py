"""A retained answer that only some book matching levels admit."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from mechanical_librarian.application.metadata_report import (
    ProviderLaneResult,
    TargetSnapshot,
    audiobook_discovery_plan,
    metadata_discovery_plan,
    provider_observation,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    DateEvent,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
)
from tests.support import audiobook_reports
from tests.support import refused_identities as retained

SYNOPSIS = "A synopsis of the example book."
SECOND_AUTHOR = "Bea Example"


def _claim(identity: str, kind: ClaimKind, value: str, **kwargs: Any) -> ProviderClaim:
    return ProviderClaim.create(
        provider=kwargs.pop("provider", retained.PROVIDER),
        candidate=identity,
        kind=kind,
        value=value,
        state=FieldState.VALID,
        scope=kwargs.pop("scope", ClaimScope.WORK),
        date_event=kwargs.pop(
            "date_event",
            DateEvent.MANIFESTATION_PUBLICATION
            if kind is ClaimKind.PUBLICATION_DATE
            else None,
        ),
        applicability=kwargs.pop("applicability", "not_applicable"),
        raw_order=kwargs.pop("raw_order"),
        **kwargs,
    )


def _refused(*claims: ProviderClaim, identity: str = "refused-1") -> ProviderCandidate:
    """A retained refused answer the level admits: the same title, the
    author's initials respelled, so only the fold matches."""
    base = retained._candidate(identity)
    return replace(base, claims=(*base.claims, *claims))


def _synopsis(identity: str = "refused-1") -> ProviderClaim:
    return _claim(identity, ClaimKind.DESCRIPTION, SYNOPSIS, raw_order=2)


def _report(
    *refused: ProviderCandidate,
    content: str = "a",
    actionable: bool = True,
    authors: tuple[str, ...] = (retained.AUTHOR,),
) -> MetadataReport:
    """An ebook whose title the opening matter disputes, so the case exists,
    and whose only provider answer was refused and kept for the level.
    `authors` are the item's stored authors."""
    opening = LocalClaim.create(
        kind=ClaimKind.TITLE,
        observed="Example Book",
        canonical="Example Book",
        excerpt="Example Book",
        applicability="not_applicable",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.WORK,
    )
    report = MetadataReport.create(
        target=TargetFacts(
            "primary",
            "ebooks",
            "item-1",
            tuple(
                replace(field, value=authors)
                if field.destination is TargetDestination.AUTHORS
                else field
                for field in retained._fields()
            ),
        ),
        file=FileFacts(0, content * 64, "b" * 64),
        local_claims=(
            *retained._plan().local_claims,
            *((opening,) if actionable else ()),
        ),
        local_reasons=("opening_matter_title",),
        providers=(
            provider_observation(
                retained.PROVIDER,
                (retained._refused_lane(*refused),),
                authority=retained.PROVIDER,
            ),
        ),
    )
    return MetadataReport.from_json(report.to_json())


def _policy(report: MetadataReport) -> Any:
    return resolve_policy(MetadataPolicyProfile.builtin(), report.target.library)


def with_coauthored_refusal(
    report: MetadataReport,
    second_author: str = SECOND_AUTHOR,
) -> MetadataReport:
    """The report beside an answer refused for naming a second author.

    Only `title_and_creator` admits it, by the closed creator comparison."""
    title = report.target.current_title
    assert title is not None
    (author,) = (
        name
        for field in report.target.fields
        if field.destination is TargetDestination.AUTHORS and type(field.value) is tuple
        for name in field.value
    )
    snapshot = TargetSnapshot(
        "ebook" if report.audio is None else "audiobook",
        title,
        (),
        fields=report.target.fields,
    )
    plan = (
        metadata_discovery_plan(snapshot, report.local_claims)
        if report.audio is None
        else audiobook_discovery_plan(snapshot, report.local_claims, audio=report.audio)
    )
    lane = next(value for value in plan.lanes if value.kind is ProviderQueryKind.WORK)
    source, identity = "hardcover", "coauthored-1"
    base = retained._candidate(
        identity, title=title, author=str(author), provider=source
    )
    refused = replace(
        base,
        claims=(
            *base.claims,
            _claim(
                identity,
                ClaimKind.CREATOR,
                second_author,
                provider=source,
                role="author",
                raw_order=2,
            ),
            _claim(
                identity,
                ClaimKind.DESCRIPTION,
                SYNOPSIS,
                provider=source,
                raw_order=3,
            ),
        ),
    )
    observation = provider_observation(
        source,
        (
            ProviderLaneResult(
                lane, ProviderStatus.NO_MATCH, identity_refused_candidates=(refused,)
            ),
        ),
        authority=source,
    )
    if report.audio is not None:
        observation = audiobook_reports.recorded_dispatch(observation)
    created = MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=tuple(
            sorted((*report.providers, observation), key=lambda value: value.provider)
        ),
        audio=report.audio,
    )
    return MetadataReport.from_json(created.to_json())
