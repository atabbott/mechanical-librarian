"""Which sources propose genres, and how their names are read (#1347).

ADR-0118 decisions 5 and 6: the owner is offered each source's names read
through the shipped genre list, Audnexus genres and tags together and
Hardcover's Genre names alone; sources sharing a genre are offered as one
list. Automatic still reads the names as the source wrote them.
"""

import hashlib
import json
from dataclasses import replace

import pytest

from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    LocalClaim,
    MetadataReport,
    ProviderClaim,
    TargetDestination,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalResult,
    evaluate_report,
)
from tests.support.genre_reports import (
    audiobook_genre_report,
    audnexus_book_report,
    sourced_genre_report,
)


def _result(
    report: MetadataReport, destination: TargetDestination = TargetDestination.GENRES
) -> ProposalResult:
    return next(
        value
        for value in evaluate_report(report).results
        if value.destination is destination
    )


def _offered(report: MetadataReport) -> list[tuple[str, ...]]:
    offered = []
    for alternative in _result(report).alternatives:
        value = alternative.value.value
        assert isinstance(value, tuple)
        offered.append(tuple(str(item) for item in value))
    return offered


def _claims(report: MetadataReport, kind: ClaimKind) -> dict[str, str]:
    return {
        claim.reference: str(claim.value)
        for provider in report.providers
        for candidate in provider.candidates
        for claim in candidate.claims
        if claim.kind is kind and claim.state is FieldState.VALID
    }


def test_audnexus_genres_and_tags_are_read_together() -> None:
    report = audiobook_genre_report(
        None, ("Science Fiction & Fantasy",), tags=("Space Opera", "Hard SF")
    )
    result = _result(report)

    assert ProposalOutcome.PROPOSE_CHANGE is result.outcome
    (alternative,) = result.alternatives
    assert ("Hard Science Fiction", "Space Opera") == alternative.value.value
    # Only the claims that gave a genre are cited: the top shelf is left out.
    tags = _claims(report, ClaimKind.TAG)
    assert set(alternative.evidence_references) <= set(tags)
    assert {"Space Opera", "Hard SF"} == {
        tags[reference] for reference in alternative.evidence_references
    }


def test_the_shipped_audnexus_book_offers_only_listed_genres() -> None:
    report = audnexus_book_report()

    assert [
        (
            "Adventure",
            "Hard Science Fiction",
            "Science Fiction",
            "Space Opera",
            "Thriller",
        )
    ] == _offered(report)


def test_hardcover_genre_names_are_read_and_its_moods_are_not() -> None:
    report = sourced_genre_report(
        ("catalogue", "hardcover", ("Fantasy", "Fiction", "Unheard Of"), ("Horror",))
    )

    assert [("Fantasy",)] == _offered(report)


def _voted(votes: dict[str, int]) -> MetadataReport:
    """An ebook whose Hardcover record has these votes for each genre name."""
    report = sourced_genre_report(("catalogue", "hardcover", tuple(votes), ()))
    (provider,) = report.providers
    (candidate,) = provider.candidates
    claims = tuple(
        replace(claim, votes=votes[str(claim.value)])
        if claim.kind is ClaimKind.GENRE and claim.state is FieldState.VALID
        else claim
        for claim in candidate.claims
    )
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=(replace(provider, candidates=(replace(candidate, claims=claims),)),),
    )


@pytest.mark.parametrize(
    ("votes", "offered"),
    [
        pytest.param({"Fantasy": 3}, [("Fantasy",)], id="three-votes"),
        pytest.param({"Fantasy": 2}, [], id="two-votes"),
        pytest.param({"Fantasy": 10, "Romance": 5}, [("Fantasy",)], id="half"),
        pytest.param(
            {"Fantasy": 10, "Romance": 6}, [("Fantasy", "Romance")], id="over-half"
        ),
        # "Sci-fi" and "Science Fiction" are one genre, so their votes add up.
        pytest.param(
            {"Sci-fi": 2, "Science Fiction": 1}, [("Science Fiction",)], id="two-names"
        ),
        # A name of two genres votes for both.
        pytest.param(
            {"Romantasy": 3, "Fantasy": 2},
            [("Fantasy", "Romance")],
            id="one-name-of-two-genres",
        ),
        # Names that mean no genre set no bar for those that do.
        pytest.param(
            {"Fiction": 40, "Unheard Of": 30, "Fantasy": 4},
            [("Fantasy",)],
            id="left-out-and-unknown",
        ),
    ],
)
def test_a_voted_genre_needs_three_votes_and_over_half_the_most(
    votes: dict[str, int], offered: list[tuple[str, ...]]
) -> None:
    """ADR-0118, Amendment 1: one or two readers do not name a genre."""
    report = _voted(votes)

    assert offered == _offered(report)
    if offered:
        named = _claims(report, ClaimKind.GENRE)
        (alternative,) = _result(report).alternatives
        read = {named[reference] for reference in alternative.evidence_references}
        assert read == {
            name for name in votes if name not in {"Fiction", "Unheard Of"}
        } - ({"Romance"} if offered == [("Fantasy",)] else set())


