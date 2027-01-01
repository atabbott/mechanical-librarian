"""Reports for the one-proven-record rule (#1311).

An ebook whose ISBN lane proves one record and an audiobook whose recording
is admitted, each with any other records beside it that no lane reached.
`test_proven_record` and the empty-field fill replay's tests build their
reports with these; the names are unchanged from when they lived in the
former, so moving them touched no test body.
"""

from __future__ import annotations

from dataclasses import replace
from typing import cast

from mechanical_librarian.application.metadata_report import (
    ProviderLaneResult,
    TargetSnapshot,
    metadata_discovery_plan,
    provider_observation,
)
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    OwnerLinkFacts,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderLaneCandidate,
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
    discovery_lane_identity,
    lane_dispatch_outcome,
    provider_lane_candidate_reference,
)
from mechanical_librarian.domain.owner_link import OwnerLinkScope, owner_link_claim
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.rich_metadata_preview import (
    RichFieldPreview,
    compile_rich_metadata_preview,
)
from tests.support.audiobook_providers import audio_target
from tests.support.audiobook_reports import (
    audio_local_claims,
    audiobook_candidate,
    recorded_dispatch,
    synthetic_audiobook_product_lookup_report,
    target_admission_bases,
)
from tests.support.owner_links import (
    LINKED_AUTHOR,
    LINKED_TITLE,
    WORK_LINK,
    link_lane,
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
    edition_title: str | None = None,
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
    if edition_title is not None:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.TITLE,
                edition_title,
                scope=ClaimScope.EDITION,
                order=33,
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


def _with_series(
    candidate: ProviderCandidate, *series: tuple[str, str | None]
) -> ProviderCandidate:
    """The record with this list of series in place of its own. A series
    without a number has an absent one, as the sources give it."""
    claims = tuple(
        ProviderClaim.create(
            provider=candidate.work_identity.removesuffix("-work"),
            candidate=candidate.identity,
            kind=kind,
            value=value,
            state=FieldState.ABSENT if value is None else FieldState.VALID,
            scope=ClaimScope.WORK,
            applicability="not_applicable",
            raw_order=20 + 2 * index + offset,
        )
        for index, pair in enumerate(series)
        for offset, (kind, value) in enumerate(
            zip((ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE), pair, strict=True)
        )
    )
    kinds = {ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE}
    return replace(
        candidate,
        claims=tuple(
            sorted(
                (
                    *(claim for claim in candidate.claims if claim.kind not in kinds),
                    *claims,
                ),
                key=lambda claim: claim.raw_order,
            )
        ),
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
    same_isbn: tuple[ProviderCandidate, ...] = (),
    description: str | None = None,
    isbn_basis: str = "opening_matter",
) -> MetadataReport:
    """An ebook whose ISBN lane proves `proven` and also returned `same_isbn`;
    each other record has no lane."""
    held = TargetFieldState.VALUE if populated else empty
    fields = _fields(
        title,
        subtitle=TargetField(TargetDestination.SUBTITLE, TargetFieldState.MISSING)
        if subtitle is None
        else TargetField(TargetDestination.SUBTITLE, TargetFieldState.VALUE, subtitle),
        authors=TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, authors),
        description=TargetField(
            TargetDestination.DESCRIPTION, held, "Kept." if populated else None
        )
        if description is None
        else TargetField(
            TargetDestination.DESCRIPTION, TargetFieldState.VALUE, description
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
        _local_isbn("0306406152", "valid_isbn_10", isbn_basis),
        _local_isbn("9780306406157", "valid_isbn_13", isbn_basis),
        *(() if language is None else (_local_language(language),)),
    )
    lane = metadata_discovery_plan(
        TargetSnapshot("ebook", title, (), fields=fields), local[:2]
    ).lanes[0]
    providers: list[ProviderObservation] = []
    if proven is not None:
        observation = provider_observation(
            "catalogue",
            (
                ProviderLaneResult(
                    lane, ProviderStatus.CANDIDATES, (proven, *same_isbn)
                ),
            ),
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


def _looked_up_ebook(*lookups: ProviderCandidate) -> MetadataReport:
    """An ebook whose ISBN lane proves the catalogue record, beside lookups.

    Each lookup is a record another provider (`lookup-<n>`) returned to the
    book's own ISBN lookup. No title-search counterpart is built: a report
    refuses a title-search lane holding a record its title or creators
    contradict.
    """
    base = _ebook(_candidate("catalogue"))
    lane = metadata_discovery_plan(
        TargetSnapshot("ebook", _TITLE, (), fields=base.target.fields),
        base.local_claims,
    ).lanes[0]
    assert lane.kind is ProviderQueryKind.ISBN
    providers = [
        *base.providers,
        *(
            provider_observation(
                f"lookup-{index}",
                (ProviderLaneResult(lane, ProviderStatus.CANDIDATES, (record,)),),
                authority="google_books",
            )
            for index, record in enumerate(lookups)
        ),
    ]
    return _report(
        title=_TITLE,
        fields=base.target.fields,
        local_claims=base.local_claims,
        providers=tuple(providers),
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


def _own_asin_audiobook(
    *others: ProviderCandidate,
    target_title: str = "Ember Tide Protocol",
    record_title: str = "Ember Tide Protocol",
    asin_basis: str = "embedded_tag",
    authors: tuple[str, ...] = ("Corin Halloway",),
) -> MetadataReport:
    """An audiobook whose ASIN lane looked up one ASIN and kept its recording.

    ``asin_basis`` is where the ASIN came from: read off the recording
    (``embedded_tag``) or the target's own assertion (``target_metadata``).
    The record states the series, description and genres the ebook does.
    ``authors`` are the library's; each other record has no lane, as a
    record a title search found is reported once no lane holds it.
    """
    from mechanical_librarian.application.metadata_report import (
        audiobook_asin_feed_plan,
        audiobook_discovery_plan,
    )
    from mechanical_librarian.domain.metadata_report import (
        finalize_candidate_comparisons,
    )
    from tests.support.audiobook_providers import asserted_target
    from tests.support.metadata_report_doubles import single_track_audio_facts

    asin = "B0SYNE7P1K"
    claims = (
        *audio_local_claims("58244.201"),
        LocalClaim.create(
            kind=ClaimKind.ASIN,
            observed=asin,
            canonical=asin,
            excerpt=asin,
            applicability="not_applicable",
            basis=asin_basis,
            checksum="not_applicable",
            applicability_basis="not_applicable",
            occurrence=3,
        ),
    )
    target = (
        asserted_target(asin, title=target_title)
        if asin_basis == "target_metadata"
        else audio_target(target_title, authors)
    )
    plan = audiobook_discovery_plan(target, claims)
    if asin_basis == "target_metadata":
        feed = audiobook_asin_feed_plan(target, plan, ())
        assert feed is not None
        plan = feed
    lane = next(value for value in plan.lanes if value.kind is ProviderQueryKind.ASIN)
    base = audiobook_candidate(claims, series=_SERIES, title=record_title)
    extra = tuple(
        _claim(
            "catalogue",
            base.identity,
            kind,
            value,
            scope=ClaimScope.WORK,
            order=40 + index,
        )
        for index, (kind, value) in enumerate(
            (
                (ClaimKind.DESCRIPTION, _DESCRIPTION),
                *((ClaimKind.GENRE, genre) for genre in _GENRES),
            )
        )
    )
    candidate = finalize_candidate_comparisons(
        replace(base, claims=(*base.claims, *extra)), claims, "catalogue"
    )
    observation = provider_observation(
        "catalogue",
        (
            ProviderLaneResult(
                lane,
                ProviderStatus.CANDIDATES,
                (candidate,),
                admission_bases=target_admission_bases((candidate,), "audnexus"),
            ),
        ),
        authority="audnexus",
    )
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", "item-1", target.fields),
        file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
        local_claims=claims,
        local_reasons=("embedded_tag_duration",),
        providers=(
            recorded_dispatch(observation),
            *(
                ProviderObservation(
                    f"other-{index}",
                    ProviderStatus.CANDIDATES,
                    candidates=(other,),
                    authority="inventaire",
                )
                for index, other in enumerate(others)
            ),
        ),
        audio=single_track_audio_facts(),
    )


def _audio_record(provider: str = "inventaire", **claims: object) -> ProviderCandidate:
    values: dict[str, object] = {
        "title": "Synthetic Journey",
        "author": "Example Author",
        "isbn": False,
    }
    values.update(claims)
    return _candidate(provider, **values)  # type: ignore[arg-type]


def _link_observation(
    provider: str, kept: ProviderCandidate, linked_isbn: str | None, *, authority: str
) -> ProviderObservation:
    """What one source returned to the owner's link, a work's or an edition's."""
    if linked_isbn is None:
        lane = link_lane(
            provider, WORK_LINK.identity, kept, status=ProviderStatus.CANDIDATES
        )
    else:
        # An edition link is asked as an ISBN lookup of its own.
        claim = owner_link_claim(OwnerLinkScope.EDITION, None, linked_isbn)
        assert claim is not None
        kept = replace(
            kept,
            claims=tuple(
                sorted(
                    (
                        *(
                            value
                            for value in kept.claims
                            if value.value != "9780306406157"
                        ),
                        _claim(
                            provider,
                            kept.identity,
                            ClaimKind.ISBN,
                            linked_isbn,
                            scope=ClaimScope.EDITION,
                            applicability="ebook",
                            order=3,
                        ),
                    ),
                    key=lambda value: value.raw_order,
                )
            ),
        )
        identity = discovery_lane_identity(
            {
                "canonical_isbns": [linked_isbn],
                "input_references": [claim.reference],
                "kind": ProviderQueryKind.ISBN.value,
                "matched_family": linked_isbn,
            }
        )
        lane = ProviderLaneObservation(
            identity,
            ProviderQueryKind.ISBN,
            ProviderStatus.CANDIDATES,
            (claim.reference,),
            linked_isbn,
            candidates=(
                ProviderLaneCandidate(
                    provider_lane_candidate_reference(
                        provider, identity, kept.identity, kept.work_identity
                    ),
                    kept.identity,
                    kept.work_identity,
                ),
            ),
        )
    return ProviderObservation(
        provider,
        ProviderStatus.CANDIDATES,
        lane.input_references,
        (kept,),
        lane.kind,
        authority=authority,
        lanes=(lane,),
    )


def _with_link(
    report: MetadataReport,
    link: OwnerLinkFacts,
    *observations: ProviderObservation,
) -> MetadataReport:
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=tuple(
            sorted((*report.providers, *observations), key=lambda value: value.provider)
        ),
        audio=report.audio,
        owner_link=link,
    )


def _linked(
    *others: ProviderCandidate,
    found: ProviderCandidate | None = None,
    copy: ProviderCandidate | None = None,
    title: str = "Wrong Local Title",
    linked_title: str = LINKED_TITLE,
    linked_isbn: str | None = None,
) -> MetadataReport:
    """A file that names another book, linked by the owner to ``linked_title``.

    ``found`` is the record the file's own ISBN returned; by default it names
    the linked book, so it matches the anchor and not the file's own title.
    The link lane's own record states a title and an author, and ``copy`` is a
    second source's record of the linked edition. The link names the work, or
    with ``linked_isbn`` that edition.
    """
    identity = "open-library-edition-1"
    kept = ProviderCandidate(
        identity,
        "open-library-work-OL1W",
        (
            _claim(
                "open_library",
                identity,
                ClaimKind.TITLE,
                linked_title,
                scope=ClaimScope.WORK,
            ),
            _claim(
                "open_library",
                identity,
                ClaimKind.CREATOR,
                LINKED_AUTHOR,
                scope=ClaimScope.WORK,
                role="author",
                order=1,
            ),
        ),
    )
    return _with_link(
        _ebook(
            _candidate("catalogue", title=linked_title, author=LINKED_AUTHOR)
            if found is None
            else found,
            *others,
            title=title,
        ),
        OwnerLinkFacts(
            "ebook",
            "work" if linked_isbn is None else "edition",
            "open_library" if linked_isbn is None else None,
            linked_isbn or WORK_LINK.identity,
            "admitted",
            anchor=(linked_title, (LINKED_AUTHOR,)),
        ),
        _link_observation("open_library", kept, linked_isbn, authority="open_library"),
        *(
            ()
            if copy is None
            else (
                _link_observation(
                    "linked-copy", copy, linked_isbn, authority="google_books"
                ),
            )
        ),
    )


def _under_an_unread_link(report: MetadataReport) -> MetadataReport:
    """The report under a work link whose source failed, so it gave no anchor."""
    lane = link_lane(
        "open_library", WORK_LINK.identity, None, status=ProviderStatus.UNAVAILABLE
    )
    observation = ProviderObservation(
        "open_library",
        ProviderStatus.UNAVAILABLE,
        (),
        (),
        ProviderQueryKind.LINK,
        authority="open_library",
        lanes=(lane,),
    )
    return _with_link(
        report,
        OwnerLinkFacts(
            "ebook" if report.audio is None else "audiobook",
            "work",
            "open_library",
            WORK_LINK.identity,
            "unavailable",
        ),
        observation if report.audio is None else recorded_dispatch(observation),
    )


def _records(
    report: MetadataReport,
) -> tuple[tuple[ProviderObservation, ProviderCandidate], ...]:
    return tuple(
        (provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
        if candidate.identity != "open-library-edition-1"
    )


_AGREEING_BESIDE_THE_LINK = _candidate(
    "other-0", title=LINKED_TITLE, author=LINKED_AUTHOR, isbn=False
)


def _also_proven(report: MetadataReport, record: ProviderCandidate) -> MetadataReport:
    """The report with one more record the book's own ISBN lookup returned."""
    title = next(
        cast("str", field.value)
        for field in report.target.fields
        if field.destination is TargetDestination.TITLE
    )
    claims = tuple(
        claim for claim in report.local_claims if claim.kind is ClaimKind.ISBN
    )
    lane = metadata_discovery_plan(
        TargetSnapshot("ebook", title, (), fields=report.target.fields), claims
    ).lanes[0]
    second = provider_observation(
        "second",
        (ProviderLaneResult(lane, ProviderStatus.CANDIDATES, (record,)),),
        authority="open_library",
    )
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=tuple(
            sorted((*report.providers, second), key=lambda value: value.provider)
        ),
    )


_FIELDS = ("series", "description_fill", "genres")


def _preview_fields(
    report: MetadataReport, series: str
) -> tuple[RichFieldPreview, ...]:
    options = dict(MetadataPolicyProfile.builtin().options)
    options.update(
        {
            "description_fill": "safe_plain_text",
            "genres": "fill_empty",
            "series": series,
        }
    )
    destinations = dict(MetadataPolicyProfile.builtin().destinations)
    destinations.update({field: "automatic" for field in _FIELDS})
    policy = resolve_policy(
        MetadataPolicyProfile.create("One proven record", options, destinations),
        report.target.library,
    )
    proposal = evaluate_report(report, policy.resolved_id, destinations)
    return tuple(
        field
        for field in compile_rich_metadata_preview(
            policy, report, proposal, starter_genre_list()
        ).fields
        if field.field in _FIELDS
    )


def _preview(report: MetadataReport) -> dict[str, tuple[object, ...]]:
    return {
        field.field: (field.outcome, field.reason, field.desired_value)
        for field in _preview_fields(report, "source_order")
    }


def _series_citations(report: MetadataReport, option: str) -> tuple[str, ...]:
    """What a filled series cites under one series option, or nothing."""
    return next(
        field.source_evidence_references if field.outcome == "projected" else ()
        for field in _preview_fields(report, option)
        if field.field == "series"
    )


def _filled(fields: dict[str, tuple[object, ...]]) -> dict[str, str]:
    return {field: str(value[0]) for field, value in fields.items()}


_ALL_FILLED = {field: "projected" for field in _FIELDS}


def _refusals(fields: dict[str, tuple[object, ...]], reason: str) -> bool:
    return {field: value[:2] for field, value in fields.items()} == {
        field: ("abstain", reason) for field in _FIELDS
    }
