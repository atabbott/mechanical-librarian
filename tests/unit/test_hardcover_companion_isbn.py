"""Hardcover answers an audiobook's companion EPUB ISBN end to end (#1468).

The companion ISBN lane runs through the real adapter: the edition rows name
the book, which is kept at work shape only when it is this work or lists an
audio edition counted against the file, and that book's audio editions join
the observation. The report built from the observation replays the rule.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

import httpx

from mechanical_librarian.application.provider_retry_successor import (
    GenerateProviderRetrySuccessor,
)
from mechanical_librarian.domain.cover_evidence import CoverDesignation
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    MetadataReport,
    ProviderQueryKind,
    ProviderStatus,
)
from tests.support.hardcover_companion_isbns import (
    _AUTHOR,
    _COMPANION_BOOK,
    _ISBN,
    _LOCAL_SECONDS,
    _SEARCH_BOOK,
    _TITLE,
    _edition,
    _isbn_lane,
    _observe,
    _page,
    _plan,
    _report,
    _result,
)

_OTHER_ISBN = "9780140328721"


def test_the_companion_book_and_its_counted_edition_are_kept() -> None:
    observation, sent = _observe(
        editions=lambda book, _offset: _page(
            _edition(3, _LOCAL_SECONDS + 40, book_id=book, asin="B0LINKED01")
        )
    )

    assert sent[:2] == ["MetadataEvidenceByIsbn", "AudioEditions"]
    lane = _isbn_lane(observation)
    assert lane.status is ProviderStatus.CANDIDATES
    # The book, at work shape: never the ebook edition the ISBN names.
    assert [value.edition_identity for value in lane.candidates] == [
        "hardcover-work-0000000020"
    ]
    (edition,) = observation.audio_editions
    assert edition.work_identity == "hardcover-work-0000000020"
    assert any(
        claim.kind is ClaimKind.ASIN and claim.value == "B0LINKED01"
        for claim in edition.claims
    )
    assert not any(
        claim.value == _ISBN
        for candidate in observation.candidates
        for claim in candidate.claims
    )
    # The report replays the companion rule against the observation.
    report = _report(observation)
    assert MetadataReport.from_json(report.to_json()) == report


def test_another_book_with_no_counted_edition_is_not_kept() -> None:
    observation, _sent = _observe(
        editions=lambda book, _offset: _page(
            # Outside the tight band: another recording links nothing.
            _edition(3, _LOCAL_SECONDS + 3_600, book_id=book, asin="B0OTHER001")
        )
    )

    assert _isbn_lane(observation).status is ProviderStatus.NO_MATCH
    assert observation.audio_editions == ()
    _report(observation)


def test_a_failed_edition_page_keeps_another_book_out() -> None:
    observation, _sent = _observe(
        editions=lambda _book, _offset: httpx.Response(500, json={})
    )

    assert _isbn_lane(observation).status is ProviderStatus.NO_MATCH
    assert observation.audio_editions == ()
    _report(observation)


def test_this_work_is_kept_by_title_and_authors_without_an_edition() -> None:
    observation, _sent = _observe(
        companion_title=_TITLE,
        editions=lambda _book, _offset: httpx.Response(500, json={}),
    )

    lane = _isbn_lane(observation)
    assert lane.status is ProviderStatus.CANDIDATES
    assert observation.audio_editions == ()
    _report(observation)


def test_this_work_is_kept_by_the_author_without_its_producer_suffix() -> None:
    """The companion rule compares the record's author bare (#1880)."""
    credited = f"{_AUTHOR} - Graphic Audio"
    observation, _sent = _observe(
        companion_title=_TITLE,
        editions=lambda _book, _offset: httpx.Response(500, json={}),
        plan=_plan(credited),
    )

    assert _isbn_lane(observation).status is ProviderStatus.CANDIDATES
    report = _report(observation, credited)
    assert MetadataReport.from_json(report.to_json()) == report


def test_only_the_kept_books_edition_covers_are_offered() -> None:
    """The ISBN names two books; the one that is not this work brings none."""

    def editions(book: int, _offset: int) -> httpx.Response:
        return _page(
            {
                # Another recording's running time, so no edition links a book.
                **_edition(book, _LOCAL_SECONDS + 3_600, book_id=book),
                "image": {
                    "url": f"https://assets.hardcover.app/editions/{book}.jpg",
                    "width": 600,
                    "height": 600,
                },
                "language": {"code2": "en", "code3": None},
            }
        )

    result, _sent = _result(
        companion_title=_TITLE,
        other_books=(21,),
        editions=editions,
        plan=replace(_plan(), library_languages=("en",)),
    )

    assert [value.identity for value in result.observation.candidates] == [
        "hardcover-work-0000000020"
    ]
    assert [
        value.provenance.work_identity
        for value in result.cover_descriptors
        if value.provenance is not None
        and value.provenance.designation is CoverDesignation.LISTED_EDITION
    ] == ["hardcover-work-0000000020"]


