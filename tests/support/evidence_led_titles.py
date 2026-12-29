"""Synthetic title evidence through real retained discovery lanes."""

import json
from collections.abc import Mapping
from typing import cast

from mechanical_librarian.application.metadata_report import (
    MetadataLookup,
    ProviderLaneResult,
    TargetSnapshot,
    metadata_discovery_plan,
    provider_observation,
    qualify_provider_observation,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    RearClaimProvenance,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from tests.support.proposal_evidence import (
    _claim,
    _fields,
    _provider,
    _report,
    consensus_local_title,
)


def publish_title_case(
    repository,
    report: MetadataReport,
    mode: str = "automatic",
    safety=None,
    successor_of: MetadataReport | None = None,
    destinations_override: dict[str, str] | None = None,
    options_override: dict[str, str] | None = None,
):
    """Publish through real policy, report, proposal, case and decision consumers.

    `successor_of` reads the work back over that report under the policy
    already active, as a later scan does. The overrides set other categories'
    destinations and options."""
    from mechanical_librarian.domain.metadata_policy import (
        MetadataPolicyProfile,
        resolve_policy,
    )
    from mechanical_librarian.domain.proposal_set import evaluate_report

    base = MetadataPolicyProfile.builtin()
    destinations = {
        k: "unsupported" if k == "explicit" else "ask" for k, _ in base.destinations
    }
    destinations["title_layout"] = mode
    destinations["publisher_preference"] = "automatic"
    destinations.update(destinations_override or {})
    profile = MetadataPolicyProfile.create(
        "Title qualification",
        {**dict(base.options), **(options_override or {})},
        destinations,
    )
    policy = resolve_policy(profile, report.target.library)
    if successor_of is None:
        repository.enter_shadow_preview(1, ())
        repository.create_metadata_policy_draft(profile.canonical_json)
        repository.activate_metadata_policy(
            profile.policy_id,
            base.policy_id,
            ((report.target.library, policy.resolved_id, policy.canonical_json),),
            2,
            expected_active_generation=1,
        )
        repository.activate_qualified_automatic(3)
    proposal = evaluate_report(report, policy.resolved_id, dict(policy.destinations))
    repository.publish(
        report,
        lambda: True,
        expected_current=None if successor_of is None else successor_of.report_id,
    )
    repository.publish_proposal(proposal)
    case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
    if safety is not None:
        repository.set_automatic_safety_state(safety, 3)
    if case_id is not None:
        repository.persist_shadow_outcome(case_id, 4)
    return case_id, proposal


def isbn_title_report(
    *,
    current: str = "Example Series 03 - Example Title",
    titles: tuple[str | None, ...] = ("Example Title",),
    author: str = "Ada Author",
    isbns: tuple[tuple[str, str], ...] = (("9780306406157", "ebook"),),
    role: str | None = None,
    second_work: bool = False,
    second_work_title: str | None = None,
    second_work_authors: tuple[str, ...] | None = None,
    second_work_source: int | None = None,
    failed: bool = False,
    reverse: bool = False,
    content_title: str | None = None,
    rear_isbn: bool = False,
    variant_conflict: bool = False,
    subtitle: str | None = None,
    local_variant: str | None = None,
    local_role: str | None = None,
    additional_variant: str | None = None,
    local_authors: tuple[str, ...] = ("Ada Author",),
    opening_authors: tuple[str, ...] = (),
    provider_authors: tuple[str, ...] | None = None,
    target_authors: tuple[str, ...] = ("Ada Author",),
    empty_target_title: bool = False,
    provider_languages: tuple[str | None, ...] = (),
    local_language: str | None = None,
    title_state: FieldState = FieldState.VALID,
    target_series: tuple[TargetSeries, ...] = (),
    lane_statuses: Mapping[tuple[str, int], ProviderStatus] | None = None,
    each_provider_authors: tuple[tuple[str, ...], ...] | None = None,
    provider_series: tuple[str, str] | None = None,
) -> MetadataReport:
    local = [
        consensus_local_title(current),
        *(
            LocalClaim.create(
                kind=ClaimKind.CREATOR,
                observed=name,
                canonical=name,
                excerpt=name,
                scope=ClaimScope.WORK,
                role="author",
                basis=basis,
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                occurrence=index,
            )
            for basis, names in (
                ("package_metadata", local_authors),
                ("opening_matter", opening_authors),
            )
            for index, name in enumerate(names)
        ),
    ]
    if local_language is not None:
        local.append(
            LocalClaim.create(
                kind=ClaimKind.LANGUAGE,
                observed=local_language,
                canonical=local_language,
                excerpt=local_language,
                scope=ClaimScope.EDITION,
                basis="package_metadata",
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
            )
        )
    if local_variant is not None:
        variant_role = local_role or role
        assert variant_role in {"translator", "adapter", "abridger"}
        local.append(
            LocalClaim.create(
                kind=ClaimKind.CREATOR,
                observed=local_variant,
                canonical=local_variant,
                excerpt=f"{variant_role}: {local_variant}",
                scope=ClaimScope.WORK,
                role=variant_role,
                basis="opening_matter",
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
            )
        )
    local.extend(
        LocalClaim.create(
            kind=ClaimKind.ISBN,
            observed=value,
            canonical=value,
            excerpt=value,
            scope=ClaimScope.EDITION,
            applicability=app,
            applicability_basis=app,
            checksum="valid_isbn_13",
            occurrence=i,
            rear_provenance=(
                RearClaimProvenance("a" * 64, 1, 1, "isbn", "ISBN")
                if rear_isbn
                else None
            ),
        )
        for i, (value, app) in enumerate(isbns)
    )
    if content_title is not None:
        local.append(
            LocalClaim.create(
                kind=ClaimKind.TITLE,
                observed=content_title,
                canonical=content_title,
                excerpt=content_title,
                scope=ClaimScope.WORK,
                basis="opening_matter",
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                occurrence=10,
            )
        )
    fields = _fields(
        current,
        authors=TargetField(
            TargetDestination.AUTHORS,
            TargetFieldState.VALUE if target_authors else TargetFieldState.EMPTY,
            target_authors if target_authors else None,
        ),
        **(
            {
                "series": TargetField(
                    TargetDestination.SERIES, TargetFieldState.VALUE, target_series
                )
            }
            if target_series
            else {}
        ),
    )
    if empty_target_title:
        fields = tuple(
            TargetField(f.destination, TargetFieldState.EMPTY, None)
            if f.destination is TargetDestination.TITLE
            else f
            for f in fields
        )
    plan = metadata_discovery_plan(
        TargetSnapshot("ebook", current, (), fields=fields), tuple(local)
    )
    providers = []
    for i, title in enumerate(titles):
        name = ("hardcover", "open_library", "google_books")[i]
        lanes = []
        for n, lane in enumerate(plan.lanes):
            if lane.kind is not ProviderQueryKind.ISBN:
                continue
            if lane_statuses and (name, n) in lane_statuses:
                # This source's lane for this ISBN ended with no record.
                lanes.append(ProviderLaneResult(lane, lane_statuses[name, n]))
                continue
            identity = f"{name}-edition-{n}"
            claims = (
                [_claim(name, identity, ClaimKind.TITLE, title, scope=ClaimScope.WORK)]
                if title is not None
                else []
            )
            if title is not None and title_state is not FieldState.VALID:
                claims[0] = ProviderClaim.create(
                    provider=name,
                    candidate=identity,
                    kind=ClaimKind.TITLE,
                    value=None,
                    state=title_state,
                    scope=ClaimScope.WORK,
                    applicability="not_applicable",
                )
            claims.extend(
                [
                    *(
                        _claim(
                            name,
                            identity,
                            ClaimKind.CREATOR,
                            author_name,
                            scope=ClaimScope.WORK,
                            role="author",
                            order=1 + author_index,
                        )
                        for author_index, author_name in enumerate(
                            each_provider_authors[i]
                            if each_provider_authors is not None
                            else provider_authors
                            if provider_authors is not None
                            else (author,)
                        )
                    ),
                    _claim(
                        name,
                        identity,
                        ClaimKind.ISBN,
                        lane.canonical_isbns[0],
                        scope=ClaimScope.EDITION,
                        applicability="ebook",
                        order=2,
                    ),
                ]
            )
            if provider_series is not None:
                claims.extend(
                    _claim(name, identity, kind, value, scope=ClaimScope.WORK, order=9)
                    for kind, value in zip(
                        (ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE),
                        provider_series,
                        strict=True,
                    )
                )
            if provider_languages and provider_languages[i] is not None:
                claims.append(
                    _claim(
                        name,
                        identity,
                        ClaimKind.LANGUAGE,
                        cast(str, provider_languages[i]),
                        scope=ClaimScope.EDITION,
                        order=8,
                    )
                )
            if role:
                claims.append(
                    _claim(
                        name,
                        identity,
                        ClaimKind.CONTRIBUTOR,
                        "Other Contributor"
                        if variant_conflict and i
                        else "Bea Contributor",
                        scope=ClaimScope.WORK,
                        role=role,
                        order=3,
                    )
                )
            if subtitle is not None:
                claims.append(
                    _claim(
                        name,
                        identity,
                        ClaimKind.SUBTITLE,
                        subtitle,
                        scope=ClaimScope.EDITION,
                        applicability="ebook",
                        order=4,
                    )
                )
            if additional_variant is not None:
                assert role is not None
                claims.append(
                    _claim(
                        name,
                        identity,
                        ClaimKind.CONTRIBUTOR,
                        additional_variant,
                        scope=ClaimScope.WORK,
                        role=role,
                        order=5,
                    )
                )
            source = _provider(name, identity, tuple(claims), authority=name)
            if second_work and second_work_source in {None, i}:
                other = identity + "-other"
                source = ProviderObservation(
                    name,
                    ProviderStatus.CANDIDATES,
                    (),
                    (
                        *source.candidates,
                        ProviderCandidate(
                            other,
                            "other-work",
                            tuple(
                                sorted(
                                    (
                                        *(
                                            _claim(
                                                name,
                                                other,
                                                c.kind,
                                                second_work_title
                                                if c.kind is ClaimKind.TITLE
                                                and second_work_title is not None
                                                # All claims above carry literal text.
                                                else cast(str, c.value),
                                                scope=c.scope,
                                                role=c.role,
                                                order=c.raw_order,
                                                applicability=c.applicability,
                                            )
                                            for c in claims
                                            if second_work_authors is None
                                            or c.kind is not ClaimKind.CREATOR
                                        ),
                                        *(
                                            _claim(
                                                name,
                                                other,
                                                ClaimKind.CREATOR,
                                                author_name,
                                                scope=ClaimScope.WORK,
                                                role="author",
                                                order=1 + author_index,
                                            )
                                            for author_index, author_name in enumerate(
                                                second_work_authors or ()
                                            )
                                        ),
                                    ),
                                    key=lambda claim: claim.raw_order,
                                )
                            ),
                            (),
                        ),
                    ),
                    authority=name,
                )
            source = qualify_provider_observation(
                source,
                MetadataLookup(
                    ProviderQueryKind.ISBN,
                    tuple(local),
                    matched_family=lane.matched_family,
                ),
            )
            lanes.append(ProviderLaneResult(lane, source.status, source.candidates))
        providers.append(provider_observation(name, tuple(lanes), authority=name))
    if failed:
        providers.append(
            ProviderObservation(
                "unavailable_source",
                ProviderStatus.UNAVAILABLE,
                (),
                (),
                authority="google_books",
            )
        )
    return _report(
        fields=fields,
        local_claims=tuple(local),
        providers=tuple(reversed(providers) if reverse else providers),
    )


def complete_title_work(
    repository,
    report: MetadataReport,
    mode="automatic",
    safety=None,
    before_projection=None,
    successor_of: MetadataReport | None = None,
):
    """Finish an actual synthetic scan and retain its projection for owner recovery."""
    from mechanical_librarian.application.catalogue import CatalogueEntry
    from mechanical_librarian.domain.preparation_presentation import PreparationTrigger

    case_id, proposal = publish_title_case(
        repository, report, mode, safety, successor_of
    )
    repository.request_review_scan(
        report.target.connection,
        report.target.library,
        "lib-1",
        "f" * 64,
        10,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )
    discovery = repository.claim_review_pipeline_action(11)
    assert discovery is not None and discovery.stage == "discovery"
    entry = CatalogueEntry(
        report.target.connection,
        report.target.library,
        "lib-1",
        report.target.item,
        1,
        "Example Title",
        ("Ada Author",),
        True,
        False,
        "singular-supported",
        report.file.identity,
        "/synthetic.epub",
        "epub",
        "books",
    )
    repository.complete_review_discovery(discovery, 1, "a" * 64, (entry,), 12)
    for at, stage, output in (
        (13, "extraction", report.report_id),
        (15, "provider", None),
        (17, "proposal", proposal.proposal_set_id),
        (19, "admission", case_id),
        (21, "projection", None),
    ):
        action = repository.claim_review_pipeline_action(at)
        assert action is not None and action.stage == stage
        if stage == "projection":
            if before_projection is not None:
                before_projection()
            repository.persist_shadow_outcome(case_id, at, staged_action=action)
        repository.advance_review_pipeline_action(action, output, at + 1)
    assert repository.claim_review_pipeline_action(23) is None
    return case_id, proposal


def replace_title_presentation(repository, mode: str):
    """Exercise retained work after its original visible preparation run is gone."""
    from mechanical_librarian.application.catalogue import CatalogueEntry
    from mechanical_librarian.domain.preparation_presentation import PreparationTrigger

    if mode == "retained":
        return None
    current = repository.preparation_presentation(24)
    assert current is not None
    if mode == "dismissed":
        repository.dismiss_preparation_presentation(current.run_id, 24)
        assert repository.preparation_presentation(24) is None
        return None
    assert mode in {"unrelated_active", "unrelated_terminal"}
    repository.request_review_scan(
        "primary",
        "other",
        "lib-other",
        "f" * 64,
        24,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )
    discovery = repository.claim_review_pipeline_action(25)
    assert discovery is not None and discovery.stage == "discovery"
    entry = CatalogueEntry(
        "primary",
        "other",
        "lib-other",
        "other-item",
        1,
        "Unrelated work",
        (),
        True,
        False,
        "singular-supported",
        "b" * 64,
        "/unrelated.epub",
        "epub",
        "books",
    )
    repository.complete_review_discovery(discovery, 1, "b" * 64, (entry,), 26)
    action = repository.claim_review_pipeline_action(27)
    assert action is not None and action.stage == "extraction"
    if mode == "unrelated_terminal":
        repository.fail_review_pipeline_action(action, "failed", False, 28)
        assert repository.claim_review_pipeline_action(29) is None
        return None
    return action
