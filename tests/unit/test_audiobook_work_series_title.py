"""Series and title choices from witnessed book evidence (#1253).

A recording without admitted identity proposes a series, a position and a
cleaned-up title only from a provider candidate that is itself a witnessed
work source. Lookup-only candidates, local tags and every other candidate stay
out, the subtitle stays out, and a choice whose alternatives only trim or
extend a usable description or genre list stays choosable without asking.
"""

from __future__ import annotations

from dataclasses import replace
from typing import cast

import pytest

from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    LocalClaim,
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import (
    WORK_ALTERNATIVE_IMMATERIAL_REASON,
    ProposalOutcome,
    ProposalResult,
    ProposalSet,
    ProposalValue,
    ProposalValueKind,
    _bound_immaterial_work_alternatives,
    _observations,
    _work_title_cleanup,
    audiobook_review_scope,
    evaluate_report,
)
from tests.support.audiobook_providers import audio_claim
from tests.support.audiobook_reports import (
    recording_lookup_report,
    synthetic_audiobook_product_lookup_report,
)
from tests.support.audiobook_synopsis import recording_synopsis_report, synopsis_report

_SAGA = {"name": "Example Saga", "position": "2"}


def _product(asin: str = "B000000001", **fields: object) -> dict[str, object]:
    return {
        "asin": asin,
        "title": "Synthetic Journey",
        "authors": [{"name": "Example Author"}],
        **fields,
    }


def _report(
    *products: dict[str, object],
    target_title: str = "Synthetic Journey",
    current: dict[TargetDestination, tuple[str, ...]] | None = None,
    local: tuple[LocalClaim, ...] = (),
) -> MetadataReport:
    report = synthetic_audiobook_product_lookup_report(
        products, target_title=target_title
    )
    values = current or {}
    return MetadataReport.create(
        target=replace(
            report.target,
            fields=tuple(
                TargetField(
                    field.destination, TargetFieldState.VALUE, values[field.destination]
                )
                if field.destination in values
                else field
                for field in report.target.fields
            ),
        ),
        file=report.file,
        local_claims=(*report.local_claims, *local),
        local_reasons=report.local_reasons,
        providers=report.providers,
        audio=report.audio,
    )


def _results(proposal: ProposalSet) -> dict[str, ProposalResult]:
    return {result.destination.value: result for result in proposal.results}


def _values(result: ProposalResult) -> set[object]:
    return {alternative.value.value for alternative in result.alternatives}


def test_witnessed_series_is_proposed_with_its_position():
    report = _report(_product(seriesPrimary=_SAGA))
    assert not admitted_audiobook_identity(report)
    series = _results(evaluate_report(report))["series"]
    assert series.outcome is ProposalOutcome.PROPOSE_CHANGE
    assert _values(series) == {(TargetSeries("Example Saga", "2"),)}
    assert series.alternatives[0].assessment.value == "fills_empty"
    assert series.dependencies == (TargetDestination.TITLE,)


@pytest.mark.parametrize(
    "identity",
    ("exact", "wrong_title", "wrong_author", "incomplete_authors", "variant"),
)
def test_work_series_cannot_borrow_another_candidates_identity(identity):
    report = _report(
        _product(seriesPrimary=_SAGA),
        _product(
            "B000000002",
            title={
                "wrong_title": "Different Story",
                "variant": "Synthetic Journey (Abridged)",
            }.get(identity, "Synthetic Journey"),
            authors=[]
            if identity == "incomplete_authors"
            else [
                {
                    "name": "Other Author"
                    if identity == "wrong_author"
                    else "Example Author"
                }
            ],
            seriesPrimary={"name": "Borrowed Saga", "position": "7"},
        ),
    )
    names = {
        member.name
        for value in _values(_results(evaluate_report(report))["series"])
        for member in cast("tuple[TargetSeries, ...]", value)
    }
    assert "Example Saga" in names
    assert ("Borrowed Saga" in names) is (identity == "exact")


