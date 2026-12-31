"""A source that could not answer at a reading is not evidence (#2357, #2713).

docs/product/automation-policy.md, "Evidence": source outages are operational
facts, never evidence that a value is absent. ADR-0102 decision 5 ("Failed
search", as amended by #2357 and #2713) compares a reading of a book, a
scheduled search or any other, with the report it would replace source by
source: when a source that answered there could not answer now, the reading
keeps the case, its decisions and its report, and the book is read again
within the week. A source that had already failed there changes nothing
either way, so the other sources' answers decide.

Each work is driven through the real ReviewPreparationPipeline, publication
receipt, proposal, admission, projection and guarded writer; only the library
and the sources are fake (`tests/support/rereading_library.py`). These began
as the December automatic-decisions audit's proofs.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.level_reconciliation import (
    case_level_unreconciled,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    RESEARCH_INTERVAL_SECONDS,
    SQLiteReviewPreparationRepository,
    _newly_failed,
    matching_check_counts,
)
from mechanical_librarian.application.genre_lists import GenreListChangeRequest
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from mechanical_librarian.domain.metadata_report import (
    PROVIDER_RECOVERY_ELIGIBLE_STATUSES,
    MetadataReport,
    ProviderObservation,
    ProviderStatus,
)
from mechanical_librarian.domain.proposal_set import admitted_source_records
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.genre_reports import sourced_genre_report
from tests.support.level_answers import SYNOPSIS, _refused, _synopsis
from tests.support.level_answers import _report as _refused_report
from tests.support.refused_identities import PROVIDER
from tests.support.rereading_library import Reader, reader

LIBRARY_TITLE = "Example Series 03 - Example Title"
FIRST = "Example Title"  # what Hardcover says
SECOND = "Another Title"  # what Open Library says


def _unavailable(
    report: MetadataReport,
    name: str,
    status: ProviderStatus = ProviderStatus.UNAVAILABLE,
) -> MetadataReport:
    """The same read with source `name` unreachable this time, or answering
    with something that cannot be read: its observation is the one that
    leaves, with no record."""
    assert any(value.provider == name for value in report.providers)
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=tuple(
            ProviderObservation(name, status, authority=name)
            if value.provider == name
            else value
            for value in report.providers
        ),
    )


def _two_sources_disagree(*, third_source_down: bool = False) -> MetadataReport:
    return isbn_title_report(titles=(FIRST, SECOND), failed=third_source_down)


def _automatic_title_reader(tmp_path: Path, report: MetadataReport) -> Reader:
    work = reader(tmp_path, report, title_layout="automatic")
    # Two sources name two titles: the title is the owner's to choose, and
    # Automatic decides and queues nothing.
    assert work.offered("title") == [FIRST, SECOND, LIBRARY_TITLE]
    assert work.automatic("title") == [] and work.queued("title") is None
    return work


def _assert_nothing_decided_for_the_owner(work: Reader) -> None:
    queued = work.queued("title")
    if queued is not None:
        work.load()
        written = work.store.write(queued)
        pytest.fail(
            "Automatic wrote the title while a source that disagreed could not "
            f"answer: {written.plan.pre_value!r} -> {written.plan.desired_value!r}"
        )


def _mark(work: Reader) -> int:
    (mark,) = work.store.repository._connection.execute(
        "SELECT research_not_before FROM review_preparation_work"
    ).fetchone()
    assert type(mark) is int
    return mark


@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduled", "ordinary"])
@pytest.mark.parametrize(
    "status",
    [ProviderStatus.UNAVAILABLE, ProviderStatus.MALFORMED, ProviderStatus.OVERSIZED],
    ids=str,
)
@pytest.mark.parametrize(
    "third_source_down", [False, True], ids=["complete", "earlier_failure"]
)
def test_a_read_with_a_disagreeing_source_down_decides_nothing(
    tmp_path: Path, third_source_down: bool, status: ProviderStatus, scheduled: bool
) -> None:
    """Over a complete report an outage was held at a scheduled search before
    #2357. A third source that was already unreachable when the work was first
    read, and stays so, no longer switches the protection off, an answer that
    cannot be read (a maintenance page served with status 200, say) is no
    answer either, and any other reading of the same file, such as an upgrade
    or a library edit that asks the sources live, holds the same way (#2713)."""
    report = _two_sources_disagree(third_source_down=third_source_down)
    work = _automatic_title_reader(tmp_path, report)
    case_before = work.case_id()
    work.read(_unavailable(report, "open_library", status), scheduled=scheduled)
    _assert_nothing_decided_for_the_owner(work)
    assert work.case_id() == case_before
    assert work.automatic("title") == []
    # The source that could not answer is asked again within the week.
    assert _mark(work) == work.now + RESEARCH_INTERVAL_SECONDS


@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduled", "ordinary"])
def test_a_source_down_holds_back_what_the_others_changed(
    tmp_path: Path, scheduled: bool
) -> None:
    """Hardcover now agrees with Open Library, but Open Library could not be
    asked: its title still counts, so nothing changes until it answers."""
    report = _two_sources_disagree(third_source_down=True)
    work = _automatic_title_reader(tmp_path, report)
    case_before = work.case_id()
    agreeing = isbn_title_report(titles=(SECOND, SECOND), failed=True)
    work.read(_unavailable(agreeing, "open_library"), scheduled=scheduled)
    _assert_nothing_decided_for_the_owner(work)
    assert work.case_id() == case_before


@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduled", "ordinary"])
def test_a_source_that_had_already_failed_holds_nothing_back(
    tmp_path: Path, scheduled: bool
) -> None:
    """A source that could not answer at the earlier read either supported no
    value there, so its failure now changes nothing: the two sources that
    answered now agree, and the search takes the ordinary path."""
    report = _two_sources_disagree(third_source_down=True)
    work = _automatic_title_reader(tmp_path, report)
    case_before = work.case_id()
    agreeing = isbn_title_report(titles=(SECOND, SECOND), failed=True)
    work.read(agreeing, scheduled=scheduled)
    assert work.case_id() != case_before
    assert work.offered("title") == [SECOND, LIBRARY_TITLE]
    queued = work.queued("title")
    assert queued is not None
    work.load()
    assert work.store.write(queued).plan.desired_value == SECOND


@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduled", "ordinary"])
def test_a_read_with_a_source_down_keeps_the_owners_waiting_choice(
    tmp_path: Path, scheduled: bool
) -> None:
    """The owner's answer stays queued and is not asked again, though one
    source that disagreed could not answer and a third had already failed."""
    report = _two_sources_disagree(third_source_down=True)
    # Title is Ask me; Automatic is on (for the publisher only).
    work = reader(
        tmp_path, report, title_layout="ask", publisher_preference="automatic"
    )
    chosen = work.store.decide("accept", {"kind": "text", "value": SECOND})

    def waiting() -> list[object]:
        return [
            json.loads(document)["selected_value"]
            for document in work.store.repository.pending_field_effect_decision_documents(
                100
            )
            if json.loads(document).get("destination") == "title"
        ]

    assert waiting() == [chosen.selected_value]
    work.read(_unavailable(report, "open_library"), scheduled=scheduled)
    assert work.carry_outcomes() == [], work.carry_outcomes()
    assert waiting() == [chosen.selected_value]


@pytest.mark.parametrize("written", [False, True], ids=["unwritten", "written"])
@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduled", "ordinary"])
def test_a_genre_list_change_during_a_kept_read_prepares_the_genres_again(
    tmp_path: Path, scheduled: bool, written: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner answers for a genre name while the book is read, and a
    source is down at that read. The report stays, and its genres are read
    again under the list as it is now, not a week later (#1347). A report
    from before a write the product verified is never proposed from, so its
    book waits for the next search, and is not read again and again while the
    source stays down (`Reader.read` allows one reading)."""
    report = sourced_genre_report(
        ("hardcover", "hardcover", ("Werewolves", "Fantasy"), ()),
        ("open_library", "open_library", (), ()),
    )
    work = reader(tmp_path, report, genres="ask", publisher_preference="automatic")
    case_before, report_before = work.case_id(), work.load().report_id
    assert work.offered("genres") == [["Fantasy"]]

    def answer(repository: SQLiteMetadataReportRepository) -> None:
        kept = repository.record_genre_list_change(
            GenreListChangeRequest(
                report.target.library,
                0,
                "map_name",
                name="Werewolves",
                genres=(genre_id_for_starter("Horror"),),
            ),
            "a" * 64,
            work.now,
        )
        # The reading runs, so the change leaves its work alone.
        assert kept.restarted == 0

    work.during = answer
    if written:
        monkeypatch.setattr(
            SQLiteReviewPreparationRepository,
            "_predates_verified_write",
            lambda *_: True,
        )
    work.read(_unavailable(report, "open_library"), scheduled=scheduled)
    assert (work.case_id() == case_before) is written
    assert work.load().report_id == report_before
    assert work.offered("genres") == [["Fantasy"] if written else ["Fantasy", "Horror"]]
    assert _mark(work) == work.now + RESEARCH_INTERVAL_SECONDS


@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduled", "ordinary"])
def test_a_book_matching_save_during_a_kept_read_checks_the_book(
    tmp_path: Path, scheduled: bool
) -> None:
    """Book matching is saved while the book is read, and a source is down at
    that read. The save leaves the running work alone and the reading keeps
    the case, which was checked at the level before: it is checked at the new
    one when the reading ends, not at the next start or save, and its
    automatic writes stop waiting for it (#2991)."""
    report = _two_sources_disagree()
    work = _automatic_title_reader(tmp_path, report)
    connection = work.store.repository._connection
    case_before = work.case_id()
    assert matching_check_counts(connection, "identifier") == (1, 0, 0)

    def save(repository: SQLiteMetadataReportRepository) -> None:
        repository.align_book_matching("title_and_creator", work.now)
        # The reading runs, so the check waits for it.
        assert matching_check_counts(repository._connection, "title_and_creator") == (
            1,
            1,
            0,
        )

    work.during = save
    work.read(_unavailable(report, "open_library"), scheduled=scheduled)
    assert work.case_id() == case_before
    assert matching_check_counts(connection, "title_and_creator") == (1, 0, 0)
    assert not case_level_unreconciled(connection, case_before)
    assert connection.execute(
        "SELECT stage,state FROM review_preparation_work"
    ).fetchone() == ("complete", "complete")
    # The check keeps the reading's own mark: the book is still asked again
    # within the week.
    assert _mark(work) == work.now + RESEARCH_INTERVAL_SECONDS


@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduled", "ordinary"])
def test_a_book_matching_save_during_a_kept_read_proposes_a_book_with_no_case(
    tmp_path: Path, scheduled: bool
) -> None:
    """The same for a finished book with no case, whose stored report the wider
    level fills an empty description from (#2927)."""
    report = _refused_report(_refused(_synopsis()), actionable=False)
    work = reader(tmp_path, report, description_fill="automatic")
    connection = work.store.repository._connection

    def state() -> tuple[str, str | None]:
        return connection.execute(
            "SELECT outcome,no_case_level FROM review_preparation_work"
        ).fetchone()

    assert state() == ("no_case", "identifier")

    work.during = lambda repository: repository.align_book_matching(
        "title_and_creator", work.now
    )
    work.read(_unavailable(report, PROVIDER), scheduled=scheduled)

    assert state()[0] == "case"
    assert work.load().report_id == report.report_id
    assert work.offered("description") == [SYNOPSIS]


# The comparison itself, lane by lane: two ISBNs, so each source asks two
# lanes. A lane is the same lane when its identity (its query) is the same.
_TWO_ISBNS = (("9780306406157", "ebook"), ("9781861972712", "ebook"))


def _lanes(
    *down: tuple[str, int], empty: tuple[tuple[str, int], ...] = ()
) -> MetadataReport:
    """Both sources over two ISBNs, the lanes in `down` unreachable and those
    in `empty` answering that they found nothing."""
    statuses = dict.fromkeys(down, ProviderStatus.UNAVAILABLE)
    statuses.update(dict.fromkeys(empty, ProviderStatus.NO_MATCH))
    return isbn_title_report(
        titles=(FIRST, SECOND), isbns=_TWO_ISBNS, lane_statuses=statuses
    )


@pytest.mark.parametrize(
    ("prior", "now", "anew"),
    [
        pytest.param((), (), False, id="all_answer"),
        pytest.param((), (("open_library", 1),), True, id="lane_fails"),
        pytest.param(
            (("open_library", 1),), (("open_library", 1),), False, id="same_lane"
        ),
        pytest.param(
            (("open_library", 1),), (("open_library", 0),), True, id="other_lane"
        ),
        pytest.param(
            (("open_library", 0), ("open_library", 1)),
            (("open_library", 0), ("open_library", 1)),
            False,
            id="still_down",
        ),
        pytest.param(
            (("open_library", 1),),
            (("open_library", 1), ("hardcover", 0)),
            True,
            id="other_source",
        ),
    ],
)
def test_sources_are_compared_lane_by_lane(
    prior: tuple[tuple[str, int], ...],
    now: tuple[tuple[str, int], ...],
    anew: bool,
) -> None:
    assert _newly_failed(_lanes(*now), _lanes(*prior)) is anew


def test_a_lane_is_compared_by_its_own_status_not_the_sources() -> None:
    """A source whose answering lane found nothing beside a lane that could
    not be reached takes the failure as its own status. It still answered on
    that lane, so only a lane that had not failed is a failure anew."""
    one_empty = _lanes(("open_library", 1), empty=(("open_library", 0),))
    assert one_empty.providers[1].status in PROVIDER_RECOVERY_ELIGIBLE_STATUSES
    # Found nothing on lane 0 and was down on lane 1 before, and still is.
    assert not _newly_failed(one_empty, one_empty)
    # Down on lane 1 before while lane 0 found nothing; now lane 0 is down.
    assert _newly_failed(_lanes(("open_library", 0), ("open_library", 1)), one_empty)


def test_a_candidate_lost_beside_a_failing_lane_is_an_answer() -> None:
    """Lane 1 was down before and still is, and lane 0 now finds nothing
    where it listed a title. The source matched no record it could carry
    (ADR-0111), so no lookup was held back: the loss is its answer. A carried
    record lost this way is a failure anew; `tests/unit/test_record_lookup.py`
    proves that through the Hardcover adapter."""
    lost = _lanes(("open_library", 1), empty=(("open_library", 0),))
    before = _lanes(("open_library", 1))
    assert before.providers[1].candidates and not lost.providers[1].candidates
    assert admitted_source_records(before) == ()
    assert not _newly_failed(lost, before)
    # With every lane answering, a lost title is an answer too.
    assert not _newly_failed(_lanes(empty=(("open_library", 0),)), _lanes())


def test_a_source_down_as_a_whole_before_holds_nothing_back() -> None:
    """Open Library failed as a whole at the earlier read and fails again now,
    one lane or both; a source missing from the earlier read is the same."""
    before = _unavailable(_lanes(), "open_library")
    assert not _newly_failed(_unavailable(_lanes(), "open_library"), before)
    assert not _newly_failed(_lanes(("open_library", 0)), before)
    missing = isbn_title_report(titles=(FIRST,), isbns=_TWO_ISBNS)
    assert not _newly_failed(_unavailable(_lanes(), "open_library"), missing)
    # A source that answered and now fails as a whole has failed anew.
    assert _newly_failed(_unavailable(_lanes(), "open_library"), _lanes())


@pytest.mark.parametrize(
    "status", [ProviderStatus.MALFORMED, ProviderStatus.OVERSIZED], ids=str
)
def test_an_unreadable_lane_is_a_failure(status: ProviderStatus) -> None:
    """Both of Open Library's lanes come back unreadable and its title is
    gone. That is no evidence the title is absent, so the source has failed
    anew; the same lanes unreadable before as well hold nothing back."""
    both = (("open_library", 0), ("open_library", 1))
    now = isbn_title_report(
        titles=(FIRST, SECOND),
        isbns=_TWO_ISBNS,
        lane_statuses=dict.fromkeys(both, status),
    )
    assert not now.providers[1].candidates
    assert _newly_failed(now, _lanes())
    assert not _newly_failed(now, now)


def test_a_candidate_limit_is_an_answer() -> None:
    """ADR-0102 decision 5: a candidate limit is an answer, and #2357 keeps
    it one, so a lane that now hits it is not a failure."""
    limited = isbn_title_report(
        titles=(FIRST, SECOND),
        isbns=_TWO_ISBNS,
        lane_statuses={("open_library", 1): ProviderStatus.CANDIDATE_LIMIT_EXCEEDED},
    )
    assert not _newly_failed(limited, _lanes())


def test_an_answered_question_is_not_asked_again_because_a_source_was_down(
    tmp_path: Path,
) -> None:
    """The owner kept what the library has. An ordinary reading with one of
    the two sources down keeps the case, so the question is not asked again
    on no new information, and nothing is written (#2713)."""
    report = _two_sources_disagree()
    work = _automatic_title_reader(tmp_path, report)
    work.store.decide("keep_current")
    case_before = work.case_id()
    work.read(_unavailable(report, "open_library"), scheduled=False)
    assert work.case_id() == case_before
    assert work.carry_outcomes() == []
    assert work.queued("title") is None


def test_a_kept_reading_is_compared_with_the_report_before_the_outage(
    tmp_path: Path,
) -> None:
    """An ordinary reading with Open Library down keeps the case and marks the
    work a week on. The weekly search, still without Open Library, keeps it
    again; once both sources answer and agree, the search is compared with
    the report from before the outage and takes the ordinary path."""
    report = _two_sources_disagree()
    work = _automatic_title_reader(tmp_path, report)
    case_before = work.case_id()
    work.read(_unavailable(report, "open_library"), scheduled=False)
    assert work.case_id() == case_before
    assert _mark(work) == work.now + RESEARCH_INTERVAL_SECONDS
    # The kept reading does not start another before its mark.
    readings = len(work.researched)
    for _ in range(3):
        work.drain()
    assert len(work.researched) == readings
    work.read(_unavailable(report, "open_library"), scheduled=True)
    assert work.case_id() == case_before
    assert _mark(work) == work.now + RESEARCH_INTERVAL_SECONDS
    work.read(isbn_title_report(titles=(SECOND, SECOND)), scheduled=True)
    assert work.case_id() != case_before
    assert work.offered("title") == [SECOND, LIBRARY_TITLE]
