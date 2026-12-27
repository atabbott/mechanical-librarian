"""A source's series list in another order is the series already written.

Audible gives a product's series in a different order between identical
requests. A written series read back in the other order must keep the work
settled: the same outcome and the same proposal set, so nothing is asked
again. An unnumbered membership that a source states as a blank position is
an absent number, not a malformed one, so the source's list still counts.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import httpx
import pytest

from mechanical_librarian.adapters.providers.audible_catalog_metadata import (
    AudibleCatalogMetadataProvider,
)
from mechanical_librarian.adapters.providers.audnexus_metadata import (
    AudnexusMetadataProvider,
)
from mechanical_librarian.domain.decision_question import decision_question
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    FieldState,
    MetadataReport,
    ProviderCandidate,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalAssessment,
    ProposalOutcome,
    ProposalSet,
    evaluate_report,
)
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.audiobook_providers import asin_plan, local_claims
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    manual_audiobook_observation,
)

_ASIN = "B0SYNE7P1K"
_LANTERN = {"title": "Lantern Coast", "sequence": "1"}
_HARBOR = {"title": "Harbor Lights Cycle", "sequence": "4"}
_WRITTEN = (
    TargetSeries("Lantern Coast", "1"),
    TargetSeries("Harbor Lights Cycle", "4"),
)


def _audible(series: list[dict[str, str]]) -> ProviderCandidate:
    product = {
        "asin": _ASIN,
        "title": "Ember Tide Protocol",
        "authors": [{"name": "Corin Halloway"}],
        "narrators": [{"name": "Ilsa Brandt"}],
        "runtime_length_min": 970,
        "series": series,
    }
    provider = AudibleCatalogMetadataProvider(
        "audible",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"product": product})
            )
        ),
        262_144,
        5.0,
        marketplaces=("us",),
    )
    return provider.observe(asin_plan(_ASIN)).observation.candidates[0]


def _audnexus(series: list[dict[str, str]]) -> ProviderCandidate:
    book: dict[str, Any] = {
        "asin": _ASIN,
        "title": "Ember Tide Protocol",
        "authors": [{"name": "Corin Halloway"}],
        "narrators": [{"name": "Ilsa Brandt"}],
    }
    for key, item in zip(("seriesPrimary", "seriesSecondary"), series, strict=False):
        book[key] = {"name": item["title"], "position": item["sequence"]}

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chapters"):
            return httpx.Response(404, json={})
        return httpx.Response(200, json=book)

    provider = AudnexusMetadataProvider(
        "audnexus",
        httpx.Client(transport=httpx.MockTransport(handle)),
        262_144,
        5.0,
        marketplaces=("us",),
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda value: None,
        jitter=lambda: 0.0,
    )
    return provider.observe(asin_plan(_ASIN)).observation.candidates[0]


_SOURCES = {
    "audible": (_audible, "audible_catalog"),
    "audnexus": (_audnexus, "audnexus"),
}


def _report(
    source: str,
    series: list[dict[str, str]],
    written: tuple[TargetSeries, ...] | None,
    *others: tuple[str, list[dict[str, str]]],
) -> MetadataReport:
    report = admitted_audiobook_report(
        local_claims(_ASIN),
        additional_providers=tuple(
            manual_audiobook_observation(
                name, _SOURCES[name][1], _SOURCES[name][0](listed)
            )
            for name, listed in ((source, series), *others)
        ),
    )
    if written is None:
        return report
    fields = tuple(
        TargetField(TargetDestination.SERIES, TargetFieldState.VALUE, written)
        if field.destination is TargetDestination.SERIES
        else field
        for field in report.target.fields
    )
    return MetadataReport.create(
        target=replace(report.target, fields=fields),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        audio=report.audio,
    )


def _series(proposals: ProposalSet) -> Any:
    return next(
        result
        for result in proposals.results
        if result.destination is TargetDestination.SERIES
    )


def _question(report: MetadataReport) -> object:
    """The series question an owner's answer is held against (ADR-0108)."""
    report = MetadataReport.from_json(report.to_json())
    case = ReviewCase.create(evaluate_report(report), report)
    target = next(
        field for field in case.target["fields"] if field.get("destination") == "series"
    )
    return decision_question(case.proposals, target, "series")


