"""A search that ends a genres wait is kept (#2983).

Under Tidy and add, Automatic tidies a reviewed book no source gives a genre
once every lookup of the book has answered (#1347). ADR-0102 keeps the earlier
report where a search proposes the same, and the proposals say nothing of a
failed lookup, so its amendment keeps the search instead where the genres
waited only for one. Each work is driven through the real preparation pipeline
and guarded writer (`tests/support/rereading_library.py`).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mechanical_librarian.application.genre_lists import GenreListChangeRequest
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetFieldState,
)
from tests.support.genre_reports import genre_report
from tests.support.rereading_library import Reader, reader


def _looked_up(status: ProviderStatus, held: str = "Fantasy Fiction") -> MetadataReport:
    """A book holding a name the list renames, no source genre, and one lookup."""
    return genre_report(
        current=(held,),
        state=TargetFieldState.VALUE,
        genres=(),
        extra=(
            ProviderObservation(
                "second",
                status,
                query_kind=ProviderQueryKind.WORK,
                authority="open_library",
            ),
        ),
    )


def _waiting(
    tmp_path: Path,
    status: ProviderStatus = ProviderStatus.MALFORMED,
    *,
    option: str = "add",
    genres: str = "automatic",
) -> Reader:
    work = reader(
        tmp_path,
        _looked_up(status),
        options={"genres": option},
        genres=genres,
        publisher_preference="automatic",
    )
    assert not _writes(work)
    return work


def _writes(work: Reader) -> bool:
    """Whether Automatic has a genre list to write, not a kept value."""
    queued = work.queued("genres")
    return queued is not None and queued.outcome == "candidate"


@pytest.mark.parametrize(
    "status",
    [
        ProviderStatus.MALFORMED,
        ProviderStatus.OVERSIZED,
        ProviderStatus.QUERY_LIMIT_EXCEEDED,
        ProviderStatus.UNAVAILABLE,
    ],
    ids=str,
)
@pytest.mark.parametrize(
    "answer",
    [ProviderStatus.NO_MATCH, ProviderStatus.CANDIDATE_LIMIT_EXCEEDED],
    ids=str,
)
def test_a_search_that_answers_the_failed_lookup_tidies_the_book(
    tmp_path: Path, status: ProviderStatus, answer: ProviderStatus
) -> None:
    work = _waiting(tmp_path, status)
    case_before = work.case_id()
    answered = _looked_up(answer)
    work.read(answered, scheduled=True)
    assert work.case_id() != case_before
    assert work.load().report_id == answered.report_id
    queued = work.queued("genres")
    assert queued is not None
    assert work.store.write(queued).plan.desired_value == ["Fantasy"]


def test_a_book_whose_wait_ended_keeps_everything_at_its_next_search(
    tmp_path: Path,
) -> None:
    """The exception is spent once: the report now kept names no failure."""
    work = _waiting(tmp_path)
    work.read(_looked_up(ProviderStatus.NO_MATCH), scheduled=True)
    case_before, report_before = work.case_id(), work.load().report_id
    work.read(_looked_up(ProviderStatus.CANDIDATE_LIMIT_EXCEEDED), scheduled=True)
    assert (work.case_id(), work.load().report_id) == (case_before, report_before)


def test_a_book_whose_lookup_still_fails_keeps_everything(tmp_path: Path) -> None:
    work = _waiting(tmp_path)
    case_before = work.case_id()
    work.read(_looked_up(ProviderStatus.OVERSIZED), scheduled=True)
    assert work.case_id() == case_before
    assert not _writes(work)


@pytest.mark.parametrize(
    ("option", "genres"),
    [("fill_empty", "automatic"), ("replace", "automatic"), ("add", "ask")],
)
def test_genres_that_do_not_wait_keep_everything(
    tmp_path: Path, option: str, genres: str
) -> None:
    """Under the other choices, or with genres on Ask me, nothing waited."""
    work = _waiting(tmp_path, option=option, genres=genres)
    case_before = work.case_id()
    work.read(_looked_up(ProviderStatus.NO_MATCH), scheduled=True)
    assert work.case_id() == case_before


def test_genres_the_owner_pinned_keep_everything(tmp_path: Path) -> None:
    """The owner holds the field, so a lookup is not what it waits for."""
    work = _waiting(tmp_path)
    work.store.decide("pin", destination="genres")
    case_before = work.case_id()
    work.read(_looked_up(ProviderStatus.NO_MATCH), scheduled=True)
    assert work.case_id() == case_before
    assert not _writes(work)


def test_a_book_without_a_review_keeps_everything(tmp_path: Path) -> None:
    """Tidy and add reaches only a book with a review, so with none its genres
    wait for nothing. Its package and lineage name no case."""
    work = _waiting(tmp_path)
    connection = work.store.repository._connection
    report_before = work.load().report_id
    triggers = connection.execute(
        "SELECT name,sql FROM sqlite_schema WHERE type='trigger'"
    ).fetchall()
    for name, _ in triggers:
        connection.execute(f'DROP TRIGGER "{name}"')
    for table in ("current_review_packages", "current_review_case_lineages"):
        connection.execute(f"UPDATE {table} SET review_case_id=NULL,outcome='no_case'")
    for _, sql in triggers:
        connection.execute(sql)
    connection.commit()
    work.read(_looked_up(ProviderStatus.NO_MATCH), scheduled=True)
    assert connection.execute(
        "SELECT report_id FROM current_metadata_reports"
    ).fetchall() == [(report_before,)]


def test_the_wait_is_read_with_the_librarys_own_list(tmp_path: Path) -> None:
    """The shipped list does not know the name the book holds; the library's
    list renames it, so its genres waited and the search is kept."""
    held = "Zzqx Shelf"
    work = reader(
        tmp_path,
        _looked_up(ProviderStatus.MALFORMED, held),
        options={"genres": "add"},
        genres="automatic",
        publisher_preference="automatic",
    )
    work.store.repository.record_genre_list_change(
        GenreListChangeRequest(
            work.report.target.library,
            0,
            "map_name",
            name=held,
            genres=(genre_id_for_starter("Horror"),),
        ),
        "a" * 64,
        work.now,
    )
    work.drain()
    assert not _writes(work)
    work.read(_looked_up(ProviderStatus.NO_MATCH, held), scheduled=True)
    queued = work.queued("genres")
    assert queued is not None
    assert work.store.write(queued).plan.desired_value == ["Horror"]
