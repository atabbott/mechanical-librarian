"""A Hardcover listed-edition cover binds by work identity alone.

#1380 (S15) and ADR-0096: a cover read from an accepted book's edition list
binds to that book's work identity alone, and its only eligible outcome is
ADR-0096's title-and-creator work match. #1355 (S8) records it through the same
level seam and reasons as every other unverified record: at `identifier` the
outcome stays `unknown`, and at a configured level as wide as the one met it is
`title_creator_work_match`.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import cast
from unittest import mock

import pytest

from mechanical_librarian.application import cover_identity
from mechanical_librarian.application.cover_identity import (
    CLASSIFIER_REFERENCE,
    _classify_sources,
    classify_cover_identity,
)
from mechanical_librarian.application.cover_packets import prepare_cover_packet
from mechanical_librarian.domain import proposal_set
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverContext,
    CoverContextField,
    CoverDesignation,
    CoverProvenance,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    Comparison,
    FieldState,
    FileFacts,
    IdentifierRelation,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidenceKind,
    ProviderLaneCandidate,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    provider_lane_candidate_reference,
)
from mechanical_librarian.domain.work_identity_levels import (
    WorkIdentityLevel,
    level_admission,
)
from tests.support.cover_producers import _preview

_BOOK = "hardcover-work-0000000007"
_EDITION = "hardcover-edition-0000000099"
_ISBN_EDITION = "hardcover-edition-0000000005"


def _listed_source(
    index: int = 3, *, edition: str = _EDITION, work: str = _BOOK
) -> CoverSource:
    return CoverSource(
        cover_source_id(CoverSourceKind.HARDCOVER, f"hardcover:listed:{index}"),
        CoverSourceKind.HARDCOVER,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(
            f"listed-{index}".encode(), _preview(index), "image/png", 400, 600
        ),
        provenance=CoverProvenance(
            "hardcover",
            CoverDesignation.LISTED_EDITION,
            work,
            edition,
            (CoverContext(CoverContextField.LANGUAGE, "en"),),
        ),
    )


def _default_source(index: int = 4) -> CoverSource:
    return CoverSource(
        cover_source_id(CoverSourceKind.HARDCOVER, f"hardcover:work:{index}"),
        CoverSourceKind.HARDCOVER,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(
            f"default-{index}".encode(), _preview(index), "image/png", 400, 600
        ),
        provenance=CoverProvenance("hardcover", CoverDesignation.DEFAULT, _BOOK),
    )


def _claim(
    kind: ClaimKind,
    value: str,
    *,
    raw_order: int = 0,
    scope: ClaimScope = ClaimScope.WORK,
    state: FieldState = FieldState.VALID,
    links: tuple[object, ...] = (),
) -> SimpleNamespace:
    return SimpleNamespace(
        kind=kind,
        value=value,
        raw_order=raw_order,
        scope=scope,
        state=state,
        links=links,
        role=None,
    )


def _candidate(
    title: str | None = "Synthetic Title",
    creators: tuple[str, ...] = ("Ada Author",),
    *,
    identity: str = _BOOK,
    creator_links: tuple[object, ...] = (),
    evidence: tuple[object, ...] = (),
    extra: tuple[SimpleNamespace, ...] = (),
) -> SimpleNamespace:
    claims = (
        *(() if title is None else (_claim(ClaimKind.TITLE, title),)),
        *(
            _claim(ClaimKind.CREATOR, value, raw_order=index + 1, links=creator_links)
            for index, value in enumerate(creators)
        ),
        *extra,
    )
    return SimpleNamespace(
        identity=identity, work_identity=_BOOK, claims=claims, evidence=evidence
    )


def _target(
    title: str = "Synthetic Title", authors: tuple[str, ...] | None = ("Ada Author",)
) -> TargetFacts:
    fields = []
    for destination in TargetDestination:
        if destination is TargetDestination.TITLE:
            fields.append(TargetField(destination, TargetFieldState.VALUE, title))
        elif destination is TargetDestination.AUTHORS and authors is not None:
            fields.append(TargetField(destination, TargetFieldState.VALUE, authors))
        else:
            fields.append(TargetField(destination, TargetFieldState.MISSING))
    return TargetFacts("synthetic", "books", "item", tuple(fields))


def _report(
    *candidates: SimpleNamespace,
    target: TargetFacts | None = None,
    identifier_evidence: tuple[object, ...] = (),
    lanes: tuple[object, ...] = (),
    local_claims: tuple[object, ...] = (),
) -> MetadataReport:
    # A duck-typed stand-in: the classifier reads only these members.
    return cast(
        "MetadataReport",
        SimpleNamespace(
            audio=None,
            target=_target() if target is None else target,
            providers=(
                SimpleNamespace(
                    provider="hardcover",
                    candidates=candidates,
                    query_kind=ProviderQueryKind.DISCOVERY,
                    lanes=lanes,
                    identity_refused_candidates=(),
                    identity_refused_truncated=0,
                ),
            ),
            identifier_evidence=identifier_evidence,
            local_claims=local_claims,
            owner_link=None,
        ),
    )


def _identifier(relation: IdentifierRelation, identity: str = _BOOK) -> object:
    return SimpleNamespace(
        provider="hardcover",
        candidate_identity=identity,
        work_identity=_BOOK,
        relation=relation,
        reference=f"identifier-{relation.value}",
    )


_IDENTIFIER = WorkIdentityLevel.IDENTIFIER
_MET_EXACT = ["work_identity_level_met", "work_identity:title_and_creator_exact"]
_MET_WIDE = ["work_identity_level_met", "work_identity:title_and_creator"]


def _classify(
    report: MetadataReport,
    sources: tuple[CoverSource, ...],
    level: WorkIdentityLevel = _IDENTIFIER,
) -> tuple[str, list[str], list[str]]:
    return _classify_sources(report, sources, level)


def test_a_listed_edition_binds_by_the_book_alone_at_the_exact_level() -> None:
    assert _classify(_report(_candidate()), (_listed_source(),)) == (
        "unknown",
        _MET_EXACT,
        [],
    )
    for level in (
        WorkIdentityLevel.TITLE_AND_CREATOR_EXACT,
        WorkIdentityLevel.TITLE_AND_CREATOR,
    ):
        assert _classify(_report(_candidate()), (_listed_source(),), level) == (
            "title_creator_work_match",
            _MET_EXACT,
            [],
        )


def test_a_listed_edition_records_the_wider_level_it_meets() -> None:
    report = _report(
        _candidate("Synthetic Title: A Novel", ("Ada Author",)),
        target=_target(authors=("Ada Author", "Bea Author")),
    )
    assert _classify(report, (_listed_source(),)) == ("unknown", _MET_WIDE, [])
    # The exact level does not reach a record met only at the widest level.
    assert _classify(
        report, (_listed_source(),), WorkIdentityLevel.TITLE_AND_CREATOR_EXACT
    ) == ("unknown", _MET_WIDE, [])
    assert _classify(
        report, (_listed_source(),), WorkIdentityLevel.TITLE_AND_CREATOR
    ) == ("title_creator_work_match", _MET_WIDE, [])


def test_a_listed_edition_by_a_different_creator_is_refused() -> None:
    report = _report(_candidate(creators=("Different Author",)))
    for level in WorkIdentityLevel:
        assert _classify(report, (_listed_source(),), level) == (
            "unknown",
            ["work_identity_level_refused"],
            [],
        )


@pytest.mark.parametrize(
    ("target_title", "record_title"),
    (
        ("Synthetic Title", "Synthetic Title: The Complete Trilogy"),
        ("Synthetic Title: The Complete Trilogy", "Synthetic Title"),
    ),
    ids=("collection_record", "collection_target"),
)
def test_a_listed_edition_of_an_omnibus_against_a_volume_is_refused(
    target_title: str, record_title: str
) -> None:
    report = _report(_candidate(record_title), target=_target(target_title))
    with mock.patch.object(
        proposal_set, "level_admission", wraps=level_admission
    ) as call:
        assert _classify(
            report, (_listed_source(),), WorkIdentityLevel.TITLE_AND_CREATOR
        ) == ("unknown", ["work_identity_level_refused"], [])
    assert call.call_args.kwargs["omnibus_against_volume"] is True


def test_a_contradicted_listed_edition_cannot_be_chosen() -> None:
    disagreement = SimpleNamespace(outcome=Comparison.DISAGREEMENT)
    report = _report(_candidate(creator_links=(disagreement,)))
    for level in WorkIdentityLevel:
        assert _classify(report, (_listed_source(),), level) == (
            "unknown",
            [
                "retained_creator_or_contributor_disagreement",
                "work_identity_level_refused",
            ],
            [],
        )


def test_a_creator_the_file_names_does_not_contradict_a_listed_edition() -> None:
    """One disagreeing link does not outweigh a creator the file itself states."""
    disagreement = SimpleNamespace(outcome=Comparison.DISAGREEMENT)
    stated = SimpleNamespace(
        kind=ClaimKind.CREATOR, observed="Ada Author", canonical="Ada Author"
    )
    report = _report(_candidate(creator_links=(disagreement,)), local_claims=(stated,))
    _outcome, reasons, _evidence = _classify(report, (_listed_source(),))
    assert "retained_creator_or_contributor_disagreement" not in reasons


def test_a_listed_edition_keeps_the_existing_conflicts() -> None:
    contradicted = _candidate(
        evidence=(
            SimpleNamespace(
                kind=ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION,
                links=(),
            ),
        )
    )
    assert _classify(_report(contradicted), (_listed_source(),)) == (
        "conflict",
        ["edition_work_contradiction"],
        [],
    )
    unrelated = _report(
        _candidate(),
        identifier_evidence=(_identifier(IdentifierRelation.UNRELATED),),
    )
    assert _classify(
        unrelated, (_listed_source(),), WorkIdentityLevel.TITLE_AND_CREATOR
    ) == (
        "conflict",
        ["unrelated_identifier"],
        ["identifier-unrelated"],
    )


def test_a_listed_edition_is_never_verified_or_plausible() -> None:
    agreement = SimpleNamespace(outcome=Comparison.AGREEMENT)
    edition = _candidate(
        identity=_ISBN_EDITION,
        extra=(_claim(ClaimKind.TITLE, "Synthetic Title", links=(agreement,)),),
    )
    lane = SimpleNamespace(
        kind=ProviderQueryKind.ISBN,
        candidates=(
            SimpleNamespace(edition_identity=_ISBN_EDITION, work_identity=_BOOK),
        ),
    )
    report = _report(
        edition,
        _candidate(),
        identifier_evidence=(
            _identifier(IdentifierRelation.ACCEPTED, _ISBN_EDITION),
            _identifier(IdentifierRelation.ACCEPTED),
        ),
        lanes=(lane,),
    )
    outcome, reasons, _evidence = _classify(report, (_listed_source(),))
    assert (outcome, reasons) == ("unknown", _MET_EXACT)


def test_the_strictest_level_of_one_books_candidates_is_recorded() -> None:
    report = _report(
        _candidate("Synthetic Title: A Novel", identity=_ISBN_EDITION),
        _candidate(),
    )
    assert _classify(report, (_listed_source(),))[1] == _MET_EXACT


def test_a_target_with_no_author_refuses_a_listed_edition() -> None:
    report = _report(_candidate(), target=_target(authors=None))
    assert _classify(
        report, (_listed_source(),), WorkIdentityLevel.TITLE_AND_CREATOR
    ) == ("unknown", ["work_identity_level_refused"], [])


def test_only_the_stored_target_authors_and_valid_work_claims_reach_the_call() -> None:
    record = _candidate(
        creators=("Ada Author", "Ada Author"),
        extra=(
            _claim(ClaimKind.CREATOR, "Edition Person", scope=ClaimScope.EDITION),
            _claim(ClaimKind.CREATOR, "Unparsed Person", state=FieldState.UNSUPPORTED),
            _claim(ClaimKind.TITLE, "Edition Title", scope=ClaimScope.EDITION),
        ),
    )
    report = _report(record, target=_target(authors=("Author, Ada",)))
    with mock.patch.object(
        proposal_set, "level_admission", wraps=level_admission
    ) as call:
        assert _classify(report, (_listed_source(),))[1] == [
            "work_identity_level_refused"
        ]
    assert call.call_args.args[1:] == (
        "Synthetic Title",
        ("Author, Ada",),
        "Synthetic Title",
        ("Ada Author",),
    )
    assert call.call_args.kwargs == {
        "omnibus_against_volume": False,
        "contradicted": False,
        "fold_initials": True,
    }


def test_a_mixed_candidate_keeps_its_other_sources_outcome() -> None:
    verified = _report(
        _candidate(),
        identifier_evidence=(_identifier(IdentifierRelation.ACCEPTED),),
    )
    assert _classify(verified, (_default_source(), _listed_source()))[:2] == (
        "verified_work_match",
        ["accepted_or_associated_work_identifier"],
    )
    unbound_default = _report(_candidate(title="Other Title"))
    assert _classify(unbound_default, (_default_source(), _listed_source())) == (
        "unknown",
        ["retained_title_evidence_insufficient", "work_identity_level_refused"],
        [],
    )


def test_a_mixed_candidate_takes_a_listed_editions_conflict() -> None:
    report = _report(
        _candidate(),
        _candidate(identity=_ISBN_EDITION),
        identifier_evidence=(
            _identifier(IdentifierRelation.ACCEPTED),
            _identifier(IdentifierRelation.UNRELATED, _ISBN_EDITION),
        ),
    )
    assert _classify(report, (_default_source(), _listed_source()))[:2] == (
        "conflict",
        ["unrelated_identifier"],
    )


def test_a_mixed_candidate_takes_a_listed_records_level_contradiction() -> None:
    """Beside another source, a listed edition's record still refuses the
    level when it contradicts, as any conflict or contradiction wins (S8;
    reviewer observation 4)."""
    exact = CoverSource(
        cover_source_id(CoverSourceKind.HARDCOVER, "hardcover:edition:8"),
        CoverSourceKind.HARDCOVER,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(b"edition-8", _preview(8), "image/png", 400, 600),
        provenance=CoverProvenance(
            "hardcover", CoverDesignation.EXACT_EDITION, _BOOK, _EDITION
        ),
    )
    disagreement = (SimpleNamespace(outcome=Comparison.DISAGREEMENT),)
    plain = _report(_candidate(identity=_EDITION), _candidate(identity=_ISBN_EDITION))
    contradicting = _report(
        _candidate(identity=_EDITION),
        _candidate(identity=_ISBN_EDITION, creator_links=disagreement),
    )
    wide = WorkIdentityLevel.TITLE_AND_CREATOR
    # Without a contradiction, the edition's own record meets the level.
    assert _classify(plain, (exact, _listed_source()), wide)[0] == (
        "title_creator_work_match"
    )
    # Only the listed edition binds the contradicting record; it still wins.
    assert _classify(contradicting, (exact,), wide)[0] == "title_creator_work_match"
    assert _classify(contradicting, (exact, _listed_source()), wide) == (
        "unknown",
        ["retained_title_evidence_insufficient", "work_identity_level_refused"],
        [],
    )


def test_the_classifier_reference_names_the_listed_edition_rule() -> None:
    assert (
        "listed-edition-work-identity-binding:level-outcome"
        in cover_identity._CLASSIFIER_RULES
    )
    assert CLASSIFIER_REFERENCE == cover_identity._CLASSIFIER_REFERENCE


def _isbn_lane_report(source: CoverSource, *more: CoverSource) -> MetadataReport:
    isbn = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780306406157",
        canonical="9780306406157",
        excerpt="ISBN 9780306406157",
        applicability="unknown",
        checksum="valid_isbn_13",
        applicability_basis="unlabelled",
    )
    book = ProviderCandidate(
        _BOOK,
        _BOOK,
        (
            ProviderClaim.create(
                provider="hardcover",
                candidate=_BOOK,
                kind=ClaimKind.TITLE,
                value="Synthetic Title",
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
            ),
            ProviderClaim.create(
                provider="hardcover",
                candidate=_BOOK,
                kind=ClaimKind.CREATOR,
                value="Ada Author",
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                role="author",
                raw_order=1,
            ),
        ),
    )
    lane_identity = "lane_" + "a" * 64
    lane = ProviderLaneObservation(
        lane_identity,
        ProviderQueryKind.ISBN,
        ProviderStatus.CANDIDATES,
        (isbn.reference,),
        "9780306406157",
        (
            ProviderLaneCandidate(
                provider_lane_candidate_reference(
                    "hardcover", lane_identity, _BOOK, _BOOK
                ),
                _BOOK,
                _BOOK,
            ),
        ),
    )
    return MetadataReport.create(
        target=_target(),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(isbn,),
        local_reasons=("package_metadata_creator",),
        providers=(
            ProviderObservation(
                "hardcover",
                ProviderStatus.CANDIDATES,
                (isbn.reference,),
                (book,),
                ProviderQueryKind.ISBN,
                "hardcover",
                lanes=(lane,),
            ),
        ),
        cover_sources=(source, *more),
    )


def test_a_listed_edition_report_binds_its_packet_and_identity_documents() -> None:
    """The dry proof: the packet's projection and the identity's agree."""
    source = _listed_source(11)
    payload = _preview(11)
    report = _isbn_lane_report(source)
    packet = prepare_cover_packet(report.to_json(), lambda *_: payload)
    images = tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )
    document = json.loads(packet.document)
    (candidate,) = document["candidates"]
    assert [value["designation"] for value in candidate["provenance"]] == [
        "related_edition"
    ]
    identity = json.loads(
        classify_cover_identity(
            report.to_json(),
            packet.document,
            images,
            read_preview=lambda *_: payload,
            work_identity_level=WorkIdentityLevel.IDENTIFIER,
        ).document
    )
    (row,) = identity["candidates"]
    assert row["outcome"] == "unknown"
    assert row["reasons"] == sorted(_MET_EXACT)
    assert identity["work_identity_level"] == "identifier"


# --- #1477 S26: a cover only the owner's link or its anchor reached ----------


@pytest.mark.parametrize(
    ("reached", "expected"),
    [
        pytest.param(("owner_link",), "owner_link_match", id="link-record"),
        pytest.param(("owner_link_anchor",), "owner_link_anchor_match", id="anchor"),
        # The linked record's own cover beside an anchor-only one.
        pytest.param(
            ("owner_link_anchor", "owner_link"), "owner_link_match", id="both"
        ),
    ],
)
def test_a_cover_only_the_link_reached_has_its_own_outcome(
    reached: tuple[str, ...], expected: str
) -> None:
    identities = (_ISBN_EDITION, _EDITION)[: len(reached)]
    by_identity = dict(zip(identities, reached, strict=True))
    report = _report(*(_candidate(identity=value) for value in identities))
    sources = tuple(
        CoverSource(
            cover_source_id(CoverSourceKind.HARDCOVER, f"hardcover:link:{value}"),
            CoverSourceKind.HARDCOVER,
            CoverSourceState.RETRIEVED,
            CoverArtifact.create(value.encode(), _preview(7), "image/png", 400, 600),
            provenance=CoverProvenance(
                "hardcover", CoverDesignation.DEFAULT, _BOOK, value
            ),
        )
        for value in identities
    )
    with mock.patch.object(
        cover_identity,
        "owner_link_reached",
        side_effect=lambda _report, _provider, candidate: by_identity[
            candidate.identity
        ],
    ):
        assert _classify(report, sources) == (
            expected,
            ["owner_link_unqualified"],
            [],
        )
    # Control: one record another lane also kept classifies as before.
    with mock.patch.object(
        cover_identity,
        "owner_link_reached",
        side_effect=lambda _report, _provider, candidate: (
            None
            if candidate.identity == identities[0]
            else by_identity[candidate.identity]
        ),
    ):
        outcome, reasons, _evidence = _classify(report, sources)
    assert outcome not in {"owner_link_match", "owner_link_anchor_match"}
    assert "owner_link_unqualified" not in reasons


def test_the_classifier_reference_names_the_owner_link_rules() -> None:
    rules = cover_identity._CLASSIFIER_RULES
    assert (
        "owner-link-or-anchor-admitted-records-with-a-link-record:owner-link-match"
        in rules
    )
    assert "owner-link-anchor-admitted-records-only:owner-link-anchor-match" in rules
    assert not any(rule.endswith("plausible-owner-link-unqualified") for rule in rules)
