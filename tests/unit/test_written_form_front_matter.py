"""An opening-page front-matter heading is never a title (#2250, rule 1).

The tests that read a real EPUB are in test_epub_child.py, beside its builders."""

import pytest

from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.written_form import front_matter_heading
from tests.support.evidence_led_titles import isbn_title_report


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
