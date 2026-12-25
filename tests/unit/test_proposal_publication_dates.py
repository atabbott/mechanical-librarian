"""Canonical, independently corroborated publication facts."""

from dataclasses import replace
from typing import Any, cast

import httpx
import pytest

from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.domain.epub_inspection import DateEvent, DatePrecision
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    LocalClaim,
    MetadataReport,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderStatus,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import ProposalOutcome, evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from tests.support.hardcover_evidence import (
    hardcover_envelope,
    isbn_claim,
    isbn_lookup,
)
from tests.support.proposal_evidence import (
    _claim,
    _contradictory_publication_provider,
    _fields,
    _provider,
    _publication_local_isbn,
    _publication_provider,
    _report,
    _result,
)


def _local_date(value: str, precision: DatePrecision) -> LocalClaim:
    return LocalClaim.create(
        kind=ClaimKind.PUBLICATION_DATE,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability="not_applicable",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.EDITION,
        date_event=DateEvent.MANIFESTATION_PUBLICATION,
        date_precision=precision,
    )


def _publication(values: tuple[str, str], *, current_year: str | None = None):
    return evaluate_report(
        _report(
            fields=_fields(
                published_year=(
                    TargetField(
                        TargetDestination.PUBLISHED_YEAR,
                        TargetFieldState.VALUE,
                        current_year,
                    )
                    if current_year is not None
                    else TargetField(
                        TargetDestination.PUBLISHED_YEAR, TargetFieldState.MISSING
                    )
                ),
                published_date=TargetField(
                    TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING
                ),
            ),
            local_claims=(
                _publication_local_isbn(),
                _local_date(values[0], DatePrecision.DAY),
            ),
            providers=(
                _publication_provider(
                    "alpha", "alpha-edition", (values[0],), authority="hardcover"
                ),
                _publication_provider(
                    "beta", "beta-edition", (values[1],), authority="open_library"
                ),
            ),
        )
    )


def _wrong_work_publication_provider(
    name: str, authority: str, *, inverted: bool = False
):
    provider = _publication_provider(
        name, f"{name}-edition", ("2001-02-03",), authority=authority
    )
    candidate = provider.candidates[0]
    return replace(
        provider,
        candidates=(
            replace(
                candidate,
                claims=(
                    _claim(
                        name,
                        candidate.identity,
                        ClaimKind.TITLE,
                        "Example Book" if inverted else "Different Book",
                        scope=ClaimScope.WORK,
                    ),
                    _claim(
                        name,
                        candidate.identity,
                        ClaimKind.CREATOR,
                        "Example, Ada" if inverted else "Other Author",
                        scope=ClaimScope.WORK,
                        role="author",
                    ),
                    *candidate.claims,
                ),
            ),
        ),
    )


@pytest.mark.parametrize(
    "complete_identity", ("unavailable", "contradictory", "inverted")
)
def test_only_explicit_wrong_work_evidence_loses_publication_votes(
    complete_identity: str,
) -> None:
    providers = (
        (
            _wrong_work_publication_provider(
                "alpha", "hardcover", inverted=complete_identity == "inverted"
            ),
            _wrong_work_publication_provider(
                "beta", "open_library", inverted=complete_identity == "inverted"
            ),
        )
        if complete_identity != "unavailable"
        else (
            _publication_provider(
                "alpha", "alpha-edition", ("2001-02-03",), authority="hardcover"
            ),
            _publication_provider(
                "beta", "beta-edition", ("2001-02-03",), authority="open_library"
            ),
        )
    )
    report = _report(
        title="Example Book",
        fields=_fields(
            "Example Book",
            authors=TargetField(
                TargetDestination.AUTHORS,
                TargetFieldState.VALUE,
                ("Ada Example",),
            ),
            published_date=TargetField(
                TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING
            ),
        ),
        local_claims=(
            _publication_local_isbn(),
            _local_date("2001-02-03", DatePrecision.DAY),
        ),
        providers=providers,
    )

    result = _result(evaluate_report(report), TargetDestination.PUBLISHED_DATE)

    assert 2 == len(report.providers)
    assert (
        ProposalOutcome.INELIGIBLE
        if complete_identity == "contradictory"
        else ProposalOutcome.PROPOSE_CHANGE
    ) is result.outcome


def test_strongest_shared_year_month_and_day_are_one_canonical_date_fact() -> None:
    for values, expected, precision in (
        (("2001-02-03", "2001-02-03"), "2001-02-03", DatePrecision.DAY),
        (("2001-02-03", "2001-02-09"), "2001-02", DatePrecision.MONTH),
        (("2001-02-03", "2001-08-09"), "2001", DatePrecision.YEAR),
    ):
        proposal = _publication(values)
        date = _result(proposal, TargetDestination.PUBLISHED_DATE)
        year = _result(proposal, TargetDestination.PUBLISHED_YEAR)
        assert ProposalOutcome.PROPOSE_CHANGE is date.outcome
        assert expected == date.alternatives[0].value.value
        assert precision is date.alternatives[0].date_precision
        assert ProposalOutcome.INELIGIBLE is year.outcome
        assert () == year.alternatives
        assert ("redundant_publication_context",) == year.reasons


