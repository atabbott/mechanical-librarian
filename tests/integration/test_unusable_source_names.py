"""A source name no field value can hold never stops a book (#2948)."""

from __future__ import annotations

from pathlib import Path

import pytest

from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.genre_reports import (
    audiobook_genre_report,
    sourced_genre_report,
)
from tests.support.linked_books import automatic_outcome
from tests.support.proven_record_reports import _audio_product, _audiobook

# A name a report keeps and a title or a list entry refuses.
_ODD = ("Dark\u200b", "Dark\u2061", "Dark\u180e")
_ODD_IDS = ("zero-width-space", "function-application", "vowel-separator")


def _report(medium: str, *tags: str) -> MetadataReport:
    if medium == "audiobook":
        return audiobook_genre_report(None, ("Horror Fiction",), tags=tags)
    return sourced_genre_report(("hardcover", "hardcover", ("Horror Fiction",), tags))


def _offered(report: MetadataReport, destination: str) -> list[object]:
    result = next(
        result
        for result in evaluate_report(report).results
        if result.destination.value == destination
    )
    return [alternative.value.value for alternative in result.alternatives]


@pytest.mark.parametrize("odd", _ODD, ids=_ODD_IDS)
@pytest.mark.parametrize("medium", ["ebook", "audiobook"])
def test_the_rest_of_the_book_is_read_without_the_unusable_tag(
    tmp_path: Path, medium: str, odd: str
) -> None:
    report = MetadataReport.from_json(_report(medium, "Cosy", odd).to_json())

    assert _offered(report, "tags") == _offered(_report(medium, "Cosy"), "tags")
    assert _offered(report, "title") == _offered(_report(medium, "Cosy"), "title")
    _, decided, _ = automatic_outcome(tmp_path / "case", report, "genres", "genres")
    assert "genres" in decided


@pytest.mark.parametrize("medium", ["ebook", "audiobook"])
def test_a_source_whose_only_tag_is_unusable_offers_none(medium: str) -> None:
    assert _offered(_report(medium, _ODD[0]), "tags") == _offered(
        _report(medium), "tags"
    )


@pytest.mark.parametrize(
    "name",
    ["C\u00f3sy", "Cosy \u2013 Dark", "\u5e7b\u60f3"],
    ids=["accent", "dash", "script"],
)
def test_a_usable_name_of_any_script_is_still_offered(name: str) -> None:
    assert _offered(_report("ebook", name), "tags") == [(name,)]


@pytest.mark.parametrize(
    ("destination", "product"),
    [
        pytest.param(
            "narrators",
            {"narrators": [{"name": "Ada Reader"}, {"name": _ODD[0]}]},
            id="narrator",
        ),
        pytest.param(
            "series",
            {"seriesPrimary": {"name": _ODD[0], "position": "3"}},
            id="series",
        ),
    ],
)
def test_a_list_with_an_unusable_person_or_series_is_left_out(
    destination: str, product: dict[str, object]
) -> None:
    """The rest of such a list would misstate the book, so none is offered."""
    report = _audiobook(product=_audio_product(**product))

    assert _offered(report, destination) == []
    assert _offered(report, "title") == ["Synthetic Journey"]


@pytest.mark.parametrize("odd", _ODD, ids=_ODD_IDS)
@pytest.mark.parametrize("place", ["source", "file"])
def test_an_unusable_author_leaves_that_list_out_and_the_book_is_read(
    tmp_path: Path, place: str, odd: str
) -> None:
    """A partial author list would misstate the book, so the source, or the
    file, gives no authors, and every other field is still read."""
    named = (("Ada Example",), (odd,))
    report = isbn_title_report(
        current="Example Title",
        titles=("Example Title", "Example Title"),
        local_authors=named[place == "file"],
        target_authors=("Ada Example",),
        each_provider_authors=(named[0], named[place == "source"]),
    )

    assert _offered(report, "title") == ["Example Title"]
    assert _offered(report, "authors") == [("Ada Example",)]
    automatic_outcome(tmp_path / "case", report, "title_layout", "title")
