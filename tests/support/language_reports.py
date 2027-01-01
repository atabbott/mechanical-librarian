"""Synthetic language evidence shared by producer, persistence and owner journeys."""

from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    finalize_candidate_comparisons,
)
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    audio_local_claims,
    audio_target_fields,
    audiobook_candidate,
    qualified_audiobook,
)
from tests.support.metadata_report_doubles import single_track_audio_facts
from tests.support.proposal_evidence import (
    _claim,
    _explicit_local_ebook_isbn,
    _fields,
    _provider,
    _report,
)


def language_report(
    values: tuple[str, ...], current: str | None = None, *, audio: bool = False
) -> MetadataReport:
    claims = tuple(
        LocalClaim.create(
            kind=ClaimKind.LANGUAGE,
            observed=value,
            canonical=value,
            excerpt=value,
            applicability="not_applicable",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            scope=ClaimScope.EDITION,
            basis="embedded_tag" if audio else "opening_matter",
            occurrence=index + 3,
        )
        for index, value in enumerate(values)
    )
    # A separate manual field keeps preservation-only cases reachable in detail.
    manual = LocalClaim.create(
        kind=ClaimKind.DESCRIPTION,
        observed="Synthetic description",
        canonical="Synthetic description",
        excerpt="Synthetic description",
        applicability="not_applicable",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.WORK,
    )
    if audio:
        base = admitted_audiobook_report(
            tuple(
                claim
                for claim in audio_local_claims()
                if claim.kind is not ClaimKind.LANGUAGE
            )
            + claims
            + (manual,)
        )
    else:
        base = _report(local_claims=claims + (manual,))
    field = TargetField(
        TargetDestination.LANGUAGE,
        TargetFieldState.MISSING if current is None else TargetFieldState.VALUE,
        current,
    )
    fields = tuple(
        field if value.destination is TargetDestination.LANGUAGE else value
        for value in base.target.fields
    )
    return MetadataReport.create(
        target=TargetFacts(
            base.target.connection, base.target.library, base.target.item, fields
        ),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
    )


def publish_language_case(
    repository, report, destination="automatic", option="display_name"
):
    """Publish the actual owner policy and language outcome for browser fixtures."""
    import json

    from mechanical_librarian.domain.metadata_policy import (
        DEFAULT_OPTIONS,
        OPTION_CATALOGUE,
        MetadataPolicyProfile,
        human_review_destinations,
        resolve_policy,
    )
    from mechanical_librarian.domain.proposal_set import evaluate_report

    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    destinations["language_rendering"] = destination
    profile = MetadataPolicyProfile.create(
        "Language evidence",
        dict(DEFAULT_OPTIONS) | {"language_rendering": option},
        destinations,
    )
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
    if destination == "automatic":
        repository.activate_qualified_automatic(3)
    proposal = evaluate_report(
        report, resolved.resolved_id, human_review_destinations(resolved)
    )
    repository.publish(report, lambda: True)
    repository.publish_proposal(proposal)
    case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
    repository.persist_shadow_outcome(case_id, 4)
    return case_id, proposal


_SOURCE_ISBN = "9780306406157"


