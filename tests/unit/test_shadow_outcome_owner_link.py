"""The live automatic policy's rich fields are shadow-first under a link (#1477).

`_rich_field_outcome` is where every rich destination (series, genres, tags,
description, ISBN, ASIN, subtitle fill) gets its automatic disposition, and so
where `automatic_decisions` rows come from. A projected value that cites only
records the owner's link or its anchor reached abstains there with
`owner_link_unqualified` and ADR-0092's would-admit note; the same value
without that basis is a candidate, and Ask is untouched. A list is such a
value too when one of its members only those records support (#2331).
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from mechanical_librarian.domain.metadata_policy import DEFAULT_OPTIONS
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
    OwnerLinkFacts,
    ProviderCandidate,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
)
from mechanical_librarian.domain.proposal_set import owner_link_reached
from mechanical_librarian.domain.reviewer_decision_summary import owner_link_only
from mechanical_librarian.domain.rich_metadata_preview import RichFieldPreview
from mechanical_librarian.domain.shadow_outcome import (
    OWNER_LINK_WOULD_ADMIT_RULE,
    _rich_field_outcome,
)
from tests.support.owner_links import WORK_LINK, link_lane, linked_candidate
from tests.support.proposal_evidence import (
    _claim,
    _target_work_candidate,
    _target_work_report,
)

_CANDIDATE = "alternative_" + "a" * 64
_CITATION = "hardcover_" + "b" * 64
_RICH = [
    ("series", "series"),
    ("genres", "genres"),
    ("tags", "tags"),
    ("description_fill", "description"),
    ("isbn_form", "isbn"),
    ("asin", "asin"),
    ("subtitle", "subtitle"),
]


def _outcome(category: str, destination: str, *, policy: str, link_only: bool):
    preview = RichFieldPreview(
        category,
        DEFAULT_OPTIONS[category],
        "empty",
        None,
        "projected",
        ["Value"],
        None,
        source_candidate_id=_CANDIDATE,
        source_evidence_references=(_CITATION,),
    )
    return _rich_field_outcome(
        preview,
        category=category,
        destination=destination,
        policy_destination=policy,
        proposal_id="review_proposal_" + "c" * 64,
        catalogue_sha256="d" * 64,
        link_only=link_only,
    )


@pytest.mark.parametrize(("category", "destination"), _RICH)
def test_a_link_only_rich_value_is_not_decided_and_names_its_alternative(
    category: str, destination: str
) -> None:
    gated = _outcome(category, destination, policy="automatic", link_only=True)
    assert (gated.disposition, gated.reason_code) == (
        "abstention",
        "owner_link_unqualified",
    )
    assert gated.candidate_id is None
    assert gated.would_admit == _CANDIDATE
    assert gated.to_data()["would_admit"] == {
        "alternative_reference": _CANDIDATE,
        "rule": OWNER_LINK_WOULD_ADMIT_RULE,
    }
    # Control: the same projected value with an ordinary basis decides.
    control = _outcome(category, destination, policy="automatic", link_only=False)
    assert (control.disposition, control.candidate_id) == ("candidate", _CANDIDATE)
    assert control.would_admit is None
    assert control.outcome_id != gated.outcome_id


@pytest.mark.parametrize("policy", ["ask", "ignore"])
def test_the_gate_leaves_every_other_destination_as_it_was(policy: str) -> None:
    gated = _outcome("genres", "genres", policy=policy, link_only=True)
    plain = _outcome("genres", "genres", policy=policy, link_only=False)
    assert gated == plain
    assert gated.would_admit is None


def _tags(
    candidate: ProviderCandidate, provider: str, tags: tuple[str, ...]
) -> ProviderCandidate:
    return replace(
        candidate,
        claims=candidate.claims
        + tuple(
            _claim(
                provider,
                candidate.identity,
                ClaimKind.TAG,
                tag,
                scope=ClaimScope.WORK,
                order=index + 20,
            )
            for index, tag in enumerate(tags)
        ),
    )


def _tagged_report(own: tuple[str, ...], linked: tuple[str, ...]) -> MetadataReport:
    """The item's own record, and the record only its work link kept."""
    base = _target_work_report(
        (
            (
                "catalogue",
                "hardcover",
                (
                    _tags(
                        _target_work_candidate("catalogue", "own-1", "work-1"),
                        "catalogue",
                        own,
                    ),
                ),
                True,
            ),
        )
    )
    kept = _tags(
        linked_candidate(
            "open_library", "open-library-edition-1", "open-library-work-OL1W"
        ),
        "open_library",
        linked,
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
        providers=(*base.providers, link),
        owner_link=OwnerLinkFacts(
            "ebook", "work", "open_library", WORK_LINK.identity, "admitted"
        ),
    )


_MEMBER_CASES = [
    # Only the link's record holds "Link Tag": the list is left to the owner.
    (("Own Tag",), ("Link Tag",), ["Own Tag", "Link Tag"], None, True),
    # The owner already has it, spelled otherwise: it is not the link's.
    (("Own Tag",), ("Link Tag",), ["Own Tag", "Link Tag"], ["LINK TAG"], False),
    # A member no cited claim states is derived, not the link's.
    (("Own Tag",), ("own tag",), ["Own Tag", "Unclaimed Tag"], None, False),
    # The item's own record states it in another case, so it is supported.
    (("Own Tag", "LINK TAG"), ("Link Tag",), ["Own Tag", "Link Tag"], None, False),
]


@pytest.mark.parametrize(
    ("own", "linked", "value", "current", "expected"),
    _MEMBER_CASES,
    ids=[
        "link_only_member",
        "member_already_current",
        "member_without_a_cited_claim",
        "case_variant_own_support",
    ],
)
def test_a_list_member_only_the_link_supports_makes_the_value_link_only(
    own: tuple[str, ...],
    linked: tuple[str, ...],
    value: list[str],
    current: list[str] | None,
    expected: bool,
) -> None:
    """#2331: a tag union citing an ordinary record still carries the link's."""
    report = _tagged_report(own, linked)
    tags = {
        claim.reference: owner_link_reached(report, provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
        for claim in candidate.claims
        if claim.kind is ClaimKind.TAG
    }
    assert set(tags.values()) == {None, "owner_link"}
    references = tuple(tags)
    assert (
        owner_link_only(report, references, TargetDestination.TAGS, value, current)
        is expected
    )
    # Without the value only the whole-value rule reads, as before: the
    # union cites an ordinary record, and the link's own claims alone qualify.
    assert owner_link_only(report, references) is False
    linked_only = tuple(key for key, reach in tags.items() if reach is not None)
    assert owner_link_only(report, linked_only) is True
    # A value whose members are not text (series) keeps that rule alone.
    assert (
        owner_link_only(
            report,
            references,
            TargetDestination.SERIES,
            [{"name": "Link Tag", "sequence": None}],
            None,
        )
        is False
    )