@pytest.mark.parametrize(
    "source", ("wrong_title", "wrong_author", "incomplete_authors", "variant")
)
def test_series_on_an_unwitnessed_candidate_has_no_supported_evidence(source):
    report = _report(
        _product(
            title={
                "wrong_title": "Different Story",
                "variant": "Synthetic Journey (Dramatized)",
            }.get(source, "Synthetic Journey"),
            authors=[]
            if source == "incomplete_authors"
            else [
                {
                    "name": "Other Author"
                    if source == "wrong_author"
                    else "Example Author"
                }
            ],
            summary="A voyage reveals a hidden city.",
            seriesPrimary=_SAGA,
        )
    )
    series = _results(evaluate_report(report))["series"]
    assert (series.outcome, series.reasons, series.alternatives) == (
        ProposalOutcome.INELIGIBLE,
        ("no_supported_evidence",),
        (),
    )


def test_a_local_series_tag_is_not_work_evidence():
    report = _report(
        _product(summary="A voyage reveals a hidden city."),
        local=(
            audio_claim(ClaimKind.SERIES, "Local Saga", 3),
            audio_claim(ClaimKind.SERIES_SEQUENCE, "4", 4),
        ),
    )
    assert any(claim.kind is ClaimKind.SERIES for claim in report.local_claims)
    series = _results(evaluate_report(report))["series"]
    assert (series.outcome, series.reasons, series.alternatives) == (
        ProposalOutcome.INELIGIBLE,
        ("no_supported_evidence",),
        (),
    )


def test_lookup_only_products_are_never_read_for_series_or_title():
    # Each lookup product states the target's own title and a series, so
    # reading either would leave an alternative behind.
    report = recording_lookup_report(series=("Lookup Saga", "3"))
    assert not admitted_audiobook_identity(report)
    assert any(
        claim.kind is ClaimKind.SERIES
        for provider in report.providers
        for candidate in provider.recording_lookup_candidates
        for claim in candidate.claims
    )
    assert audiobook_review_scope(report) is None
    results = _results(evaluate_report(report))
    for destination in ("title", "subtitle", "series"):
        assert not results[destination].alternatives


def test_a_witnessed_title_cleanup_is_proposed_without_a_subtitle():
    report = _report(
        _product(seriesPrimary=_SAGA),
        target_title="Synthetic Journey (Unabridged)",
    )
    proposal = evaluate_report(report)
    results = _results(proposal)
    title = results["title"]
    assert title.outcome is ProposalOutcome.PROPOSE_CHANGE
    assert _values(title) == {"Synthetic Journey"}
    assert title.dependencies == (
        TargetDestination.SUBTITLE,
        TargetDestination.SERIES,
    )
    assert results["subtitle"].reasons == ("no_supported_evidence",)
    assert not results["subtitle"].alternatives
    # The duplicate-component and combination checks still run over the pair.
    assert len(proposal.bibliographic_combinations) == 1


def test_a_witnessed_title_restores_missing_diacritics():
    report = _report(
        _product(title="Synthetic Journéy"),
        target_title="Synthetic Journey",
    )
    title = _results(evaluate_report(report))["title"]
    assert "Synthetic Journéy" in _values(title)
    assert audiobook_review_scope(report) == "work"


_MASKED_TITLE = ProposalResult(
    TargetDestination.TITLE,
    ProposalOutcome.INELIGIBLE,
    (),
    None,
    ("no_supported_evidence",),
    (TargetDestination.SUBTITLE, TargetDestination.SERIES),
)


@pytest.mark.parametrize(
    ("current", "candidate", "cleanup"),
    (
        ("Synthetic Journey (Unabridged)", "Synthetic Journey", True),
        ("Synthetic_Journey", "Synthetic Journey", True),
        ("Synthetic Journey", "Synthétic Journey", True),
        ("Synthétic Journey", "Synthetic Journey", False),
        ("Synthétic Journey (Unabridged)", "Synthetic Journey", False),
        ("Synthétic Journey (Unabridged)", "Synthétic Journey", True),
        ("Synthétic Journey", "Sýnthetic Journey", False),
        ("Synthétic Journey", "Synthètic Journey", False),
        ("Synthétic Journey (Unabridged)", "Sýnthetic Journey", False),
        ("Synthétic_Journey", "Synthétic Journey", True),
        ("Synthetic \u201cJourney\u201d", 'Synthetic "Journey"', False),
        ("Synthetic Journey\u2019s", "Synthetic Journey's", False),
        ("Synthetic Journey's", "Synthetic Journey\u2019s", False),
        ("synthetic journey", "Synthetic Journey", False),
        pytest.param(
            "Synthétic Journey", "Synthtic Journey", False, id="marked_letter_left_out"
        ),
        pytest.param("Journée", "Journée, Journée", False, id="marked_word_said_twice"),
        pytest.param(
            "Élodie (Unabridged)", "Élodie", True, id="marked_first_letter_kept"
        ),
        pytest.param(
            "\u0301Synthetic Journey (Unabridged)",
            "\u0301Synthetic Journey",
            True,
            id="leading_mark_kept",
        ),
        pytest.param(
            "_".join(["Synthétic_Journey"] * 16),
            " ".join(["Synthétic Journey"] * 16),
            True,
            id="long_title_keeps_every_mark",
        ),
    ),
)
def test_a_title_cleanup_keeps_every_mark_and_more_than_quote_form(
    current, candidate, cleanup
):
    target = TargetField(TargetDestination.TITLE, TargetFieldState.VALUE, current)
    value = ProposalValue(ProposalValueKind.TEXT, candidate)
    assert _work_title_cleanup(target, value) is cleanup