def test_an_agreeing_month_only_source_leaves_the_day_two_sources_state() -> None:
    report = _report(
        fields=_fields(
            published_date=TargetField(
                TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING
            )
        ),
        local_claims=(
            _publication_local_isbn(),
            _local_date("2001-02-03", DatePrecision.DAY),
        ),
        providers=tuple(
            _publication_provider(name, f"{name}-edition", (value,), authority=source)
            for name, value, source in (
                ("alpha", "2001-02-03", "hardcover"),
                ("beta", "2001-02-03", "open_library"),
                ("gamma", "2001-02", "google_books"),
            )
        ),
    )
    date = _result(evaluate_report(report), TargetDestination.PUBLISHED_DATE)
    assert ProposalOutcome.PROPOSE_CHANGE is date.outcome
    (alternative,) = date.alternatives
    assert ("2001-02-03", DatePrecision.DAY) == (
        alternative.value.value,
        alternative.date_precision,
    )


def _hardcover_edition(release_date: str):
    """One ISBN answer read by the Hardcover adapter, as production states it."""
    payload = hardcover_envelope(
        [
            {
                "id": 1,
                "book_id": 1,
                "isbn_13": "9780306406157",
                "release_date": release_date,
            }
        ],
        [{"id": 1}],
    )
    return replace(
        HardcoverMetadataProvider(
            "gamma",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(200, json=payload)
                )
            ),
            65_536,
        )
        .observe(isbn_lookup((isbn_claim(),)))
        .observation,
        authority="hardcover",
    )


@pytest.mark.parametrize(
    ("others", "expected", "precision"),
    (
        # Two other sources agree on the day, and Hardcover's year allows it.
        (("2001-06-09", "2001-06-09"), "2001-06-09", DatePrecision.DAY),
        (("2001-06-09", "2001-06-20"), "2001-06", DatePrecision.MONTH),
        # With one other source only the year has two authorities.
        (("2001-06-09",), "2001", DatePrecision.YEAR),
    ),
)
def test_hardcovers_january_first_resolves_an_ebook_date_as_a_year(
    others: tuple[str, ...], expected: str, precision: DatePrecision
) -> None:
    """The date rule is unchanged; Hardcover's January 1 is a year in it (#2218)."""
    report = _report(
        fields=_fields(
            published_date=TargetField(
                TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING
            )
        ),
        local_claims=(isbn_claim(), _local_date("2001-06-09", DatePrecision.DAY)),
        providers=(
            *(
                _publication_provider(
                    name, f"{name}-edition", (value,), authority=authority
                )
                for name, authority, value in zip(
                    ("alpha", "beta"),
                    ("google_books", "open_library"),
                    others,
                    strict=False,
                )
            ),
            _hardcover_edition("2001-01-01"),
        ),
    )
    date = _result(evaluate_report(report), TargetDestination.PUBLISHED_DATE)
    (alternative,) = date.alternatives
    assert (expected, precision) == (
        alternative.value.value,
        alternative.date_precision,
    )


def test_another_sources_january_first_stays_a_full_date() -> None:
    date = _result(
        _publication(("2001-01-01", "2001-01-01")), TargetDestination.PUBLISHED_DATE
    )
    assert ("2001-01-01", DatePrecision.DAY) == (
        date.alternatives[0].value.value,
        date.alternatives[0].date_precision,
    )


def test_a_january_first_report_replays_with_its_supplied_date() -> None:
    """The report and the reviewer's packet keep the text beside the year (#2218)."""
    report = _hardcover_work_date_report(recording=False, release_date="1999-01-01")
    assert MetadataReport.from_json(report.to_json()) == report
    proposal = evaluate_report(report)
    packet = ShadowReviewPacket.create(
        ReviewCase.create(proposal, report), proposal, report
    )
    assert ShadowReviewPacket.from_json(packet.to_json(), report) == packet
    (alternative,) = _result(proposal, TargetDestination.PUBLISHED_DATE).alternatives
    (fact,) = (
        cast("dict[str, Any]", citation["fact"])["fact"]
        for citation in packet.citations
        if citation["citation_id"] in alternative.evidence_references
    )
    assert ("1999", "year", "1999-01-01") == (
        fact["value"],
        fact["date_precision"],
        fact["date_lexical"],
    )


