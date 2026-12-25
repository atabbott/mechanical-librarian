"""Closed owner-facing preparation presentation vocabulary."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import review_preparation, review_scans
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.preparation_presentation import (
    refresh_preparation_presentation,
)
from mechanical_librarian.domain.preparation_presentation import (
    PreparationActiveBook,
    PreparationCompletion,
    PreparationPassage,
    PreparationPresentation,
    PreparationRunState,
    PreparationTrigger,
    PreparationTriggerRecord,
)
from tests.support.preparation_pipeline import PRODUCER, entry


class _IntSubclass(int):
    pass


class _StrSubclass(str):
    pass


@pytest.mark.parametrize("value", [True, _IntSubclass(1), -1])
@pytest.mark.parametrize("field", ["ready", "failed"])
def test_passage_rejects_noncanonical_outcome_counts(field: str, value: int) -> None:
    values = {
        "read": 2,
        "searches_finished": 2,
        "compared": 2,
        "checked": 2,
        "ready": 1,
        "failed": 1,
    }
    values[field] = value

    with pytest.raises(ValueError, match="passage is invalid"):
        PreparationPassage(**values)


def test_passage_rejects_later_stage_above_earlier_stage() -> None:
    with pytest.raises(ValueError, match="passage is unordered"):
        PreparationPassage(1, 2, 0, 0, 0, 0)


def _presentation(
    *,
    state: PreparationRunState = PreparationRunState.RUNNING,
    active: tuple[PreparationActiveBook, ...] = (),
    completions: tuple[PreparationCompletion, ...] = (),
    passage: PreparationPassage | None = None,
    total: int = 2,
) -> PreparationPresentation:
    return PreparationPresentation(
        run_id="preparation_run_" + "a" * 64,
        state=state,
        triggers=(
            PreparationTriggerRecord(
                PreparationTrigger.MANUAL_SCAN,
                1,
                100,
                100,
            ),
        ),
        passage=passage or PreparationPassage(2, 1, 1, 1, 1, 0),
        active_books=active,
        active_overflow=0,
        recent_completions=completions,
        throughput_per_minute=1.0,
        started_at=100,
        updated_at=101,
        completed_at=101
        if state
        in {
            PreparationRunState.COMPLETED_CLEAN,
            PreparationRunState.COMPLETED_WITH_FAILURES,
            PreparationRunState.DISMISSED,
        }
        else None,
        total=total,
    )


def test_presentation_bounds_private_book_lists() -> None:
    active = tuple(
        PreparationActiveBook(f"Book {index}", "Reading") for index in range(6)
    )
    completions = tuple(
        PreparationCompletion(f"Book {index}", "ready", 100 + index)
        for index in range(9)
    )

    with pytest.raises(ValueError, match="presentation is invalid"):
        _presentation(active=active)
    with pytest.raises(ValueError, match="presentation is invalid"):
        _presentation(completions=completions)


def test_preparation_book_names_use_the_exact_2048_byte_utf8_boundary() -> None:
    exact = "界" * 682 + "ab"
    assert len(exact.encode("utf-8")) == 2048
    PreparationActiveBook(exact, "Reading")
    PreparationCompletion(exact, "ready", 100)

    for invalid in (exact + "c", _StrSubclass("Book")):
        with pytest.raises(ValueError, match="active preparation book is invalid"):
            PreparationActiveBook(invalid, "Reading")
        with pytest.raises(ValueError, match="preparation completion is invalid"):
            PreparationCompletion(invalid, "ready", 100)


def test_only_completed_presentation_is_dismissible() -> None:
    assert not _presentation().dismissible
    assert _presentation(state=PreparationRunState.COMPLETED_CLEAN).dismissible
    assert _presentation(state=PreparationRunState.COMPLETED_WITH_FAILURES).dismissible


@pytest.mark.parametrize(
    "run_id",
    (
        "preparation_run_" + "a" * 63,
        "preparation_run_" + "A" * 64,
        _StrSubclass("preparation_run_" + "a" * 64),
    ),
)
def test_presentation_rejects_noncanonical_run_identity(run_id: str) -> None:
    with pytest.raises(ValueError, match="preparation presentation is invalid"):
        replace(_presentation(), run_id=run_id)


def test_failed_outcomes_are_independent_but_all_counts_are_bounded_by_total() -> None:
    early_failures = PreparationPassage(2, 1, 1, 0, 0, 2)
    assert _presentation(passage=early_failures).passage.failed == 2
    both_outcomes = PreparationPassage(1, 1, 1, 1, 1, 1)
    assert _presentation(passage=both_outcomes, total=1).passage == both_outcomes

    with pytest.raises(ValueError, match="presentation is invalid"):
        _presentation(passage=PreparationPassage(2, 2, 2, 2, 2, 0), total=1)
    with pytest.raises(ValueError, match="presentation is invalid"):
        _presentation(passage=PreparationPassage(1, 1, 1, 1, 0, 2), total=1)
    with pytest.raises(ValueError, match="presentation is invalid"):
        _presentation(passage=PreparationPassage(3, 1, 1, 1, 1, 0), total=2)


def test_a_reviewer_change_is_the_eighth_preparation_trigger() -> None:
    # The persisted ordinal is the enum position, and the presentation CHECK
    # admits it (`trigger_ordinal BETWEEN 0 AND 7`).
    assert PreparationTrigger("book_linked") is PreparationTrigger.BOOK_LINKED
    assert tuple(PreparationTrigger).index(PreparationTrigger.BOOK_LINKED) == 6
    assert PreparationTrigger("reviewer_changed") is PreparationTrigger.REVIEWER_CHANGED
    assert tuple(PreparationTrigger).index(PreparationTrigger.REVIEWER_CHANGED) == 7
    assert len(PreparationTrigger) == 8
    record = PreparationTriggerRecord(PreparationTrigger.REVIEWER_CHANGED, 2, 100, 101)
    assert record.to_data()["trigger"] == "reviewer_changed"


def test_the_presentation_table_admits_a_reviewer_change_trigger_row() -> None:
    import sqlite3

    from mechanical_librarian.adapters.persistence import schema

    connection = sqlite3.connect(":memory:")
    connection.execute(schema._REVIEW_PREPARATION_PRESENTATION_SQL)
    text = schema._REVIEW_PREPARATION_PRESENTATION_SQL
    assert "'matching_changed','book_linked','reviewer_changed')" in text
    assert "trigger_ordinal BETWEEN 0 AND 7" in text
    connection.execute(
        "INSERT INTO review_preparation_presentation(row_id,row_kind,run_id,"
        "trigger,trigger_ordinal,accepted_count,first_accepted_at,"
        "last_accepted_at,updated_at) VALUES('trigger:reviewer_changed',"
        "'trigger',?,?,7,1,1,1,1)",
        ("preparation_run_" + "0" * 64, "reviewer_changed"),
    )


def _discovered_run(
    path: Path, libraries: tuple[tuple[str, str, int], ...]
) -> SQLiteMetadataReportRepository:
    """A repository whose owner-triggered run has discovered each library."""

    repository = open_repository(path)
    for index, (library, library_id, _works) in enumerate(libraries):
        repository.request_review_scan(
            "primary",
            library,
            library_id,
            PRODUCER,
            10 + index,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
    for index, (library, library_id, works) in enumerate(libraries):
        discovery = repository.claim_review_pipeline_action(20 + index * 2)
        assert discovery is not None and discovery.library == library
        repository.complete_review_discovery(
            discovery,
            1,
            f"{index + 1:064x}",
            tuple(
                replace(
                    entry(f"{library}-{item:05d}", f"{index:032x}{item:032x}"),
                    library=library,
                    library_id=library_id,
                )
                for item in range(works)
            ),
            21 + index * 2,
        )
    return repository


def test_discovery_presentation_refresh_grows_linearly(tmp_path: Path) -> None:
    """Completing a discovery under a visible run costs VM steps linear in its
    works: the refresh once matched each work's enrollment by scanning every
    presentation row, so doubling a library nearly tripled the cost (#919).
    """

    def steps(works: int) -> int:
        repository = open_repository(tmp_path / f"{works}.sqlite3")
        repository.request_review_scan(
            "primary",
            "fiction",
            "lib-1",
            PRODUCER,
            10,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
        discovery = repository.claim_review_pipeline_action(11)
        assert discovery is not None
        entries = tuple(
            entry(f"item-{item:05d}", f"{item:064x}") for item in range(works)
        )
        count = 0

        def tick() -> int:
            nonlocal count
            count += 1
            return 0

        repository._connection.set_progress_handler(tick, 1)
        repository.complete_review_discovery(discovery, 1, "a" * 64, entries, 12)
        repository._connection.set_progress_handler(None, 0)
        rows = repository._connection.execute(
            "SELECT COUNT(*) FROM review_preparation_presentation WHERE row_kind='work'"
        ).fetchone()
        repository.close()
        assert rows == (works,)
        return count

    assert steps(500) / steps(250) <= 2.3


def test_refresh_leaves_a_completed_enrollments_works_alone(tmp_path: Path) -> None:
    """A run's refresh observes only works under an open enrollment; a
    completed library keeps the observations it finished with.
    """

    repository = _discovered_run(
        tmp_path / "application.sqlite3",
        (("fiction", "lib-1", 2), ("history", "lib-2", 2)),
    )
    connection = repository._connection
    connection.execute(
        "UPDATE review_preparation_scans SET state='completed',updated_at=30 "
        "WHERE library_name='fiction'"
    )
    refresh_preparation_presentation(connection, 30)
    connection.commit()
    assert connection.execute(
        "SELECT scan.library_name,enrollment.cycle_state "
        "FROM review_preparation_presentation AS enrollment "
        "JOIN review_preparation_scans AS scan ON scan.scan_id=enrollment.scan_id "
        "WHERE enrollment.row_kind='enrollment' ORDER BY scan.library_name"
    ).fetchall() == [("fiction", "completed"), ("history", "processing")]

    def work_rows() -> dict[str, list[tuple[object, ...]]]:
        rows: dict[str, list[tuple[object, ...]]] = {}
        for library, *row in connection.execute(
            "SELECT scan.library_name,presentation.row_id,presentation.work_stage,"
            "presentation.current_work_state,presentation.work_outcome,"
            "presentation.updated_at,presentation.completion_sequence "
            "FROM review_preparation_presentation AS presentation "
            "JOIN review_preparation_scans AS scan ON scan.scan_id=presentation.scan_id "
            "WHERE presentation.row_kind='work' ORDER BY presentation.row_id"
        ):
            rows.setdefault(library, []).append(tuple(row))
        return rows

    before = work_rows()
    connection.execute(
        "UPDATE review_preparation_work SET state='running',updated_at=40"
    )
    refresh_preparation_presentation(connection, 41)
    connection.commit()
    after = work_rows()
    repository.close()

    assert len(before["fiction"]) == len(before["history"]) == 2
    assert after["fiction"] == before["fiction"]
    assert all(row[2] != "running" for row in before["history"])
    assert [row[2:5] for row in after["history"]] == [("running", None, 40)] * 2


def test_a_scan_settled_past_its_rediscoveries_ends_an_enrollment_with_no_cycle(
    tmp_path: Path,
) -> None:
    """A Scan now made while a closed scan is open again only to project
    requeued work (`_reopen_latest_scan`, as Resume or a failed cover answer
    opens it) under a run that has since completed is accepted with only a
    pending cycle. When that scan settles past its three rediscoveries, the
    pending cycle ends with it. It once left the enrollment with no cycle,
    which the table refuses: every claim failed from then on, and so did
    every claim after a restart. This is that stored state, so the test is
    also the proof that an install holding it starts preparing again.

    Negative control: with `COALESCE(cycle_id,pending_cycle_id)` dropped from
    `_adopt_enrollment_states`, the claim fails the table's CHECK constraint.
    """
    repository = _discovered_run(
        tmp_path / "application.sqlite3", (("fiction", "lib-1", 1),)
    )
    connection = repository._connection
    (work_id,) = connection.execute(
        "SELECT work_id FROM review_preparation_work"
    ).fetchone()
    connection.execute(
        "UPDATE review_preparation_work SET state='failed',failure_code='transient',"
        "updated_at=30"
    )
    connection.execute("UPDATE review_preparation_scans SET refresh_count=3")
    connection.commit()
    assert repository.claim_review_pipeline_action(31) is None
    assert connection.execute(
        "SELECT state FROM review_preparation_scans"
    ).fetchone() == ("completed",)
    assert connection.execute(
        "SELECT state FROM review_preparation_presentation WHERE row_id='run'"
    ).fetchone() == ("completed_clean",)

    connection.execute("BEGIN IMMEDIATE")
    review_preparation._reopen_latest_scan(connection, work_id, 32)
    # A reopen once kept the closed run's rediscoveries; a store written
    # then holds them still.
    connection.execute("UPDATE review_preparation_scans SET refresh_count=3")
    connection.execute("COMMIT")
    repository.request_review_scan(
        "primary",
        "fiction",
        "lib-1",
        PRODUCER,
        33,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )
    assert connection.execute(
        "SELECT state,rescan_requested,refresh_count FROM review_preparation_scans"
    ).fetchone() == ("processing", 1, 3)
    assert connection.execute(
        "SELECT cycle_id IS NULL,pending_cycle_id IS NULL,cycle_state "
        "FROM review_preparation_presentation WHERE row_kind='enrollment'"
    ).fetchone() == (1, 0, "queued")

    assert repository.claim_review_pipeline_action(34) is None
    assert connection.execute(
        "SELECT state,rescan_requested FROM review_preparation_scans"
    ).fetchone() == ("completed", 0)
    assert connection.execute(
        "SELECT cycle_id IS NULL,pending_cycle_id IS NULL,cycle_state "
        "FROM review_preparation_presentation WHERE row_kind='enrollment'"
    ).fetchone() == (0, 1, "completed")
    assert connection.execute(
        "SELECT state FROM review_preparation_presentation WHERE row_id='run'"
    ).fetchone() == ("completed_clean",)
    repository.close()


@pytest.mark.parametrize("scan", ["closed", "reopened"])
def test_scan_now_on_a_finished_library_of_an_open_run_leaves_a_store_that_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scan: str
) -> None:
    """Scan now on a library whose enrollment finished in a run another
    library keeps open makes the finished cycle's works live again, and
    they show the authoritative works as they stand: the press's own
    requeue of a failed cover answer (`make_failed_cover_answers_due`) has
    queued the closed scan's work again, or an earlier requeue with no
    trigger, as Resume's, has the scan open again projecting it. The
    works kept the finished cycle's observations, under the closed scan's
    new cycle or, for the open scan, the pending cycle beside its own, and
    the store refused to open until a discovery refreshed them.

    Negative control: with the refresh of a finished cycle's works dropped
    from `accept_preparation_trigger`, both stores are refused; with their
    move to the new cycle made for an active scan too, the reopened scan's
    store is refused."""
    path = tmp_path / "application.sqlite3"
    repository = _discovered_run(
        path, (("fiction", "lib-1", 1), ("history", "lib-2", 1))
    )
    connection = repository._connection
    connection.execute(
        "UPDATE review_preparation_work SET state='failed',failure_code='transient',"
        "updated_at=30 WHERE library_name='fiction'"
    )
    connection.execute(
        "UPDATE review_preparation_work SET state='running',updated_at=30 "
        "WHERE library_name='history'"
    )
    refresh_preparation_presentation(connection, 30)
    connection.commit()
    assert repository.claim_review_pipeline_action(31) is None
    assert connection.execute(
        "SELECT library_name,state FROM review_preparation_scans ORDER BY library_name"
    ).fetchall() == [("fiction", "completed"), ("history", "processing")]
    assert connection.execute(
        "SELECT state FROM review_preparation_presentation WHERE row_id='run'"
    ).fetchone() == ("running",)
    rows = connection.execute(
        "SELECT work_id,scan_id FROM review_preparation_work "
        "WHERE library_name='fiction'"
    ).fetchall()
    if scan == "reopened":
        connection.execute("BEGIN IMMEDIATE")
        review_preparation.requeue_projection_work(connection, rows, 32, None)
        connection.execute("COMMIT")
    else:
        # The press's requeue of a failed cover answer, which queues the
        # work's projection again with no trigger in the request's
        # transaction (`_requeue_cover_comparisons`).
        def requeue(
            connection: sqlite3.Connection, _name: str, _library: str, at: int
        ) -> None:
            review_preparation.requeue_projection_work(connection, rows, at, None)

        monkeypatch.setattr(review_scans, "make_failed_cover_answers_due", requeue)
    repository.request_review_scan(
        "primary",
        "fiction",
        "lib-1",
        PRODUCER,
        33,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )
    assert connection.execute(
        "SELECT state FROM review_preparation_scans WHERE library_name='fiction'"
    ).fetchone() == ("queued" if scan == "closed" else "processing",)
    repository.close()
    repository = open_repository(path, create=False)
    # The work keeps its finished outcome, and shows it queued again.
    assert repository._connection.execute(
        "SELECT current_work_state,work_outcome FROM review_preparation_presentation "
        "WHERE row_kind='work' AND scan_id=?",
        (rows[0][1],),
    ).fetchall() == [("queued", "failed")]
    repository.close()
