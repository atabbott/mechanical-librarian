"""A retained answer that only some book matching levels admit."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from mechanical_librarian.application.metadata_report import provider_observation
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
    TargetDestination,
    TargetFacts,
)
from tests.unit import test_identity_refused_retention as retained

SYNOPSIS = "A synopsis of the example book."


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