def test_local_and_fewer_than_two_distinct_provider_authorities_abstain() -> None:
    report = _report(
        fields=_fields(
            published_date=TargetField(
                TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING
            )
        ),
        local_claims=(
            _publication_local_isbn(),
            _local_date("2001-02", DatePrecision.MONTH),
        ),
        providers=(
            _publication_provider(
                "alpha", "alpha-edition", ("2001-02",), authority="hardcover"
            ),
            _publication_provider(
                "beta", "beta-edition", ("2001-02",), authority="hardcover"
            ),
        ),
    )
    assert (
        ProposalOutcome.INELIGIBLE
        is _result(evaluate_report(report), TargetDestination.PUBLISHED_DATE).outcome
    )


def test_provider_only_and_local_only_date_evidence_abstain() -> None:
    providers = (
        _publication_provider(
            "alpha", "alpha-edition", ("2001",), authority="hardcover"
        ),
        _publication_provider(
            "beta", "beta-edition", ("2001",), authority="open_library"
        ),
    )
    for local_claims, selected in (
        ((_publication_local_isbn(),), providers),
        (
            (_publication_local_isbn(), _local_date("2001", DatePrecision.YEAR)),
            providers[:1],
        ),
    ):
        report = _report(
            fields=_fields(
                published_date=TargetField(
                    TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING
                )
            ),
            local_claims=local_claims,
            providers=selected,
        )
        assert (
            ProposalOutcome.INELIGIBLE
            is _result(
                evaluate_report(report), TargetDestination.PUBLISHED_DATE
            ).outcome
        )


def test_current_year_is_canonical_published_date_context() -> None:
    proposal = _publication(("2001-02-03", "2001-08-09"), current_year="2001")
    date = _result(proposal, TargetDestination.PUBLISHED_DATE)
    assert ProposalOutcome.KEEP is date.outcome
    assert "2001" == date.alternatives[0].value.value


def test_a_full_date_in_the_current_year_refines_it() -> None:
    proposal = _publication(("2001-02-03", "2001-02-03"), current_year="2001")
    date = _result(proposal, TargetDestination.PUBLISHED_DATE)
    assert ProposalOutcome.PROPOSE_CHANGE is date.outcome
    assert ("unique_typed_candidate",) == date.reasons
    assert "2001-02-03" == date.alternatives[0].value.value


def test_a_day_the_other_sources_month_contradicts_still_leaves_the_year() -> None:
    proposal = evaluate_report(
        _report(
            fields=_fields(
                published_date=TargetField(
                    TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING
                )
            ),
            local_claims=(
                _publication_local_isbn(),
                _local_date("2001-02-03", DatePrecision.DAY),
            ),
            providers=(
                _publication_provider(
                    "alpha", "alpha-edition", ("2001-03",), authority="hardcover"
                ),
                _publication_provider(
                    "beta", "beta-edition", ("2001-03",), authority="open_library"
                ),
            ),
        )
    )
    date = _result(proposal, TargetDestination.PUBLISHED_DATE)
    assert ProposalOutcome.PROPOSE_CHANGE is date.outcome
    assert ("2001", DatePrecision.YEAR) == (
        date.alternatives[0].value.value,
        date.alternatives[0].date_precision,
    )


def test_work_and_incompatible_manifestation_dates_never_vote() -> None:
    work_only = _provider(
        "work",
        "work-edition",
        (),
        (
            ProviderEvidence(
                ProviderEvidenceKind.FIRST_PUBLICATION_DATE,
                "2001-02-03",
                ClaimScope.WORK,
            ),
        ),
        authority="hardcover",
    )
    for provider in (work_only, _contradictory_publication_provider()):
        proposal = evaluate_report(
            _report(
                fields=_fields(
                    published_date=TargetField(
                        TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING
                    )
                ),
                local_claims=(
                    _publication_local_isbn(),
                    _local_date("2001-02-03", DatePrecision.DAY),
                ),
                providers=(provider,),
            )
        )
        assert (
            ProposalOutcome.INELIGIBLE
            is _result(proposal, TargetDestination.PUBLISHED_DATE).outcome
        )


