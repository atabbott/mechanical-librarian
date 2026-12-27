"""What a report carries about its owner link, and how readback replays it (#1477)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import pytest

from mechanical_librarian.application import cover_identity
from mechanical_librarian.application.cover_identity import _classify_sources
from mechanical_librarian.application.description_advice import (
    admit_staged_description,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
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
    FileFacts,
    LocalClaim,
    MetadataReport,
    OwnerLinkFacts,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    ReportValueError,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    owner_link_admission,
    owner_link_anchor_values,
    report_work_identity_context,
    work_discovery_lane_payloads,
)
from mechanical_librarian.domain.proposal_set import owner_link_records
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.cover_producers import _preview
from tests.support.description_advice import _DescriptionRepository
from tests.support.metadata_report_schemas import default_target_fields
from tests.support.owner_links import (
    LINKED_AUTHOR,
    LINKED_TITLE,
    link_lane,
    linked_candidate,
)

TITLE = "Local Title"
AUTHOR = "Local Author"
LINK_IDENTITY = "4321"
LINK_RECORD = "hardcover-work-0000004321"


def _fields() -> tuple[TargetField, ...]:
    return tuple(
        TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, (AUTHOR,))
        if field.destination is TargetDestination.AUTHORS
        else field
        for field in default_target_fields(TITLE)
    )


def _title_claim() -> LocalClaim:
    return LocalClaim.create(
        kind=ClaimKind.TITLE,
        observed=TITLE,
        canonical=TITLE,
        excerpt=TITLE,
        applicability="not_applicable",
        basis="target_metadata",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.WORK,
    )


def _report(
    facts: OwnerLinkFacts | None,
    *,
    lane_status: ProviderStatus | None = ProviderStatus.CANDIDATES,
) -> MetadataReport:
    candidate = linked_candidate("hardcover", "hardcover-edition-1", LINK_RECORD)
    providers: tuple[ProviderObservation, ...] = ()
    if lane_status is not None:
        kept = candidate if lane_status is ProviderStatus.CANDIDATES else None
        providers = (
            ProviderObservation(
                "hardcover",
                lane_status,
                (),
                () if kept is None else (kept,),
                ProviderQueryKind.LINK,
                authority="hardcover",
                lanes=(
                    link_lane("hardcover", LINK_IDENTITY, kept, status=lane_status),
                ),
            ),
        )
    return MetadataReport.create(
        target=TargetFacts("primary", "ebooks", "item-1", _fields()),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(_title_claim(),),
        local_reasons=("target_metadata",),
        providers=providers,
        owner_link=facts,
    )


def _facts(outcome: object = "admitted", **changes: object) -> OwnerLinkFacts:
    values: dict[str, object] = {
        "medium": "ebook",
        "scope": "work",
        "provider": "hardcover",
        "identity": LINK_IDENTITY,
        "outcome": outcome,
        "reason": None,
        "anchor": (LINKED_TITLE, (LINKED_AUTHOR,)) if outcome == "admitted" else None,
        **changes,
    }
    return OwnerLinkFacts(**values)  # type: ignore[arg-type]


def test_admitted_link_and_anchor_round_trip() -> None:
    report = _report(_facts())
    assert MetadataReport.from_json(report.to_json()) == report
    assert report.to_data()["owner_link"] == {
        "anchor": {"creators": [LINKED_AUTHOR], "title": LINKED_TITLE},
        "digest": report.owner_link.digest,  # type: ignore[union-attr]
        "identity": LINK_IDENTITY,
        "medium": "ebook",
        "outcome": "admitted",
        "provider": "hardcover",
        "reason": None,
        "runtime_confirmed": False,
        "scope": "work",
    }


def test_records_compare_with_the_anchor_not_the_local_values() -> None:
    report = _report(_facts())
    assert report_work_identity_context(report) == (LINKED_TITLE, (LINKED_AUTHOR,))
    unlinked = _report(None, lane_status=None)
    assert report_work_identity_context(unlinked) == (TITLE, (AUTHOR,))


def test_link_lane_admission_is_derived_not_stored() -> None:
    report = _report(_facts())
    assert owner_link_admission(report, "hardcover", "hardcover-edition-1") == (
        "owner_link"
    )
    assert owner_link_admission(report, "hardcover", "other") is None


def test_anchor_values_are_the_records_complete_work() -> None:
    candidate = linked_candidate("hardcover", "hardcover-edition-1", LINK_RECORD)
    assert owner_link_anchor_values(candidate) == (LINKED_TITLE, (LINKED_AUTHOR,))


def test_anchored_plan_asks_one_lane_with_the_anchor_or_none() -> None:
    claims = (_title_claim(),)
    (lane,) = work_discovery_lane_payloads(
        _fields(), claims, anchored=True, anchor=(LINKED_TITLE, (LINKED_AUTHOR,))
    )
    assert (lane.title, lane.authors, lane.anchor) == (
        LINKED_TITLE,
        (LINKED_AUTHOR,),
        True,
    )
    assert lane.input_references == (claims[0].reference,)
    assert work_discovery_lane_payloads(_fields(), claims, anchored=True) == ()


@pytest.mark.parametrize(
    "outcome",
    [
        pytest.param("missing", id="missing"),
        pytest.param("merged", id="merged-without-identity-diagnostic"),
    ],
)
def test_not_found_outcomes_replay_against_the_lanes(outcome: str) -> None:
    if outcome == "missing":
        report = _report(_facts("missing"), lane_status=ProviderStatus.NO_MATCH)
        assert MetadataReport.from_json(report.to_json()) == report
    else:
        with pytest.raises(ReportValueError, match="outcome does not replay"):
            _report(_facts("merged"), lane_status=ProviderStatus.NO_MATCH)


@pytest.mark.parametrize(
    ("facts", "lane_status", "message"),
    [
        pytest.param(None, ProviderStatus.CANDIDATES, "no owner link", id="no-link"),
        pytest.param(
            _facts("missing"),
            ProviderStatus.CANDIDATES,
            "outcome does not replay",
            id="missing-with-record",
        ),
        pytest.param(
            _facts("admitted", anchor=("Other Title", (LINKED_AUTHOR,))),
            ProviderStatus.CANDIDATES,
            "anchor does not replay",
            id="anchor-not-from-record",
        ),
        pytest.param(
            _facts("source_disabled"),
            ProviderStatus.NO_MATCH,
            "outcome does not replay",
            id="disabled-with-lane",
        ),
        pytest.param(
            _facts("medium_changed"),
            None,
            "medium is inconsistent",
            id="medium-unchanged",
        ),
        pytest.param(
            _facts("unavailable"),
            ProviderStatus.NO_MATCH,
            "outcome does not replay",
            id="unavailable-answered",
        ),
    ],
)
def test_owner_link_facts_must_replay(
    facts: OwnerLinkFacts | None, lane_status: ProviderStatus | None, message: str
) -> None:
    with pytest.raises(ReportValueError, match=message):
        _report(facts, lane_status=lane_status)


def test_a_disabled_source_reads_no_lane() -> None:
    report = _report(_facts("source_disabled"), lane_status=None)
    assert MetadataReport.from_json(report.to_json()).owner_link == report.owner_link


# Thirteen digits with a valid check digit outside 978 and 979 (#2452).
_EAN_EDITION: dict[str, object] = {
    "scope": "edition",
    "provider": None,
    "identity": "1234567890128",
}


# A Google Books work link is read by ISBN, so the same digits are no ISBN.
_EAN_GOOGLE_BOOKS_WORK: dict[str, object] = {
    "scope": "work",
    "provider": "google_books",
    "identity": "1234567890128",
}


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param(_EAN_EDITION, id="edition"),
        pytest.param(_EAN_GOOGLE_BOOKS_WORK, id="google-books-work"),
    ],
)
def test_an_ean_isbn_link_reads_not_an_isbn_and_no_lane(
    changes: dict[str, object],
) -> None:
    report = _report(_facts("not_an_isbn", **changes), lane_status=None)
    assert MetadataReport.from_json(report.to_json()).owner_link == report.owner_link


@pytest.mark.parametrize(
    ("outcome", "changes"),
    [
        pytest.param("not_an_isbn", {}, id="work-link"),
        pytest.param(
            "not_an_isbn",
            {"scope": "edition", "provider": None, "identity": "9780306406157"},
            id="isbn-edition",
        ),
        pytest.param("source_disabled", _EAN_EDITION, id="ean-disabled"),
        pytest.param("source_disabled", _EAN_GOOGLE_BOOKS_WORK, id="ean-work-disabled"),
    ],
)
def test_not_an_isbn_replays_only_for_an_ean_isbn_link(
    outcome: str, changes: dict[str, object]
) -> None:
    with pytest.raises(ReportValueError, match="outcome does not replay"):
        _report(_facts(outcome, **changes), lane_status=None)


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param({"outcome": "missing", "reason": "format"}, id="reason"),
        pytest.param({"outcome": "contradicted"}, id="no-reason"),
        pytest.param(
            {"outcome": "missing", "anchor": (LINKED_TITLE, (LINKED_AUTHOR,))},
            id="anchor-unadmitted",
        ),
        pytest.param(
            {"anchor": (LINKED_TITLE, tuple(f"Author {n}" for n in range(5)))},
            id="too-many-creators",
        ),
        pytest.param({"anchor": (LINKED_TITLE, ())}, id="no-creators"),
        pytest.param({"provider": None}, id="work-without-source"),
        pytest.param({"identity": "0123"}, id="identity-grammar"),
        pytest.param({"outcome": "found"}, id="outcome"),
        pytest.param(
            {"scope": "edition", "provider": None, "identity": "9780306406157"},
            id="anchor-edition-ok",
        ),
    ],
)
def test_owner_link_facts_are_closed(changes: dict[str, object]) -> None:
    if changes.get("scope") == "edition":
        assert _facts(**changes).provider is None
        return
    with pytest.raises(ReportValueError):
        _facts(**changes)


def test_a_changed_digest_is_refused_on_readback() -> None:
    document = _report(_facts()).to_data()
    owner_link = document["owner_link"]
    assert isinstance(owner_link, dict)
    owner_link["digest"] = "0" * 64
    from mechanical_librarian.domain.metadata_report import canonical_json

    with pytest.raises(ReportValueError):
        MetadataReport.from_json(canonical_json(document))


# --- Shadow-first (#1477, S26) ----------------------------------------------


def _linked_cover() -> CoverSource:
    return CoverSource(
        cover_source_id(CoverSourceKind.HARDCOVER, "hardcover:work:linked"),
        CoverSourceKind.HARDCOVER,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(b"linked", _preview(5), "image/png", 400, 600),
        provenance=CoverProvenance("hardcover", CoverDesignation.DEFAULT, LINK_RECORD),
    )


def test_a_report_holding_a_link_kept_record_says_so() -> None:
    assert owner_link_records(_report(_facts()))
    assert not owner_link_records(_report(None, lane_status=None))


def test_a_cover_only_the_link_kept_is_never_verified() -> None:
    report = _report(_facts())
    level = WorkIdentityLevel.TITLE_AND_CREATOR
    # The linked record's own cover: never verified (#1477, increment 2).
    assert _classify_sources(report, (_linked_cover(),), level) == (
        "owner_link_match",
        ["owner_link_unqualified"],
        [],
    )
    # Control: without the gate the same record reaches the ordinary rules.
    with mock.patch.object(cover_identity, "owner_link_reached", return_value=None):
        ungated = _classify_sources(report, (_linked_cover(),), level)
    assert "owner_link_unqualified" not in ungated[1]


@pytest.mark.parametrize(
    ("linked", "store_reads"),
    [
        pytest.param(True, 0, id="link-kept-record-abstains"),
        pytest.param(False, 1, id="unlinked-report-reads-advice"),
    ],
)
def test_automatic_description_admission_abstains_beside_a_link_kept_record(
    linked: bool, store_reads: int
) -> None:
    report = _report(_facts()) if linked else _report(None, lane_status=None)
    repository = _DescriptionRepository(report)
    action = SimpleNamespace(
        review_case_id="review_case_" + "0" * 64, report_id=report.report_id
    )
    admit_staged_description(cast("Any", repository), cast("Any", action))
    assert repository.store_reads == store_reads