@pytest.mark.parametrize(
    ("current", "provider_title"),
    (
        ("synthetic journey", "Synthetic Journey"),
        ("Synthétic Journey", "Synthetic Journey"),
        ("Synthétic Journey", "Sýnthetic Journey"),
        ("Synthetic \u201cJourney\u201d", 'Synthetic "Journey"'),
        ('Synthetic "Journey"', "Synthetic \u201cJourney\u201d"),
    ),
    ids=(
        "case",
        "accent-strip",
        "moved-accent",
        "straight-quotes",
        "typographic-quotes",
    ),
)
def test_a_witnessed_title_that_is_no_cleanup_stays_masked(current, provider_title):
    report = synthetic_audiobook_product_lookup_report(
        (_product(title=provider_title),), target_title=current, catalog_title=current
    )
    assert provider_title in {
        value.value.value for value in _observations(report, TargetDestination.TITLE)
    }
    assert audiobook_review_scope(report) is None
    assert _results(evaluate_report(report))["title"] == _MASKED_TITLE


def test_a_description_only_work_case_leaves_title_as_base():
    report = _report(_product(summary="A voyage reveals a hidden city."))
    assert audiobook_review_scope(report) == "work"
    results = _results(evaluate_report(report))
    assert results["description"].alternatives
    assert results["title"] == _MASKED_TITLE
    assert not results["series"].alternatives


def test_a_series_witness_keeps_a_preserving_title_masked():
    proposal = evaluate_report(_report(_product(seriesPrimary=_SAGA)))
    results = _results(proposal)
    assert results["title"] == _MASKED_TITLE
    assert results["series"].outcome is ProposalOutcome.PROPOSE_CHANGE
    assert len(proposal.bibliographic_combinations) == 1


@pytest.mark.parametrize(
    "provider_title",
    ("Synthetic Journey: A Novel", "Synthetic Journey (Dramatized)"),
)
def test_a_decorated_or_variant_title_is_never_offered(provider_title):
    report = _report(
        _product(),
        _product("B000000002", title=provider_title, seriesPrimary=_SAGA),
        target_title="Synthetic Journey (Unabridged)",
    )
    results = _results(evaluate_report(report))
    assert _values(results["title"]) == {"Synthetic Journey"}
    assert not results["subtitle"].alternatives
    assert not results["series"].alternatives


def test_a_series_witness_alone_opens_work_review():
    report = _report(_product(seriesPrimary=_SAGA))
    assert audiobook_review_scope(report) == "work"


def test_a_title_cleanup_alone_opens_work_review():
    report = _report(_product(), target_title="Synthetic Journey (Unabridged)")
    assert audiobook_review_scope(report) == "work"


_INCUMBENT = "A voyage reveals a hidden city. The crew must choose who returns home."


@pytest.mark.parametrize(
    ("summaries", "marked"),
    (
        (("A voyage reveals a hidden city.",), True),
        (("A voyage reveals a hidden city.", _INCUMBENT), True),
        (("An explorer crosses the sea and discovers an ancient city.",), False),
        (
            (
                "A voyage reveals a hidden city.",
                "An explorer crosses the sea and discovers an ancient city.",
            ),
            False,
        ),
    ),
)
def test_an_immaterial_work_description_stays_a_choice(summaries, marked):
    result = _results(evaluate_report(synopsis_report(_INCUMBENT, summaries)))[
        "description"
    ]
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert result.alternatives
    assert (WORK_ALTERNATIVE_IMMATERIAL_REASON in result.reasons) is marked