def test_a_source_whose_names_give_no_genre_offers_nothing() -> None:
    report = sourced_genre_report(
        ("catalogue", "hardcover", ("Fiction", "Unheard Of"), ())
    )
    result = _result(report)

    assert (ProposalOutcome.INELIGIBLE, ()) == (result.outcome, result.alternatives)


def test_unsupported_genres_and_epub_subjects_propose_nothing() -> None:
    base = sourced_genre_report(("library", "open_library", (), ()))
    provider = base.providers[0]
    candidate = provider.candidates[0]
    unsupported = ProviderClaim.create(
        provider=provider.provider,
        candidate=candidate.identity,
        kind=ClaimKind.GENRE,
        value=None,
        state=FieldState.UNSUPPORTED,
        scope=ClaimScope.WORK,
        applicability="not_applicable",
        raw_order=40,
    )
    subject = LocalClaim.create(
        kind=ClaimKind.SUBJECT,
        observed="Fantasy",
        canonical=None,
        excerpt="Subject: Fantasy",
        applicability="not_applicable",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        basis="package_metadata",
    )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=(*base.local_claims, subject),
        local_reasons=base.local_reasons,
        providers=(
            replace(
                provider,
                candidates=(
                    replace(candidate, claims=(*candidate.claims, unsupported)),
                ),
            ),
        ),
    )

    assert [] == _offered(report)


def test_a_malformed_audnexus_tag_hides_the_source_s_genres() -> None:
    report = audiobook_genre_report(
        None, ("Science Fiction & Fantasy",), tags=("Space Opera", {"type": "tag"})
    )

    assert [] == _offered(report)
    # Control: without the malformed item the shelf is read.
    assert [("Space Opera",)] == _offered(
        audiobook_genre_report(
            None, ("Science Fiction & Fantasy",), tags=("Space Opera",)
        )
    )


def test_sources_that_share_a_genre_are_offered_as_one_list() -> None:
    report = sourced_genre_report(
        ("catalogue", "hardcover", ("Fantasy",), ()),
        ("shelf", "google_books", ("Epic Fantasy", "Romantasy"), ()),
    )
    result = _result(report)

    assert ProposalOutcome.PROPOSE_CHANGE is result.outcome
    (alternative,) = result.alternatives
    assert ("Epic Fantasy", "Fantasy", "Romance") == alternative.value.value
    assert 2 == len(set(alternative.correlations))


def test_sources_joined_through_a_third_are_offered_as_one_list() -> None:
    report = sourced_genre_report(
        ("catalogue", "hardcover", ("Horror",), ()),
        ("shelf", "google_books", ("Horror", "Mystery"), ()),
        ("stacks", "inventaire", ("Mystery Fiction",), ()),
    )
    (alternative,) = _result(report).alternatives

    assert ("Horror", "Mystery") == alternative.value.value
    assert 3 == len(set(alternative.correlations))


def test_sources_that_share_no_genre_are_offered_side_by_side() -> None:
    report = sourced_genre_report(
        ("catalogue", "hardcover", ("Fantasy",), ()),
        ("shelf", "google_books", ("Horror",), ()),
    )
    result = _result(report)

    assert (ProposalOutcome.UNRESOLVED_CHOICE, ("competing_evidence",)) == (
        result.outcome,
        result.reasons,
    )
    assert sorted(_offered(report)) == [("Fantasy",), ("Horror",)]


def test_a_current_list_the_reading_states_is_kept() -> None:
    report = sourced_genre_report(
        ("catalogue", "hardcover", ("Fantasy Fiction", "Ghost Stories"), ()),
        current=("Fantasy", "Horror"),
    )

    assert ProposalOutcome.KEEP is _result(report).outcome


def test_a_source_read_to_more_genres_than_a_list_holds_offers_nothing() -> None:
    from mechanical_librarian.domain.genre_list import starter_genre_list

    genres = starter_genre_list().genres
    over = sourced_genre_report(("catalogue", "hardcover", genres[:33], ()))
    bound = sourced_genre_report(("catalogue", "hardcover", genres[:32], ()))

    assert [] == _offered(over)
    assert [genres[:32]] == _offered(bound)


def test_the_tags_result_is_unchanged() -> None:
    """The TAGS result for the shipped Audnexus book, as it was before #1347."""
    data = _result(audnexus_book_report(), TargetDestination.TAGS).to_data()
    digest = hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    assert "ca8b636b013c7835147f5598add753851b8aa38783308aa72e2f63b5a927ba5b" == digest
