"""Synthetic genre reports shared by persisted authority and owner journeys."""

import json
from dataclasses import replace
from typing import Any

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
    FieldState,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderObservation,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.audiobook_reports import synthetic_audiobook_product_lookup_report
from tests.support.language_reports import language_report
from tests.support.proposal_evidence import (
    _claim,
    _target_work_candidate,
    _target_work_report,
)


def genre_report(
    author: str = "Example, Ada",
    *,
    target_author: str = "Ada Example",
    current: tuple[str, ...] | None = None,
    state: TargetFieldState = TargetFieldState.MISSING,
    genres: tuple[str, ...] = ("Fantasy",),
    extra: tuple[ProviderObservation, ...] = (),
) -> MetadataReport:
    candidate = _target_work_candidate("catalogue", "edition-1", "work-1")
    claims = tuple(
        _claim(
            "catalogue",
            "edition-1",
            ClaimKind.CREATOR,
            author,
            scope=ClaimScope.WORK,
            role="author",
        )
        if claim.kind is ClaimKind.CREATOR
        else claim
        for claim in candidate.claims
        if claim.kind is not ClaimKind.GENRE
    )
    candidate = replace(
        candidate,
        claims=claims
        + tuple(
            _claim(
                "catalogue",
                "edition-1",
                ClaimKind.GENRE,
                value,
                scope=ClaimScope.WORK,
                order=index + 20,
            )
            for index, value in enumerate(genres)
        ),
    )
    base = _target_work_report(
        (("catalogue", "hardcover", (candidate,), True),),
        target_authors=(target_author,),
    )
    fields = tuple(
        TargetField(
            TargetDestination.GENRES,
            TargetFieldState.VALUE if current is not None else state,
            current,
        )
        if field.destination is TargetDestination.GENRES
        else field
        for field in base.target.fields
    )
    return MetadataReport.create(
        target=TargetFacts(
            base.target.connection, base.target.library, base.target.item, fields
        ),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers + extra,
    )


def sourced_genre_report(
    *sources: tuple[str, str, tuple[str, ...], tuple[str, ...]],
    current: tuple[str, ...] | None = None,
) -> MetadataReport:
    """An ebook whose sources each state genre and tag names (#1347).

    A source is its provider name, its authority, the names it sends as
    genres and the names it sends as tags, so Hardcover's Genre and Mood names
    and a second source beside it can be stated together.
    """

    def candidate(
        provider: str, genres: tuple[str, ...], tags: tuple[str, ...]
    ) -> ProviderCandidate:
        base = _target_work_candidate(provider, "edition-1", "work-1")
        return replace(
            base,
            claims=tuple(
                claim
                for claim in base.claims
                if claim.kind not in {ClaimKind.GENRE, ClaimKind.TAG}
            )
            + tuple(
                _claim(
                    provider,
                    "edition-1",
                    kind,
                    value,
                    scope=ClaimScope.WORK,
                    order=index + 20,
                )
                for index, (kind, value) in enumerate(
                    (
                        *((ClaimKind.GENRE, value) for value in genres),
                        *((ClaimKind.TAG, value) for value in tags),
                    )
                )
            ),
        )

    return _target_work_report(
        tuple(
            (provider, authority, (candidate(provider, genres, tags),), True)
            for provider, authority, genres, tags in sources
        ),
        target_genres=current,
    )


# A description stored with formatting the closed set writes back, and a
# provider description offered with its own copy (#1995).
STORED_DESCRIPTION = "Fish & chips. • Formatted."
STORED_DESCRIPTION_COPY = "<p>Fish &amp; chips.</p><ul><li>Formatted.</li></ul>"
OFFERED_DESCRIPTION_COPY = "<p><b>A qualified</b> description.</p>"


def formatted_description_report() -> MetadataReport:
    """The genre work whose description is stored formatted and whose
    provider offers a formatted description (#1995)."""
    base = genre_report()
    providers = tuple(
        replace(
            provider,
            candidates=tuple(
                replace(
                    candidate,
                    claims=tuple(
                        replace(claim, formatted=OFFERED_DESCRIPTION_COPY)
                        if claim.kind is ClaimKind.DESCRIPTION
                        else claim
                        for claim in candidate.claims
                    ),
                )
                for candidate in provider.candidates
            ),
        )
        for provider in base.providers
    )
    fields = tuple(
        TargetField(
            TargetDestination.DESCRIPTION,
            TargetFieldState.VALUE,
            STORED_DESCRIPTION,
            True,
            STORED_DESCRIPTION_COPY,
        )
        if field.destination is TargetDestination.DESCRIPTION
        else field
        for field in base.target.fields
    )
    target = base.target
    return MetadataReport.create(
        target=TargetFacts(target.connection, target.library, target.item, fields),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=providers,
    )