@pytest.mark.parametrize(
    ("providers", "reason"),
    (
        pytest.param(
            (
                _publication_provider(
                    "alpha", "alpha-edition", ("2001-02-03",), authority="hardcover"
                ),
                _publication_provider(
                    "beta", "beta-edition", ("2001-02-03",), authority="hardcover"
                ),
            ),
            "duplicate_authority",
            id="duplicate_authority",
        ),
        pytest.param(
            (
                _publication_provider(
                    "alpha", "alpha-edition", ("2001-02-03",), authority="hardcover"
                ),
                replace(
                    _publication_provider(
                        "beta",
                        "beta-edition",
                        ("2001-02-03",),
                        authority="open_library",
                    ),
                    status=ProviderStatus.UNAVAILABLE,
                    candidates=(),
                ),
            ),
            "failed_provider",
            id="failed_provider",
        ),
        pytest.param(
            (
                _publication_provider(
                    "alpha", "alpha-edition", ("2001-02-03",), authority="hardcover"
                ),
                _publication_provider(
                    "beta", "beta-edition", ("2002-02-03",), authority="open_library"
                ),
            ),
            "conflict",
            id="conflict",
        ),
    ),
)
def test_only_two_distinct_matching_provider_authorities_qualify(
    providers, reason: str
) -> None:
    report = _report(
        fields=_fields(
            published_date=TargetField(
                TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING
            )
        ),
        local_claims=(
            _publication_local_isbn(),
            _local_date("2001-02-03", DatePrecision.DAY),
        ),
        providers=providers,
    )
    assert reason
    assert (
        ProposalOutcome.INELIGIBLE
        is _result(evaluate_report(report), TargetDestination.PUBLISHED_DATE).outcome
    )


def test_offset_timestamp_normalizes_to_day_and_provider_order_replays() -> None:
    lexical = "2001-02-03T04:05:06-04:00"
    first = _publication_provider(
        "alpha", "alpha-edition", (lexical,), authority="hardcover"
    )
    second = _publication_provider(
        "beta", "beta-edition", (lexical,), authority="open_library"
    )
    fields = _fields(
        published_date=TargetField(
            TargetDestination.PUBLISHED_DATE, TargetFieldState.MISSING
        )
    )
    local_claims = (
        _publication_local_isbn(),
        _local_date("2001-02-03", DatePrecision.DAY),
    )
    forward = evaluate_report(
        _report(fields=fields, local_claims=local_claims, providers=(first, second))
    )
    reverse = evaluate_report(
        _report(fields=fields, local_claims=local_claims, providers=(second, first))
    )
    date = _result(forward, TargetDestination.PUBLISHED_DATE)
    assert ProposalOutcome.PROPOSE_CHANGE is date.outcome
    assert ("2001-02-03", DatePrecision.DAY) == (
        date.alternatives[0].value.value,
        date.alternatives[0].date_precision,
    )
    assert forward == reverse


def _hardcover_work_date_report(*, recording: bool, release_date: str | None):
    from tests.support.audiobook_providers import local_runtime_claim, work_plan
    from tests.support.hardcover_work_route import NARRATOR, hardcover_work_report
    from tests.unit.test_carried_recording_admission import _candidate, _catalogue

    claims = work_plan(local_runtime_claim()).local_claims
    providers = (
        (
            _catalogue(
                claims,
                search=(_candidate("audible", ("B0RECORDED",), narrator=NARRATOR),),
            ),
        )
        if recording
        else ()
    )
    return hardcover_work_report(release_date=release_date, providers=providers)


@pytest.mark.parametrize(
    ("release_date", "offered", "precision"),
    (
        ("1999-05-01", "1999-05-01", DatePrecision.DAY),
        # January 1 states the year alone (#2218).
        ("1999-01-01", "1999", DatePrecision.YEAR),
    ),
)
def test_a_work_route_audiobook_takes_its_books_first_publication(
    release_date: str, offered: str, precision: DatePrecision
) -> None:
    from mechanical_librarian.domain.proposal_set import audiobook_review_scope

    report = _hardcover_work_date_report(recording=False, release_date=release_date)
    assert audiobook_review_scope(report) == "work"
    date = _result(evaluate_report(report), TargetDestination.PUBLISHED_DATE)
    assert date.outcome is ProposalOutcome.PROPOSE_CHANGE
    (alternative,) = date.alternatives
    assert alternative.value.value == offered
    assert alternative.date_event is DateEvent.WORK_FIRST_PUBLICATION
    assert alternative.date_precision is precision


def test_hardcovers_work_date_never_votes_beside_an_admitted_recording() -> None:
    from mechanical_librarian.domain.proposal_set import audiobook_review_scope

    stated = _hardcover_work_date_report(recording=True, release_date="1999-05-01")
    silent = _hardcover_work_date_report(recording=True, release_date=None)
    assert audiobook_review_scope(stated) == "recording"
    assert any(
        claim.kind is ClaimKind.PUBLICATION_DATE
        and claim.date_event is DateEvent.WORK_FIRST_PUBLICATION
        for provider in stated.providers
        if provider.authority == "hardcover"
        for candidate in provider.candidates
        for claim in candidate.claims
    )
    assert _result(
        evaluate_report(stated), TargetDestination.PUBLISHED_DATE
    ) == _result(evaluate_report(silent), TargetDestination.PUBLISHED_DATE)
