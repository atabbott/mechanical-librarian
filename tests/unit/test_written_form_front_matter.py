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


def test_a_copyright_title_claim_read_before_rule_1_no_longer_asks() -> None:
    # A report stored before rule 1 still holds the heading as a title. It
    # alone made the title ask until #3076 set it aside.
    proposal = evaluate_report(
        isbn_title_report(
            current="Example Title",
            titles=("Example Title", "Example Title"),
            content_title="Copyright",
        )
    )
    result = next(r for r in proposal.results if r.destination.value == "title")

    assert result.reasons == ("current_title_most_stated",)
