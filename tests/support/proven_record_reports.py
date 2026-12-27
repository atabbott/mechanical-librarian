"""Reports for the one-proven-record rule (#1311).

An ebook whose ISBN lane proves one record and an audiobook whose recording
is admitted, each with any other records beside it that no lane reached.
`test_proven_record` and the empty-field fill replay's tests build their
reports with these; the names are unchanged from when they lived in the
former, so moving them touched no test body.
"""

from __future__ import annotations

from dataclasses import replace

from mechanical_librarian.application.metadata_report import (
    ProviderLaneResult,
    TargetSnapshot,
    metadata_discovery_plan,
    provider_observation,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    LocalClaim,
    MetadataReport,
    OwnerLinkFacts,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderLaneDispatch,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    TargetSeries,
    lane_dispatch_outcome,
)
from tests.support.audiobook_reports import synthetic_audiobook_product_lookup_report
from tests.support.owner_links import (
    LINKED_AUTHOR,
    LINKED_TITLE,
    WORK_LINK,
    link_lane,
    linked_candidate,
)
from tests.support.proposal_evidence import _claim, _fields, _local_isbn, _report

_TITLE = "Real Tigers"
_AUTHOR = "Mick Herron"
_DESCRIPTION = (
    "A kidnapping draws a team of failed spies into a plot that reaches far "
    "above them, and only their own stubbornness keeps them alive."
)
_SERIES = ("Slough House", "3")
_GENRES = ("Mystery", "Thriller")


# ---------------------------------------------------------------- builders


def _claims(
    provider: str,
    identity: str,
    *,
    title: str = _TITLE,
    author: str = _AUTHOR,
    series: tuple[str, str | None] | None = _SERIES,
    description: str = _DESCRIPTION,
    genres: tuple[str, ...] = _GENRES,
    isbn: bool = True,
    language: str | None = None,
    subtitle: str | None = None,
    role: str | None = None,
) -> tuple[ProviderClaim, ...]:
    claims = [
        _claim(provider, identity, ClaimKind.TITLE, title, scope=ClaimScope.WORK),
        _claim(
            provider,
            identity,
            ClaimKind.CREATOR,
            author,
            scope=ClaimScope.WORK,
            role="author",
            order=1,
        ),
        _claim(
            provider,
            identity,
            ClaimKind.DESCRIPTION,
            description,
            scope=ClaimScope.WORK,
            order=2,
        ),
    ]
    if isbn:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.ISBN,
                "9780306406157",
                scope=ClaimScope.EDITION,
                applicability="ebook",
                order=3,
            )
        )
    for index, genre in enumerate(genres):
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.GENRE,
                genre,
                scope=ClaimScope.WORK,
                order=10 + index,
            )
        )
    if series is not None:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.SERIES,
                series[0],
                scope=ClaimScope.WORK,
                order=20,
            )
        )
        if series[1] is not None:
            claims.append(
                _claim(
                    provider,
                    identity,
                    ClaimKind.SERIES_SEQUENCE,
                    series[1],
                    scope=ClaimScope.WORK,
                    order=21,
                )
            )
    if language is not None:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.LANGUAGE,
                language,
                scope=ClaimScope.EDITION,
                order=30,
            )
        )
    if subtitle is not None:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.SUBTITLE,
                subtitle,
                scope=ClaimScope.WORK,
                order=31,
            )
        )
    if role is not None:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.CONTRIBUTOR,
                "Other Person",
                scope=ClaimScope.WORK,
                role=role,
                order=32,
            )
        )
    return tuple(claims)


def _candidate(
    provider: str,
    identity: str = "edition-1",
    *,
    evidence: tuple[ProviderEvidence, ...] = (),
    **claims: object,
) -> ProviderCandidate:
    return ProviderCandidate(
        identity,
        f"{provider}-work",
        _claims(provider, identity, **claims),  # type: ignore[arg-type]
        evidence,
    )


def _local_language(value: str) -> LocalClaim:
    return LocalClaim.create(
        kind=ClaimKind.LANGUAGE,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability="not_applicable",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.EDITION,
        basis="opening_matter",
    )


def _ebook(
    proven: ProviderCandidate | None,
    *others: ProviderCandidate,
    title: str = _TITLE,
    subtitle: str | None = None,
    authors: tuple[str, ...] = (_AUTHOR,),
    language: str | None = None,
    populated: bool = False,
    failed_lookup: bool = False,
    empty: TargetFieldState = TargetFieldState.MISSING,
) -> MetadataReport:
    """An ebook whose ISBN lane proves `proven`; each other record has no lane."""
    held = TargetFieldState.VALUE if populated else empty
    fields = _fields(
        title,
        subtitle=TargetField(TargetDestination.SUBTITLE, TargetFieldState.MISSING)
        if subtitle is None
        else TargetField(TargetDestination.SUBTITLE, TargetFieldState.VALUE, subtitle),
        authors=TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, authors),
        description=TargetField(
            TargetDestination.DESCRIPTION, held, "Kept." if populated else None
        ),
        series=TargetField(
            TargetDestination.SERIES,
            held,
            (TargetSeries("Kept", "1"),) if populated else None,
        ),
        genres=TargetField(
            TargetDestination.GENRES, held, ("Kept",) if populated else None
        ),
        tags=TargetField(TargetDestination.TAGS, TargetFieldState.MISSING),
    )
    local = (
        _local_isbn("0306406152", "valid_isbn_10"),
        _local_isbn("9780306406157", "valid_isbn_13"),
        *(() if language is None else (_local_language(language),)),
    )
    lane = metadata_discovery_plan(
        TargetSnapshot("ebook", title, (), fields=fields), local[:2]
    ).lanes[0]
    providers: list[ProviderObservation] = []
    if proven is not None:
        observation = provider_observation(
            "catalogue",
            (ProviderLaneResult(lane, ProviderStatus.CANDIDATES, (proven,)),),
            authority="hardcover",
        )
        if failed_lookup:
            first = observation.lanes[0]
            failed = ProviderLaneObservation(
                "lane_" + "b" * 64,
                first.kind,
                ProviderStatus.UNAVAILABLE,
                first.input_references,
                first.matched_family,
            )
            observation = replace(
                observation,
                query_kind=ProviderQueryKind.DISCOVERY,
                lanes=tuple(sorted((first, failed), key=lambda value: value.identity)),
            )
        providers.append(observation)
    for index, other in enumerate(others):
        providers.append(
            ProviderObservation(
                f"other-{index}",
                ProviderStatus.CANDIDATES,
                candidates=(other,),
                authority="inventaire",
            )
        )
    return _report(
        title=title, fields=fields, local_claims=local, providers=tuple(providers)
    )


