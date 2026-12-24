"""An opening-page front-matter heading is never a title (#2250, rule 1)."""

import pytest

from mechanical_librarian.domain.epub_inspection import (
    EpubInspection,
    EpubInspectionField,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalResult,
    evaluate_report,
)
from mechanical_librarian.domain.written_form import front_matter_heading
from tests.support.evidence_led_titles import isbn_title_report
from tests.unit.test_epub_child import _front_epub, _inspect_locally


@pytest.mark.parametrize(
    "heading",
    (
        "Copyright",
        "COPYRIGHT",
        "Copyright.",
        "Contents",
        "Table of Contents:",
        "Dedication",
        "Acknowledgements",
        "Acknowledgments",
        "Epigraph",
        "Title Page",
        "Copyright Page",
    ),
)
def test_front_matter_headings_are_recognized(heading: str) -> None:
    assert front_matter_heading(heading)


@pytest.mark.parametrize(
    "heading",
    (
        "Example Title",
        "Copyright Law",
        "The Dedication",
        "Contents May Settle",
        "Copyright \u00a9 2024 Rights House",
        "",
    ),
)
def test_other_headings_are_not_front_matter(heading: str) -> None:
    assert not front_matter_heading(heading)


def _opening_titles(inspection: EpubInspection) -> list[str | None]:
    return [
        fact.canonical_value
        for fact in inspection.facts
        if fact.basis == "opening_matter" and fact.field is EpubInspectionField.TITLE
    ]


def _title_page(heading: str) -> EpubInspection:
    return _inspect_locally(
        _front_epub(f'<section epub:type="titlepage"><h1>{heading}</h1></section>')
    )


@pytest.mark.parametrize("heading", ("Copyright", "Table of Contents."))
def test_the_inspection_reads_no_title_from_a_front_matter_heading(
    heading: str,
) -> None:
    assert _opening_titles(_title_page(heading)) == []


def test_the_inspection_still_reads_a_real_heading() -> None:
    assert _opening_titles(_title_page("Example Heading")) == ["Example Heading"]


def _title_from_epub(heading: str) -> ProposalResult:
    # The opening title the real inspection projects becomes the report's
    # opening-matter title claim, as preparation reads it.
    (content_title,) = _opening_titles(_title_page(heading)) or (None,)
    proposal = evaluate_report(
        isbn_title_report(
            current="Example Title",
            titles=("Example Title", "Example Title"),
            content_title=content_title,
        )
    )
    return next(r for r in proposal.results if r.destination.value == "title")


def test_a_copyright_heading_no_longer_makes_the_title_ask() -> None:
    result = _title_from_epub("Copyright")

    assert result.outcome is ProposalOutcome.KEEP
    assert [a.value.value for a in result.alternatives] == ["Example Title"]


def test_a_real_heading_still_conflicts() -> None:
    result = _title_from_epub("Example Heading")

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.UNRESOLVED_CHOICE,
        ("isbn_title_material_conflict",),
    )


def test_before_rule_1_a_copyright_title_claim_asked() -> None:
    # The same report with the heading read as a title, as the projection did
    # before rule 1: the claim alone made the title ask.
    proposal = evaluate_report(
        isbn_title_report(
            current="Example Title",
            titles=("Example Title", "Example Title"),
            content_title="Copyright",
        )
    )
    result = next(r for r in proposal.results if r.destination.value == "title")

    assert result.reasons == ("isbn_title_material_conflict",)