def test_a_choice_already_explained_otherwise_gains_no_immaterial_mark():
    report = synopsis_report(_INCUMBENT, ("A voyage reveals a hidden city.",))
    marked = _results(evaluate_report(report))["description"]
    assert WORK_ALTERNATIVE_IMMATERIAL_REASON in marked.reasons
    kept = replace(
        marked, reasons=("populated_subjective_field", "populated_value_meets_floor")
    )
    target = next(
        field
        for field in report.target.fields
        if field.destination is TargetDestination.DESCRIPTION
    )
    assert _bound_immaterial_work_alternatives(kept, target) == kept


def test_the_immaterial_bound_belongs_to_the_work_route_only():
    report = recording_synopsis_report(_INCUMBENT, ("A voyage reveals a hidden city.",))
    assert admitted_audiobook_identity(report)
    result = _results(evaluate_report(report))["description"]
    # The current value passes the floor, so it is kept under a fill-only
    # option (#1310), but no work-route immaterial mark applies.
    assert result.reasons == (
        "populated_subjective_field",
        "populated_value_meets_floor",
    )


@pytest.mark.parametrize(
    ("current", "kept"),
    (
        pytest.param(("Mystery",), True, id="a_genre"),
        pytest.param(("Audiobook",), False, id="only_a_format"),
    ),
)
def test_a_current_genre_list_meets_the_floor_only_with_a_genre(current, kept):
    report = _report(
        _product(genres=[{"type": "genre", "name": "Fantasy"}]),
        current={TargetDestination.GENRES: current},
    )
    result = _results(evaluate_report(report))["genres"]
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert ("populated_value_meets_floor" in result.reasons) is kept


def test_an_incumbent_below_the_floor_makes_the_alternative_material():
    result = _results(
        evaluate_report(
            synopsis_report(
                "Narrated by Example Narrator", ("A voyage reveals a hidden city.",)
            )
        )
    )["description"]
    assert WORK_ALTERNATIVE_IMMATERIAL_REASON not in result.reasons


@pytest.mark.parametrize(
    ("current", "offered", "marked"),
    (
        (("Adventure", "Fantasy"), ("Fantasy",), True),
        (("Fantasy", "Audiobook"), ("Fantasy", "Adventure"), True),
        (("Mystery",), ("Fantasy",), False),
        (("Audiobook",), ("Fantasy",), False),
    ),
)
def test_an_immaterial_work_genre_list_stays_a_choice(current, offered, marked):
    report = _report(
        _product(genres=[{"type": "genre", "name": name} for name in offered]),
        current={TargetDestination.GENRES: current},
    )
    result = _results(evaluate_report(report))["genres"]
    assert result.alternatives
    assert (WORK_ALTERNATIVE_IMMATERIAL_REASON in result.reasons) is marked


# --- The widened work route (#1642) -------------------------------------------
#
# Hardcover's admitted book, read by the real adapter, offers its first
# publication date and a cover, and an audio edition Audible cannot confirm
# offers its narrators for an empty narrator field. Every one is an owner
# choice; the recording is still unresolved.


def _hardcover_results(**kwargs: object) -> dict[str, ProposalResult]:
    from tests.support.hardcover_work_route import hardcover_work_report

    report = hardcover_work_report(**kwargs)  # type: ignore[arg-type]
    assert not admitted_audiobook_identity(report)
    return _results(evaluate_report(report))


def test_the_work_route_offers_the_books_first_publication_date():
    results = _hardcover_results(release_date="1999-05")
    date = results["publishedDate"]
    assert date.outcome is ProposalOutcome.PROPOSE_CHANGE
    assert _values(date) == {"1999-05"}
    (alternative,) = date.alternatives
    assert alternative.date_event is not None
    assert alternative.date_event.value == "work_first_publication"
    assert alternative.date_precision is not None
    assert alternative.date_precision.value == "month"
    # The year stays the date's context, never a field of its own.
    assert results["publishedYear"].outcome is ProposalOutcome.INELIGIBLE


def test_a_work_date_conflicting_with_the_current_year_stays_a_choice():
    # The current year is the canonical current date, and a work date never
    # replaces it by itself: the owner decides.
    date = _hardcover_results(
        release_date="1999-05-01", current={TargetDestination.PUBLISHED_YEAR: "2004"}
    )["publishedDate"]
    assert date.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert date.selected_alternative_id is None
    assert _values(date) == {"1999-05-01"}