def _audio_product(**overrides: object) -> dict[str, object]:
    product: dict[str, object] = {
        "asin": "B000000001",
        "runtimeLengthMin": 970,
        "title": "Synthetic Journey",
        "authors": [{"name": "Example Author"}],
        "summary": _DESCRIPTION,
        "genres": [{"type": "genre", "name": name} for name in _GENRES],
        "seriesPrimary": {"name": _SERIES[0], "position": _SERIES[1]},
    }
    product.update(overrides)
    return product


def _audiobook(
    *others: ProviderCandidate,
    target_title: str = "Synthetic Journey",
    product: dict[str, object] | None = None,
    populated: bool = False,
    language: str | None = None,
    failed_lookup: bool = False,
) -> MetadataReport:
    """A recording-admitted audiobook; each other record has no lane.

    ``language`` is the book's own local language claim; ``failed_lookup``
    adds a failed retry of the Audnexus ASIN lane that found the product.
    """
    base = synthetic_audiobook_product_lookup_report(
        (product or _audio_product(),),
        recording_runtime="58200.000",
        target_title=target_title,
    )
    held: dict[TargetDestination, str | tuple[str, ...] | tuple[TargetSeries, ...]] = {
        TargetDestination.SERIES: (TargetSeries("Kept", "1"),),
        TargetDestination.GENRES: ("Kept",),
        TargetDestination.DESCRIPTION: "Kept as it is.",
    }
    fields = tuple(
        (
            TargetField(
                field.destination, TargetFieldState.VALUE, held[field.destination]
            )
            if populated
            else TargetField(field.destination, TargetFieldState.MISSING)
        )
        if field.destination in held
        else field
        for field in base.target.fields
    )
    extra = tuple(
        ProviderObservation(
            f"other-{index}",
            ProviderStatus.CANDIDATES,
            candidates=(other,),
            authority="inventaire",
        )
        for index, other in enumerate(others)
    )
    providers = list(base.providers)
    if failed_lookup:
        index = next(
            index
            for index, value in enumerate(providers)
            if value.provider == "audnexus"
        )
        first = providers[index].lanes[0]
        failed = replace(
            first,
            identity="lane_" + "b" * 64,
            status=ProviderStatus.UNAVAILABLE,
            candidates=(),
            dispatch=None,
        )
        outcome = lane_dispatch_outcome(failed, starved=False)
        assert outcome is not None
        failed = replace(failed, dispatch=ProviderLaneDispatch(outcome))
        providers[index] = replace(
            providers[index],
            query_kind=ProviderQueryKind.DISCOVERY,
            lanes=tuple(sorted((first, failed), key=lambda value: value.identity)),
        )
    return MetadataReport.create(
        target=TargetFacts(
            base.target.connection, base.target.library, base.target.item, fields
        ),
        file=base.file,
        local_claims=(
            *base.local_claims,
            *(() if language is None else (_local_language(language),)),
        ),
        local_reasons=base.local_reasons,
        providers=tuple(sorted((*providers, *extra), key=lambda value: value.provider)),
        audio=base.audio,
    )


def _audio_record(provider: str = "inventaire", **claims: object) -> ProviderCandidate:
    values: dict[str, object] = {
        "title": "Synthetic Journey",
        "author": "Example Author",
        "isbn": False,
    }
    values.update(claims)
    return _candidate(provider, **values)  # type: ignore[arg-type]


def _linked(*others: ProviderCandidate) -> MetadataReport:
    """A work link whose anchor, not the book's own title, a record matches.

    The catalogue record names the linked book, so only the anchor proves it
    (`owner_link_anchor`); the link lane's own record is `owner_link`.
    """
    base = _ebook(
        _candidate("catalogue", title=LINKED_TITLE, author=LINKED_AUTHOR),
        *others,
        title="Wrong Local Title",
    )
    kept = linked_candidate(
        "open_library", "open-library-edition-1", "open-library-work-OL1W"
    )
    link = ProviderObservation(
        "open_library",
        ProviderStatus.CANDIDATES,
        (),
        (kept,),
        ProviderQueryKind.LINK,
        authority="open_library",
        lanes=(
            link_lane(
                "open_library",
                WORK_LINK.identity,
                kept,
                status=ProviderStatus.CANDIDATES,
            ),
        ),
    )
    return MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=tuple(
            sorted((*base.providers, link), key=lambda value: value.provider)
        ),
        owner_link=OwnerLinkFacts(
            "ebook",
            "work",
            "open_library",
            WORK_LINK.identity,
            "admitted",
            anchor=(LINKED_TITLE, (LINKED_AUTHOR,)),
        ),
    )


_AGREEING_BESIDE_THE_LINK = _candidate(
    "other-0", title=LINKED_TITLE, author=LINKED_AUTHOR, isbn=False
)