@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_a_written_series_read_back_in_another_order_stays_settled(source):
    as_written = _report(source, [_LANTERN, _HARBOR], _WRITTEN)
    reordered = _report(source, [_HARBOR, _LANTERN], _WRITTEN)

    for report in (as_written, reordered):
        proposals = evaluate_report(report)
        result = _series(proposals)
        assert result.outcome is ProposalOutcome.KEEP
        (option,) = result.alternatives
        assert option.assessment is ProposalAssessment.PRESERVES_TARGET
        assert option.value.value == _WRITTEN
    # The same question either way, so an answer on it still holds.
    assert _question(reordered) == _question(as_written)


@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_another_number_in_any_order_is_still_a_change(source):
    renumbered = [dict(_HARBOR, sequence="5"), _LANTERN]
    result = _series(evaluate_report(_report(source, renumbered, _WRITTEN)))

    assert result.outcome is not ProposalOutcome.KEEP
    (option,) = result.alternatives
    assert option.assessment is ProposalAssessment.REPLACES_TARGET


@pytest.mark.parametrize("blank", ("", "  "))
@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_a_blank_position_is_an_unnumbered_membership(source, blank):
    observe, _ = _SOURCES[source]
    series = [_LANTERN, dict(_HARBOR, sequence=blank)]
    claims = [
        (claim.kind, claim.state, claim.value)
        for claim in observe(series).claims
        if claim.kind in {ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE}
    ]
    assert claims == [
        (ClaimKind.SERIES, FieldState.VALID, "Lantern Coast"),
        (ClaimKind.SERIES_SEQUENCE, FieldState.VALID, "1"),
        (ClaimKind.SERIES, FieldState.VALID, "Harbor Lights Cycle"),
        (ClaimKind.SERIES_SEQUENCE, FieldState.ABSENT, None),
    ]

    # The source's list still counts, its missing number left missing.
    result = _series(evaluate_report(_report(source, series, None)))
    assert result.outcome is ProposalOutcome.PROPOSE_CHANGE
    (option,) = result.alternatives
    assert option.value.value == (
        TargetSeries("Lantern Coast", "1"),
        TargetSeries("Harbor Lights Cycle", None),
    )


@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_a_respelled_list_keeps_its_spelling_in_the_current_order(source):
    respelled = dict(_LANTERN, title="The Lantern Coast Series")
    same_order = _report(source, [respelled, _HARBOR], _WRITTEN)
    reordered = _report(source, [_HARBOR, respelled], _WRITTEN)

    results = [_series(evaluate_report(report)) for report in (same_order, reordered)]
    # The source's own spelling is offered either way, in the current order,
    # so its order between reads changes nothing.
    assert [result.outcome for result in results] == [results[0].outcome] * 2
    for result in results:
        (option,) = result.alternatives
        assert option.assessment is ProposalAssessment.PRESERVES_TARGET
        assert option.value.value == (
            TargetSeries("The Lantern Coast Series", "1"),
            TargetSeries("Harbor Lights Cycle", "4"),
        )
    assert _question(reordered) == _question(same_order)


def test_which_of_two_sources_reorders_never_changes_the_offer():
    respelled = dict(_LANTERN, title="The Lantern Coast Series")
    offers = set()
    for audible in ([respelled, _HARBOR], [_HARBOR, respelled]):
        for audnexus in ([_LANTERN, _HARBOR], [_HARBOR, _LANTERN]):
            report = _report("audible", audible, _WRITTEN, ("audnexus", audnexus))
            result = _series(evaluate_report(report))
            assert result.outcome is ProposalOutcome.KEEP
            (option,) = result.alternatives
            offers.add((option.value.value, _question(report)))
    assert len(offers) == 1


@pytest.mark.parametrize("source", sorted(_SOURCES))
def test_two_spellings_of_one_series_keep_their_places_in_any_order(source):
    # Two memberships that compare the same, spelled differently: each is
    # matched to its own spelling first, so the list's order never swaps them.
    respelled = dict(_LANTERN, title="The Lantern Coast Series")
    written = (
        TargetSeries("Lantern Coast", "1"),
        TargetSeries("The Lantern Coast Series", "1"),
    )
    as_written = _report(source, [_LANTERN, respelled], written)
    reordered = _report(source, [respelled, _LANTERN], written)

    for report in (as_written, reordered):
        result = _series(evaluate_report(report))
        assert result.outcome is ProposalOutcome.KEEP
        (option,) = result.alternatives
        assert option.value.value == written
    assert _question(reordered) == _question(as_written)