def test_an_unconfirmed_edition_offers_its_narrators_as_a_choice_only():
    from tests.support.hardcover_work_route import NARRATOR, audio_edition

    narrators = _hardcover_results(editions=(audio_edition(3),))["narrators"]
    assert narrators.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert narrators.reasons == ("insufficient_independent_corroboration",)
    assert narrators.selected_alternative_id is None
    assert _values(narrators) == {(NARRATOR,)}
    (alternative,) = narrators.alternatives
    assert alternative.scope.value == "edition"
    assert len(alternative.correlations) == 1


def test_two_agreeing_editions_are_one_catalogues_word_not_a_vote():
    from tests.support.hardcover_work_route import NARRATOR, audio_edition

    narrators = _hardcover_results(
        editions=(audio_edition(3), audio_edition(4, seconds=58_200))
    )["narrators"]
    assert narrators.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    (alternative,) = narrators.alternatives
    assert _values(narrators) == {(NARRATOR,)}
    assert len(alternative.correlations) == 1
    assert len(alternative.evidence_references) == 2


@pytest.mark.parametrize(
    ("current", "local_narrator"),
    ((("Present Reader",), None), (None, "Someone Else")),
    ids=("target_populated", "file_credits_another_cast"),
)
def test_edition_narrators_fill_only_an_empty_field_of_a_matching_cast(
    current, local_narrator
):
    from tests.support.hardcover_work_route import audio_edition

    results = _hardcover_results(
        editions=(audio_edition(3),),
        current={} if current is None else {TargetDestination.NARRATORS: current},
        local_narrator=local_narrator,
    )
    assert results["narrators"].outcome is ProposalOutcome.INELIGIBLE
    assert results["narrators"].reasons == ("no_supported_evidence",)


@pytest.mark.parametrize(
    ("size", "incumbent", "offered"),
    (
        ((500, 750), None, True),
        ((600, 600), None, True),
        ((750, 500), None, False),
        ((500, 1000), None, True),
        ((500, 1001), None, False),
        ((500, 750), (200, 300), True),
        ((500, 750), (300, 450), False),
    ),
    ids=(
        "portrait_empty",
        "square_empty",
        "landscape",
        "twice_as_tall",
        "too_tall",
        "small_incumbent",
        "usable_incumbent",
    ),
)
def test_the_work_route_offers_a_cover_under_the_audiobook_cover_rule(
    size, incumbent, offered
):
    from mechanical_librarian.domain.proposal_set import work_route_cover_offered
    from tests.support.hardcover_work_route import (
        hardcover_work_report,
        incumbent_cover_source,
        work_cover_source,
    )

    sources = (
        work_cover_source(*size),
        *(() if incumbent is None else (incumbent_cover_source(*incumbent),)),
    )
    report = hardcover_work_report(cover_sources=sources)
    cover = _results(evaluate_report(report))["cover"]
    assert work_route_cover_offered(report) is offered
    if not offered:
        assert cover.outcome is ProposalOutcome.INELIGIBLE
        assert cover.reasons in {
            ("audiobook_cover_withheld",),
            ("no_supported_evidence",),
        }
    elif incumbent is None:
        assert cover.outcome is ProposalOutcome.PROPOSE_CHANGE
        assert cover.alternatives[0].assessment.value == "fills_empty"
    else:
        assert cover.outcome is ProposalOutcome.UNRESOLVED_CHOICE
        assert "owner_cover_choice_required" in cover.reasons


def test_a_cover_not_bound_to_the_admitted_work_is_not_offered():
    from mechanical_librarian.domain.proposal_set import work_route_cover_offered
    from tests.support.hardcover_work_route import (
        hardcover_work_report,
        work_cover_source,
    )

    report = hardcover_work_report(
        cover_sources=(work_cover_source(work_identity="hardcover-work-0000000099"),)
    )
    assert not work_route_cover_offered(report)
    cover = _results(evaluate_report(report))["cover"]
    assert cover.outcome is ProposalOutcome.INELIGIBLE
    assert cover.alternatives == ()