def publish_genre_case(
    repository: Any,
    report: MetadataReport,
    destination: str = "automatic",
    others: str = "ask",
    tags_option: str | None = None,
    category: str = "genres",
    preview: bool = False,
    options: dict[str, str] | None = None,
):
    """Publish an actual policy, proposal, review case and persisted outcome.

    ``tags_option`` replaces the default tags option (off) when given, and
    ``options`` replaces any others (genres fill when empty by default).
    ``category`` is the policy category ``destination`` governs. With
    ``preview`` the owner stays in Preview, so the work is first prepared
    there and Automatic decides nothing until it is turned on.
    """
    destinations = {
        name: "unsupported" if name == "explicit" else others
        for name in OPTION_CATALOGUE
    }
    destinations[category] = destination
    chosen = dict(DEFAULT_OPTIONS) | {"genres": "fill_empty"} | (options or {})
    if tags_option is not None:
        chosen["tags"] = tags_option
    profile = MetadataPolicyProfile.create("Genre evidence", chosen, destinations)
    resolved = resolve_policy(profile, report.target.library)
    repository.enter_shadow_preview(1, ())
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
        2,
        expected_active_generation=1,
    )
    if destination == "automatic" and not preview:
        repository.activate_qualified_automatic(3)
    proposal = evaluate_report(
        report, resolved.resolved_id, human_review_destinations(resolved)
    )
    repository.publish(report, lambda: True)
    repository.publish_proposal(proposal)
    case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
    repository.persist_shadow_outcome(case_id, 4)
    return case_id, proposal


def inventaire_genre_report(
    author: str, rows: int, *, target_author: str = "Ada Example"
):
    """Exercise the complete Inventaire producer with bounded synthetic HTTP."""
    import httpx

    from mechanical_librarian.adapters.providers.inventaire_metadata import (
        InventaireMetadataProvider,
        InventairePacer,
    )
    from mechanical_librarian.application.metadata_report import (
        TargetSnapshot,
        metadata_discovery_plan,
    )
    from mechanical_librarian.infrastructure.security.credentials import (
        inventaire_client,
    )
    from tests.support.metadata_report_schemas import synthetic_report

    base = synthetic_report("Example Book")
    fields = tuple(
        TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, (target_author,))
        if field.destination is TargetDestination.AUTHORS
        else field
        for field in base.target.fields
    )
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/api/search":
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"id": f"Q{index}", "type": "works", "uri": f"wd:Q{index}"}
                        for index in range(rows)
                    ]
                },
            )
        uris = request.url.params.get_list("uris")
        if uris == ["wd:Q42"]:
            entities = {
                "wd:Q42": {"uri": "wd:Q42", "labels": {"en": author}, "claims": {}}
            }
        else:
            assert uris == [f"wd:Q{index}" for index in range(rows)]
            entities = {
                uri: {
                    "uri": uri,
                    "claims": {
                        "wdt:P1476": ["Example Book"],
                        "wdt:P50": ["wd:Q42"],
                    },
                }
                for uri in uris
            }
        return httpx.Response(200, json={"entities": entities, "redirects": {}})

    plan = metadata_discovery_plan(
        TargetSnapshot("ebook", "Example Book", (), fields=fields), base.local_claims
    )
    assert len(plan.lanes) == 1
    provider = InventaireMetadataProvider(
        "inventaire",
        inventaire_client(5, transport=httpx.MockTransport(respond)),
        65536,
        pacer=InventairePacer(0.001, clock=lambda: 10.0, sleep=lambda _: None),
        clock=lambda: 10.0,
        wall_clock=lambda: 1700000000.0,
        sleep=lambda _: None,
        jitter=lambda: 0.5,
    )
    result = provider.observe(plan)
    report = MetadataReport.create(
        target=TargetFacts(
            base.target.connection, base.target.library, base.target.item, fields
        ),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=(result.observation,),
    )
    return report, requests