def test_an_isbn_that_names_six_books_is_over_the_limit() -> None:
    observation, _sent = _observe(
        companion_title=_TITLE,
        other_books=(21, 22, 23, 24, 25),
        editions=lambda _book, _offset: _page(),
    )

    lane = _isbn_lane(observation)
    assert lane.status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
    assert lane.candidates == ()


def test_an_edition_row_of_another_isbn_names_nothing() -> None:
    observation, _sent = _observe(
        isbn=_OTHER_ISBN,
        editions=lambda book, _offset: _page(
            _edition(3, _LOCAL_SECONDS, book_id=book, asin="B0LINKED01")
        ),
    )

    assert _isbn_lane(observation).status is not ProviderStatus.CANDIDATES
    assert observation.audio_editions == ()
    _report(observation)


def test_a_book_no_edition_row_of_the_isbn_names_is_not_kept() -> None:
    """A book with no edition row joining it to the ISBN names nothing."""
    observation, _sent = _observe(
        isbn_rows=False,
        editions=lambda book, _offset: _page(
            _edition(3, _LOCAL_SECONDS, book_id=book, asin="B0LINKED01")
        ),
    )

    assert _isbn_lane(observation).status is not ProviderStatus.CANDIDATES
    assert observation.audio_editions == ()
    _report(observation)


def test_a_book_linked_only_by_editions_the_observation_drops_is_dropped() -> None:
    """Past the bound the observation keeps no edition, so no link stands."""
    # 10 editions per book: 20 together pass the bound of 16.

    def editions(book: int, _offset: int) -> httpx.Response:
        return _page(
            *(
                _edition(
                    book * 100 + index,
                    _LOCAL_SECONDS + index,
                    book_id=book,
                    asin=f"B0E{book:03d}{index:04d}",
                )
                for index in range(10)
            )
        )

    observation, _sent = _observe(search_books=(_SEARCH_BOOK,), editions=editions)

    assert _isbn_lane(observation).status is ProviderStatus.NO_MATCH
    # Dropping the companion book drops its editions, so the search's own
    # book keeps its editions again under the bound.
    assert {value.work_identity for value in observation.audio_editions} == {
        "hardcover-work-0000000010"
    }
    # The search's own book stays; the report replays honestly.
    assert [value.identity for value in observation.candidates] == [
        "hardcover-work-0000000010"
    ]
    _report(observation)


def test_a_retry_refits_the_companion_book_against_the_merged_editions() -> None:
    """A retry refits the companion books against what its merge keeps.

    The search's book holds sixteen audio editions and the companion lookup
    failed. Its retry finds another book linked by one counted edition, so the
    merge reads seventeen, past the bound, and keeps none. The companion book
    stood only on that edition, so it is dropped and the report publishes
    (#1468).
    """

    def editions(book: int, offset: int) -> httpx.Response:
        if offset:
            return _page()
        if book == _COMPANION_BOOK:
            return _page(_edition(3, _LOCAL_SECONDS + 40, book_id=book))
        return _page(
            *(
                _edition(1_000 + index, _LOCAL_SECONDS + index, book_id=book)
                for index in range(16)
            )
        )

    plan = _plan()
    original, _sent = _observe(
        search_books=(_SEARCH_BOOK,), editions=editions, isbn_fails=True
    )
    assert _isbn_lane(original).status is not ProviderStatus.CANDIDATES
    assert len(original.audio_editions) == 16
    selected = tuple(lane for lane in plan.lanes if lane.kind is ProviderQueryKind.ISBN)
    replacement, _sent = _observe(editions=editions, plan=replace(plan, lanes=selected))
    assert _isbn_lane(replacement).status is ProviderStatus.CANDIDATES

    merged = GenerateProviderRetrySuccessor._merged(
        cast("Any", GenerateProviderRetrySuccessor),
        plan,
        replace(original, authority="hardcover"),
        selected,
        replace(replacement, authority="hardcover"),
    )

    assert _isbn_lane(merged).status is ProviderStatus.NO_MATCH
    # Dropping the companion book drops its edition, so the search's book
    # keeps its sixteen again under the bound.
    assert {value.work_identity for value in merged.audio_editions} == {
        "hardcover-work-0000000010"
    }
    assert len(merged.audio_editions) == 16
    assert [value.identity for value in merged.candidates] == [
        "hardcover-work-0000000010"
    ]
    report = _report(merged)
    assert MetadataReport.from_json(report.to_json()) == report