def sourced_language_report(
    sources: tuple[tuple[str, ...], ...],
    current: str | None = None,
    *,
    local: tuple[str, ...] = (),
    state: TargetFieldState | None = None,
    record: tuple[str | None, str | None] | None = None,
    library: tuple[str, tuple[str, ...] | None] = ("Current title", ("Ada Writer",)),
    local_state: FieldState = FieldState.VALID,
) -> MetadataReport:
    """An ebook whose sources, matched on its own ISBN, each state a language.

    `sources` pairs an upstream authority with the language it states; two
    entries naming one authority repeat one upstream record, and a third part is
    the record's ISBN when it is not the book's own. `local` is what
    the file itself says, unreadable in another `local_state`, and `current`
    the library's value (#2251). `record`
    is the title and author each source gives the book, either left out as
    `None`, and `library` the title and authors the library gives it (#2256).
    """
    providers = []
    for index, (authority, value, *isbn) in enumerate(sources):
        name = f"source{index}"
        edition = f"{name}-edition"
        providers.append(
            _provider(
                name,
                edition,
                (
                    _claim(
                        name,
                        edition,
                        ClaimKind.ISBN,
                        isbn[0] if isbn else _SOURCE_ISBN,
                        scope=ClaimScope.EDITION,
                        applicability="ebook",
                    ),
                    _claim(
                        name,
                        edition,
                        ClaimKind.LANGUAGE,
                        value,
                        scope=ClaimScope.EDITION,
                        order=1,
                    ),
                    *(
                        ()
                        if record is None or record[0] is None
                        else (
                            _claim(
                                name,
                                edition,
                                ClaimKind.TITLE,
                                record[0],
                                scope=ClaimScope.WORK,
                                order=2,
                            ),
                        )
                    ),
                    *(
                        ()
                        if record is None or record[1] is None
                        else (
                            _claim(
                                name,
                                edition,
                                ClaimKind.CREATOR,
                                record[1],
                                scope=ClaimScope.WORK,
                                role="author",
                                order=3,
                            ),
                        )
                    ),
                ),
                authority=authority,
            )
        )
    claims = (_explicit_local_ebook_isbn(),) + tuple(
        LocalClaim.create(
            kind=ClaimKind.LANGUAGE,
            observed=value,
            canonical=value if local_state is FieldState.VALID else None,
            excerpt=value,
            applicability="not_applicable",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            scope=ClaimScope.EDITION,
            basis="opening_matter",
            occurrence=index + 3,
            state=local_state,
        )
        for index, value in enumerate(local)
    )
    field = TargetField(
        TargetDestination.LANGUAGE,
        state
        or (TargetFieldState.MISSING if current is None else TargetFieldState.VALUE),
        current,
    )
    overrides = {"language": field}
    if record is not None:
        overrides |= {
            "title": TargetField(
                TargetDestination.TITLE, TargetFieldState.VALUE, library[0]
            ),
            "authors": TargetField(
                TargetDestination.AUTHORS,
                TargetFieldState.MISSING
                if library[1] is None
                else TargetFieldState.VALUE,
                library[1],
            ),
        }
    return _report(
        fields=_fields("Current title", **overrides),
        local_claims=claims,
        providers=tuple(providers),
    )


def recording_language_report(
    language: str,
    current: str | None,
    *,
    authorities: tuple[str, ...] = ("audible_catalog",),
    local: tuple[str, ...] = (),
    duration: str = "58200.000",
) -> MetadataReport:
    """An audiobook whose admitted recording states a language its file does
    not, beside the library's `current` value (#2251).

    Each of `authorities` is a source whose record of the recording, of
    `duration` seconds, states it; `local` are languages the file's tags state
    (#2992).
    """
    claims = tuple(
        claim for claim in audio_local_claims() if claim.kind is not ClaimKind.LANGUAGE
    ) + tuple(
        LocalClaim.create(
            kind=ClaimKind.LANGUAGE,
            observed=value,
            canonical=value,
            excerpt=value,
            applicability="not_applicable",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            scope=ClaimScope.EDITION,
            basis="embedded_tag",
            occurrence=index + 3,
        )
        for index, value in enumerate(local)
    )
    providers = []
    for index, authority in enumerate(authorities):
        name = "catalogue" if index == 0 else f"source{index}"
        base = audiobook_candidate(claims, provider=name, duration=duration)
        stated = ProviderClaim.create(
            provider=name,
            candidate=base.identity,
            kind=ClaimKind.LANGUAGE,
            value=language,
            state=FieldState.VALID,
            scope=ClaimScope.EDITION,
            applicability="not_applicable",
            role=None,
            raw_order=len(base.claims),
        )
        candidate = finalize_candidate_comparisons(
            ProviderCandidate(
                base.identity, "unresolved", base.claims + (stated,), base.evidence
            ),
            claims,
            name,
        )
        providers.append(
            qualified_audiobook(
                claims, candidates=(candidate,), authority=authority, provider=name
            )
        )
    field = TargetField(
        TargetDestination.LANGUAGE,
        TargetFieldState.MISSING if current is None else TargetFieldState.VALUE,
        current,
    )
    return MetadataReport.create(
        target=TargetFacts(
            "primary",
            "audio",
            "item-1",
            tuple(
                field if value.destination is TargetDestination.LANGUAGE else value
                for value in audio_target_fields()
            ),
        ),
        file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
        local_claims=claims,
        local_reasons=("embedded_tag_duration",),
        providers=tuple(providers),
        audio=single_track_audio_facts("b" * 64),
    )