def audiobook_genre_report(
    current: tuple[str, ...] | None,
    genres: tuple[str, ...],
    second: tuple[str, ...] | None = None,
    *,
    recording_runtime: str = "58200.000",
    language: str | None = None,
    source_language: str | None = None,
    language_state: TargetFieldState = TargetFieldState.VALUE,
    library_languages: tuple[str, ...] = (),
    file_language: str | None = None,
    file_language_state: FieldState = FieldState.VALID,
    tags: tuple[object, ...] = (),
) -> MetadataReport:
    """A recording-admitted audiobook whose two products state these genres.

    The second product states `second` instead when it is given. Another
    `recording_runtime` is one the running-time rule refuses for both.
    `language` is the item's current value, `source_language` the products' and
    `file_language` the file tag's.
    Each product also sends `tags`, Audible's shelves under the top one: a name,
    or any other item exactly as Audnexus would send it (#1347).
    """
    base = synthetic_audiobook_product_lookup_report(
        tuple(
            {
                "asin": f"B00000000{index}",
                "runtimeLengthMin": 970,
                "title": "Synthetic Journey",
                "authors": [{"name": "Example Author"}],
                "summary": "A voyage reveals a hidden city.",
                **({} if source_language is None else {"language": source_language}),
                "genres": [
                    *(
                        {"type": "genre", "name": name}
                        for name in (genres if index == 1 or second is None else second)
                    ),
                    *(
                        {"type": "tag", "name": tag} if type(tag) is str else tag
                        for tag in tags
                    ),
                ],
            }
            for index in (1, 2)
        ),
        recording_runtime=recording_runtime,
    )
    return MetadataReport.create(
        target=replace(
            base.target,
            fields=tuple(
                TargetField(
                    field.destination,
                    TargetFieldState.MISSING
                    if current is None
                    else TargetFieldState.VALUE,
                    current,
                )
                if field.destination is TargetDestination.GENRES
                else TargetField(field.destination, language_state, language)
                if field.destination is TargetDestination.LANGUAGE
                and (language, language_state) != (None, TargetFieldState.VALUE)
                else field
                for field in base.target.fields
            ),
        ),
        file=base.file,
        local_claims=base.local_claims
        + tuple(
            claim
            if file_language_state is FieldState.VALID
            else LocalClaim.create(
                kind=claim.kind,
                observed=claim.observed,
                canonical=None,
                excerpt=claim.excerpt,
                applicability=claim.applicability,
                basis=claim.basis,
                checksum=claim.checksum,
                applicability_basis=claim.applicability_basis,
                scope=claim.scope,
                state=file_language_state,
            )
            for claim in language_report(
                () if file_language is None else (file_language,), audio=True
            ).local_claims
            if claim.kind is ClaimKind.LANGUAGE
        ),
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
        library_languages=library_languages,
    )


def audnexus_book_report(current: tuple[str, ...] | None = None) -> MetadataReport:
    """An admitted recording beside the shipped Audnexus book (#1347).

    Its top shelf is all names the genre list leaves out, and its shelves
    under the top one give five listed genres, so Automatic's reading and the
    owner's differ.
    """
    from mechanical_librarian.adapters.providers.audnexus_metadata import (
        _candidate as audnexus_candidate,
    )
    from tests.support.audiobook_providers import payload
    from tests.support.audiobook_reports import (
        admitted_audiobook_report,
        audio_local_claims,
        manual_audiobook_observation,
    )

    claims = audio_local_claims()
    candidate = audnexus_candidate(
        "audnexus",
        payload("audnexus_book"),
        claims,
        marketplace="us",
        chapters=None,
        schema_rejections=lambda _count: None,
    )
    report = admitted_audiobook_report(
        claims,
        additional_providers=(
            manual_audiobook_observation("audnexus", "audnexus", candidate),
        ),
    )
    if current is None:
        return report
    return MetadataReport.create(
        target=replace(
            report.target,
            fields=tuple(
                TargetField(field.destination, TargetFieldState.VALUE, current)
                if field.destination is TargetDestination.GENRES
                else field
                for field in report.target.fields
            ),
        ),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        audio=report.audio,
    )