def test_a_date_narrators_or_cover_alone_open_the_work_route():
    from tests.support.hardcover_work_route import (
        audio_edition,
        hardcover_work_report,
        work_cover_source,
    )

    # The book states no description, genres or series, so each new field
    # opens the route on its own, and nothing opens it with all three absent.
    def scope(**kwargs: object) -> object:
        return audiobook_review_scope(
            hardcover_work_report(description=None, **kwargs)  # type: ignore[arg-type]
        )

    assert scope(release_date=None) is None
    assert scope(release_date="1999") == "work"
    assert scope(release_date=None, editions=(audio_edition(3),)) == "work"
    assert scope(release_date=None, cover_sources=(work_cover_source(),)) == "work"


def test_authors_are_never_reached_by_the_work_route():
    """A target with no authors has no work identity, so no lane asks (Q4)."""
    from mechanical_librarian.application.metadata_report import (
        audiobook_discovery_plan,
    )
    from tests.support.audiobook_providers import audio_target, target_title_claim
    from tests.support.hardcover_work_route import audio_edition

    assert (
        audiobook_discovery_plan(
            audio_target("Synthetic Journey", ()),
            (target_title_claim("Synthetic Journey"),),
        ).lanes
        == ()
    )
    results = _hardcover_results(editions=(audio_edition(3),))
    assert results["authors"].outcome is ProposalOutcome.INELIGIBLE
    assert results["authors"].reasons == ("no_supported_evidence",)


def test_current_genres_with_no_work_evidence_keep_their_owner_controls():
    """Description and genres stay open on the work route, as before #1642.

    A route opened by the book's date alone leaves a current genre list with
    nothing to compare, so it defers and the owner can still trim it.
    """
    from mechanical_librarian.domain.human_decision import genre_subset_available
    from mechanical_librarian.domain.review_case import ReviewCase
    from tests.support.hardcover_work_route import hardcover_work_report

    report = hardcover_work_report(
        description=None,
        current={
            TargetDestination.GENRES: ("Fantasy", "Adventure"),
            TargetDestination.DESCRIPTION: "A current synopsis.",
        },
    )
    assert audiobook_review_scope(report) == "work"
    proposal = evaluate_report(report)
    results = _results(proposal)
    for destination in ("genres", "description"):
        assert results[destination].outcome is ProposalOutcome.DEFER
        assert results[destination].reasons == ("no_positive_preservation_evidence",)
    genres = next(
        value
        for value in ReviewCase.create(proposal, report).proposals
        if value["destination"] == "genres"
    )
    assert genre_subset_available(genres, ["Fantasy", "Adventure"])


@pytest.mark.parametrize(
    "state",
    [TargetFieldState.MALFORMED, TargetFieldState.UNLOADED, TargetFieldState.OVERSIZED],
)
def test_unreadable_narrators_do_not_open_the_work_route(state):
    """Only a field known to be empty takes an edition's cast (#1642)."""
    from tests.support.hardcover_work_route import (
        audio_edition,
        hardcover_work_report,
    )

    editions = (audio_edition(3),)
    assert (
        audiobook_review_scope(
            hardcover_work_report(
                description=None, release_date=None, editions=editions
            )
        )
        == "work"
    )
    report = hardcover_work_report(
        description=None,
        release_date=None,
        editions=editions,
        states={TargetDestination.NARRATORS: state},
    )
    assert audiobook_review_scope(report) is None


def test_a_pending_work_cover_keeps_the_gallery_incomplete():
    """A retrieved work cover beside a pending one defers, never proposes (#1642)."""
    from mechanical_librarian.domain.cover_evidence import (
        CoverDesignation,
        CoverProvenance,
        CoverSource,
        CoverSourceKind,
        CoverSourceState,
        cover_source_id,
    )
    from tests.support.hardcover_work_route import WORK, work_cover_source

    pending = CoverSource(
        cover_source_id(CoverSourceKind.HARDCOVER, "hardcover:work:pending"),
        CoverSourceKind.HARDCOVER,
        CoverSourceState.TIMEOUT,
        timeout_scope="attempted",
        provenance=CoverProvenance("hardcover", CoverDesignation.DEFAULT, WORK),
    )
    alone = _hardcover_results(cover_sources=(work_cover_source(),))["cover"]
    assert alone.outcome is ProposalOutcome.PROPOSE_CHANGE
    cover = _hardcover_results(cover_sources=(work_cover_source(), pending))["cover"]
    assert cover.outcome is not ProposalOutcome.PROPOSE_CHANGE
    assert cover.selected_alternative_id is None
    assert "cover_gallery_incomplete" in cover.reasons
    assert cover.alternatives == alone.alternatives
