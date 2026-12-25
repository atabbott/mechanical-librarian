"""The store opens after ordinary clock and timing events (#2479-#2482).

Each case was a sequence of ordinary steps that left a store the next start
refused with "database is unavailable or incompatible": the host clock set
back a second, a Scan now cleared by a book that went stale, a rediscovery in
the second a book failed, and Book matching saved twice around a failed book.
Every test reopens the store with ``open_repository(..., create=False)``,
which runs the start-up check of the Preparation presentation.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import review_preparation, review_scans
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.preparation_presentation import (
    refresh_preparation_presentation,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    requeue_case_projection,
)
from mechanical_librarian.adapters.persistence.review_scans import (
    SQLiteReviewScanRepository,
)
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.preparation_pipeline import PRODUCER, entry
from tests.unit.test_preparation_presentation import _discovered_run
from tests.unit.test_preparation_scan_takeover import (
    PRODUCERS,
    _change_matching,
    _claim,
    _closed_first_boot_library,
    _entries,
    _Library,
)


def _scan_now(library: _Library, at: int) -> None:
    library.repository.request_review_scan(
        "primary",
        "ebooks",
        "lib-1",
        PRODUCER,
        at,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )


def _scan_row(library: _Library) -> tuple[str, int, int, int]:
    return library.repository._connection.execute(
        "SELECT state,rescan_requested,refresh_count,updated_at "
        "FROM review_preparation_scans"
    ).fetchone()


def _run_times(library: _Library) -> tuple[int, int]:
    """The run's own time and the newest time any of its rows records."""
    return library.repository._connection.execute(
        "SELECT (SELECT updated_at FROM review_preparation_presentation "
        "WHERE row_id='run'),MAX(updated_at) FROM review_preparation_presentation"
    ).fetchone()


# --- #2479: the host clock set back during a run ------------------------------


@pytest.mark.parametrize(
    "step_back", (0, 1, 30), ids=("steady", "one_second", "half_minute")
)
def test_a_claim_after_the_clock_steps_back_leaves_a_store_that_opens(
    tmp_path: Path, step_back: int
) -> None:
    library = _closed_first_boot_library(tmp_path / "state.sqlite3", "stale")
    _scan_now(library, 33)
    discovery = _claim(library, 35)
    assert discovery.stage == "discovery"
    library.repository.complete_review_discovery(
        discovery, 2, "b" * 64, _entries(library.report), 35
    )
    action = _claim(library, 35 - step_back)
    assert (action.item_id, action.stage) == ("item-2", "extraction")
    run_at, newest_at = _run_times(library)
    assert run_at == newest_at == 35
    library.reopen()
    library.repository.fail_review_pipeline_action(
        action, "failed", False, 35 - step_back
    )
    assert library.repository.claim_review_pipeline_action(35 - step_back) is None
    run_at, newest_at = _run_times(library)
    assert run_at == newest_at == 35
    library.reopen()
    library.repository.close()


def test_a_run_after_the_clock_steps_back_past_its_start_leaves_a_store_that_opens(
    tmp_path: Path,
) -> None:
    """A step back to before the run started: every row keeps the run's time."""
    library = _closed_first_boot_library(tmp_path / "state.sqlite3", "stale")
    _scan_now(library, 33)
    discovery = _claim(library, 30)
    library.repository.complete_review_discovery(
        discovery, 2, "b" * 64, _entries(library.report), 30
    )
    library.reopen()
    action = _claim(library, 30)
    library.repository.fail_review_pipeline_action(action, "failed", False, 30)
    assert library.repository.claim_review_pipeline_action(31) is None
    library.reopen()
    library.repository.close()


@pytest.mark.parametrize("step_back", (0, 15), ids=("steady", "behind"))
def test_scan_now_twice_while_the_clock_is_behind_counts_both_presses(
    tmp_path: Path, step_back: int
) -> None:
    """Two Scan nows in different seconds are two requests, also while the
    clock is behind the run and both record the run's own second."""
    path = tmp_path / "application.sqlite3"
    repository = _discovered_run(
        path, (("fiction", "lib-1", 1), ("history", "lib-2", 1))
    )
    at = 30
    while (action := repository.claim_review_pipeline_action(at)) is not None:
        if action.library != "fiction":
            break
        repository.fail_review_pipeline_action(action, "failed", False, at)
        at += 1
    assert repository.claim_review_pipeline_action(at) is None
    pressed_at = at - step_back
    accepted = []
    for press in range(2):
        repository.request_review_scan(
            "primary",
            "fiction",
            "lib-1",
            PRODUCER,
            pressed_at + press,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
        repository.close()
        repository = open_repository(path, create=False)
        accepted.append(
            repository._connection.execute(
                "SELECT SUM(accepted_count) FROM review_preparation_presentation "
                "WHERE row_kind='trigger'"
            ).fetchone()[0]
        )
        discovery = repository.claim_review_pipeline_action(pressed_at + press)
        assert discovery is not None
        assert discovery.stage == "discovery"
        repository.complete_review_discovery(
            discovery,
            2 + press,
            f"{9 + press:064x}",
            (
                replace(
                    entry("fiction-00000", f"{0:032x}{0:032x}"),
                    library="fiction",
                    library_id="lib-1",
                ),
            ),
            pressed_at + press,
        )
        work = repository.claim_review_pipeline_action(pressed_at + press)
        assert work is not None
        repository.fail_review_pipeline_action(
            work, "failed", False, pressed_at + press
        )
        assert repository.claim_review_pipeline_action(pressed_at + press) is None
        repository.close()
        repository = open_repository(path, create=False)
    assert accepted[1] == accepted[0] + 1
    repository.close()


@pytest.mark.parametrize("later", (0, 6), ids=("same_second", "later_second"))
def test_scan_now_again_after_the_clock_steps_back_counts_the_press(
    tmp_path: Path, later: int
) -> None:
    """A Scan now that finished, then the clock steps back and the owner
    presses Scan now again, maybe in the second the first press was asked
    for: the second press is a new request."""
    path = tmp_path / "application.sqlite3"
    repository = _discovered_run(
        path, (("fiction", "lib-1", 1), ("history", "lib-2", 1))
    )
    at = 30
    while (action := repository.claim_review_pipeline_action(at)) is not None:
        if action.library != "fiction":
            break
        repository.fail_review_pipeline_action(action, "failed", False, at)
        at += 1
    assert repository.claim_review_pipeline_action(at) is None
    accepted = []
    for press_at, finish_at in ((at, at + 5), (at + later, at + 6 + later)):
        repository.request_review_scan(
            "primary",
            "fiction",
            "lib-1",
            PRODUCER,
            press_at,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
        repository.close()
        repository = open_repository(path, create=False)
        accepted.append(
            repository._connection.execute(
                "SELECT SUM(accepted_count) FROM review_preparation_presentation "
                "WHERE row_kind='trigger'"
            ).fetchone()[0]
        )
        claim_at = press_at
        while (
            discovery := repository.claim_review_pipeline_action(claim_at)
        ) is None and claim_at < press_at + 20:
            claim_at += 1
        assert discovery is not None
        assert discovery.stage == "discovery"
        repository.complete_review_discovery(
            discovery,
            2,
            f"{press_at:064x}",
            (
                replace(
                    entry("fiction-00000", f"{0:032x}{0:032x}"),
                    library="fiction",
                    library_id="lib-1",
                ),
            ),
            press_at,
        )
        repository.close()
        repository = open_repository(path, create=False)
        while (
            work := repository.claim_review_pipeline_action(finish_at)
        ) is not None and work.library == "fiction":
            repository.fail_review_pipeline_action(work, "failed", False, finish_at)
        repository.close()
        repository = open_repository(path, create=False)
    assert accepted[1] == accepted[0] + 1
    repository.close()


# --- #2480: a stale book past the run's three rediscoveries -------------------


def test_a_stale_book_past_three_rediscoveries_keeps_a_pending_scan_now(
    tmp_path: Path,
) -> None:
    library = _closed_first_boot_library(tmp_path / "state.sqlite3", "stale")
    _scan_now(library, 40)
    at = 40
    while True:
        at += 1
        action = _claim(library, at)
        if action.stage == "discovery":
            library.repository.complete_review_discovery(
                action, at, f"{at:064x}", _entries(library.report), at
            )
            continue
        assert (action.item_id, action.stage) == ("item-2", "extraction")
        if _scan_row(library)[2] == 3:
            break
        library.repository.fail_review_pipeline_action(action, "stale", False, at)
        assert library.repository.claim_review_pipeline_action(at) is None
    # The run has rediscovered its library three times (#2062). Scan now
    # while item-2 runs, and item-2 goes stale again.
    _scan_now(library, at)
    library.reopen()
    library.repository.fail_review_pipeline_action(action, "stale", False, at)
    assert _scan_row(library)[:3] == ("processing", 1, 3)
    library.reopen()
    # Past the three rediscoveries the request ends the run with failures.
    assert library.repository.claim_review_pipeline_action(at + 1) is None
    assert _scan_row(library)[0] == "completed_with_failures"
    library.reopen()
    library.repository.close()


# --- #2481 and #2434: a move in the second a book's outcome was recorded ------


@pytest.mark.parametrize("gap", (0, 1), ids=("same_second", "next_second"))
def test_a_rediscovery_in_the_second_a_book_went_stale_leaves_a_store_that_opens(
    tmp_path: Path, gap: int
) -> None:
    library = _closed_first_boot_library(tmp_path / "state.sqlite3")
    _scan_now(library, 33)
    discovery = _claim(library, 33)
    assert discovery.stage == "discovery"
    library.repository.complete_review_discovery(
        discovery, 2, "b" * 64, _entries(library.report), 33
    )
    action = _claim(library, 34)
    assert (action.item_id, action.stage) == ("item-2", "extraction")
    library.repository.fail_review_pipeline_action(action, "stale", False, 34)
    assert library.repository.claim_review_pipeline_action(34) is None
    rediscovery = _claim(library, 34 + gap)
    assert rediscovery.stage == "discovery"
    library.repository.complete_review_discovery(
        rediscovery, 3, "c" * 64, _entries(library.report), 34 + gap
    )
    library.reopen()
    # The requeued book carries on and the store keeps opening.
    action = _claim(library, 35 + gap)
    assert (action.item_id, action.stage) == ("item-2", "extraction")
    library.reopen()
    library.repository.fail_review_pipeline_action(action, "failed", False, 35 + gap)
    assert library.repository.claim_review_pipeline_action(35 + gap) is None
    library.reopen()
    library.repository.close()


@pytest.mark.parametrize("scan", ("closed", "reopened"))
@pytest.mark.parametrize("press", (33, 30), ids=("later_second", "same_second"))
def test_scan_now_in_the_second_a_failed_book_was_recorded_leaves_a_store_that_opens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scan: str, press: int
) -> None:
    """#2434: while another library keeps the run open, Scan now on a finished
    library in the second its failed book was recorded. The book keeps its
    failed outcome under the new cycle, and the rule that lets it was strict
    about the second."""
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
    settle_at = 30 if press == 30 else 31
    assert repository.claim_review_pipeline_action(settle_at) is None
    rows = connection.execute(
        "SELECT work_id,scan_id FROM review_preparation_work "
        "WHERE library_name='fiction'"
    ).fetchall()
    if scan == "reopened":
        connection.execute("BEGIN IMMEDIATE")
        review_preparation.requeue_projection_work(connection, rows, press, None)
        connection.execute("COMMIT")
    else:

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
        press,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )
    repository.close()
    repository = open_repository(path, create=False)
    assert repository._connection.execute(
        "SELECT current_work_state,work_outcome FROM review_preparation_presentation "
        "WHERE row_kind='work' AND scan_id=?",
        (rows[0][1],),
    ).fetchall() == [("queued", "failed")]
    repository.close()


# --- #2482: Book matching saved twice around a failed book --------------------


def test_book_matching_saved_twice_around_a_failed_book_counts_it_ready_once(
    tmp_path: Path,
) -> None:
    library = _closed_first_boot_library(tmp_path / "state.sqlite3")
    _change_matching(library, 43)
    action = _claim(library, 43)
    assert (action.item_id, action.stage) == ("item-1", "projection")
    library.repository.fail_review_pipeline_action(action, "failed", False, 43)
    assert library.repository.claim_review_pipeline_action(45) is None
    library.reopen()
    _change_matching(library, 48)
    action = _claim(library, 53)
    assert (action.item_id, action.stage) == ("item-1", "projection")
    library.repository.advance_review_pipeline_action(action, None, 53)
    assert library.repository.claim_review_pipeline_action(53) is None
    checked, ready = library.repository._connection.execute(
        "SELECT checked,ready FROM review_preparation_presentation WHERE row_kind='run'"
    ).fetchone()
    assert (checked, ready) == (1, 1)
    library.reopen()
    library.repository.close()


# --- Found by a random-sequence model of the same steps -----------------------
#
# Each sequence is a plan the model shrank to the steps that matter. Every
# step is followed by a reopen; on the base each plan's last reopen refused.


def _run_plan(library: _Library, plan: tuple[tuple[int, str], ...]) -> None:
    proposal = evaluate_report(library.report)
    outputs = {
        "extraction": library.report.report_id,
        "provider": None,
        "proposal": proposal.proposal_set_id,
        "admission": library.case_id,
        "projection": None,
    }
    for at, step in plan:
        repository = library.repository
        connection = repository._connection
        if step == "poll":
            repository.request_review_scan("primary", "ebooks", "lib-1", PRODUCER, at)
        elif step == "scan_now":
            _scan_now(library, at)
        elif step == "covers":
            connection.execute("BEGIN IMMEDIATE")
            SQLiteReviewScanRepository(connection).request_review_scan(
                "primary", "ebooks", "lib-1", PRODUCER, at, waiting_work=True
            )
            connection.execute("COMMIT")
        elif step == "resume":
            connection.execute("BEGIN IMMEDIATE")
            requeue_case_projection(connection, library.case_id, at)
            connection.execute("COMMIT")
        elif step == "matching":
            _change_matching(library, at)
        elif step == "nothing":
            assert repository.claim_review_pipeline_action(at) is None
        elif step == "restart":
            assert repository.claim_review_pipeline_action(at) is None
            library.reopen()
            library.repository.recover_review_pipeline(PRODUCERS)
        else:
            kind, _, outcome = step.partition(":")
            action = _claim(library, at)
            if kind in {"discovery", "discovery_drops_item_2"}:
                assert action.stage == "discovery"
                if outcome == "fails":
                    repository.fail_review_pipeline_action(
                        action, "library_unavailable", False, at
                    )
                else:
                    entries = _entries(library.report)
                    repository.complete_review_discovery(
                        action,
                        at,
                        f"{at:064x}",
                        entries[:1] if kind == "discovery_drops_item_2" else entries,
                        at,
                    )
            else:
                assert f"{action.item_id}/{action.stage}" == kind
                if outcome == "advances":
                    repository.advance_review_pipeline_action(
                        action, outputs[action.stage], at
                    )
                else:
                    repository.fail_review_pipeline_action(action, outcome, False, at)
        library.reopen()


# The clock steps back while a read book's row is removed and the book is
# read again under a newer scan.
_READ_AGAIN = (
    (23, "scan_now"),
    (23, "discovery:fails"),
    (22, "poll"),
    (20, "discovery"),
    (19, "item-2/extraction:stale"),
    (19, "nothing"),
    (19, "matching"),
    (20, "discovery_drops_item_2"),
    (19, "discovery_drops_item_2"),
    (19, "scan_now"),
    (19, "item-1/projection:stale"),
    (14, "nothing"),
    (15, "discovery_drops_item_2"),
    (16, "item-1/extraction:advances"),
)


@pytest.mark.parametrize(
    ("item_2_code", "plan"),
    (
        pytest.param(
            "failed",
            (
                (31, "matching"),
                (33, "item-1/projection:failed"),
                (35, "nothing"),
                (35, "poll"),
                (36, "discovery_drops_item_2"),
                (38, "matching"),
                (39, "item-1/projection:advances"),
            ),
            id="ready_again_under_a_newer_scan",
        ),
        pytest.param(
            "failed",
            (
                (25, "matching"),
                (27, "item-1/projection:failed"),
                (40, "nothing"),
                (43, "poll"),
                (43, "discovery"),
                (46, "matching"),
                (47, "item-1/projection:failed"),
            ),
            id="failed_again_under_a_newer_scan",
        ),
        pytest.param(
            "failed",
            (
                (24, "covers"),
                (24, "resume"),
                (24, "discovery"),
                (24, "scan_now"),
                (24, "item-1/projection:stale"),
                (24, "nothing"),
                (24, "discovery_drops_item_2"),
                (30, "item-1/extraction:advances"),
                (32, "item-1/provider:failed"),
                (32, "matching"),
            ),
            id="matching_retries_a_failed_search",
        ),
        pytest.param(
            "failed",
            (
                (24, "poll"),
                (28, "matching"),
                (31, "discovery:fails"),
                (36, "poll"),
                (40, "discovery"),
                (40, "item-1/projection:stale"),
            ),
            id="unfinished_book_of_an_ended_run_finishes_later",
        ),
        pytest.param(
            "stale",
            (
                (34, "matching"),
                (36, "item-1/projection:advances"),
                (32, "restart"),
                (32, "resume"),
            ),
            id="clock_back_then_resume_reopens_a_closed_scan",
        ),
        pytest.param(
            "failed",
            (
                (23, "covers"),
                (19, "scan_now"),
                (18, "discovery:fails"),
                (17, "poll"),
            ),
            id="clock_back_then_poll_queues_a_closed_scan",
        ),
        pytest.param(
            "failed",
            _READ_AGAIN,
            id="clock_back_then_a_read_book_is_read_again",
        ),
        pytest.param(
            "failed",
            (
                (26, "scan_now"),
                (26, "resume"),
                (26, "discovery"),
                (23, "item-1/projection:stale"),
                (23, "item-2/extraction:failed"),
                (24, "nothing"),
                (20, "discovery"),
            ),
            id="clock_back_then_a_rediscovery_requeues_an_unfinished_book",
        ),
        pytest.param(
            "stale",
            (
                (30, "scan_now"),
                (31, "discovery"),
                (30, "item-2/extraction:stale"),
                (30, "resume"),
                (29, "item-1/projection:advances"),
                (26, "nothing"),
                (29, "discovery"),
                (26, "item-2/extraction:stale"),
                (28, "resume"),
                (29, "item-1/projection:stale"),
                (29, "scan_now"),
                (29, "nothing"),
                (31, "discovery_drops_item_2"),
            ),
            id="clock_back_then_a_rediscovery_requeues_a_ready_book",
        ),
    ),
)
def test_a_found_sequence_leaves_a_store_that_opens_after_every_step(
    tmp_path: Path, item_2_code: str, plan: tuple[tuple[int, str], ...]
) -> None:
    library = _closed_first_boot_library(tmp_path / "state.sqlite3", item_2_code)
    _run_plan(library, plan)
    read, searches, compared, checked, ready, failed, total = (
        library.repository._connection.execute(
            "SELECT read,searches_finished,compared,checked,ready,failed,total "
            "FROM review_preparation_presentation WHERE row_kind='run'"
        ).fetchone()
    )
    assert total >= read >= searches >= compared >= checked >= ready
    assert failed <= total
    library.repository.close()


def test_a_library_joining_after_a_capped_count_keeps_the_counts_in_order(
    tmp_path: Path,
) -> None:
    """After the clock steps back and a read book is read again, the run's
    counts stop at its one book; then a Scan now of a second library joins
    the run and raises its total, and the first book moves on."""
    library = _closed_first_boot_library(tmp_path / "state.sqlite3", "failed")
    _run_plan(library, _READ_AGAIN)
    library.repository.request_review_scan(
        "primary",
        "other",
        "lib-9",
        PRODUCER,
        17,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )
    library.reopen()
    proposal = evaluate_report(library.report)
    outputs = {
        "extraction": library.report.report_id,
        "provider": None,
        "proposal": proposal.proposal_set_id,
        "admission": library.case_id,
        "projection": None,
    }
    for at in range(18, 26):
        repository = library.repository
        action = repository.claim_review_pipeline_action(at)
        if action is None:
            break
        if action.stage == "discovery":
            repository.complete_review_discovery(
                action,
                1,
                "e" * 64,
                (
                    replace(
                        entry("other-1", "e" * 64),
                        library=action.library,
                        library_id="lib-9",
                    ),
                ),
                at,
            )
        elif action.library == "other":
            repository.fail_review_pipeline_action(action, "failed", False, at)
        else:
            repository.advance_review_pipeline_action(action, outputs[action.stage], at)
        library.reopen()
        read, searches, compared, checked, ready, failed, total = (
            library.repository._connection.execute(
                "SELECT read,searches_finished,compared,checked,ready,failed,total "
                "FROM review_preparation_presentation WHERE row_kind='run'"
            ).fetchone()
        )
        assert total >= read >= searches >= compared >= checked >= ready
        assert failed <= total
    library.repository.close()


# --- #2505: Book matching saved after a removed book's work failed ---------


@pytest.mark.parametrize("item_2_code", ("failed", "stale"))
def test_book_matching_saved_after_a_removed_book_failed_is_kept(
    tmp_path: Path, item_2_code: str
) -> None:
    """Scan now twice; a book's work fails, the second scan no longer finds
    that book, and the owner saves Book matching: the run keeps the removed
    book's row, which has no work to bind, and the save is kept."""
    library = _closed_first_boot_library(tmp_path / "state.sqlite3", item_2_code)
    _run_plan(
        library,
        (
            (24, "scan_now"),
            (25, "discovery"),
            (25, "scan_now"),
            (26, "item-2/extraction:failed"),
            (26, "nothing"),
            (26, "discovery_drops_item_2"),
            (26, "matching"),
        ),
    )
    assert library.repository._connection.execute(
        "SELECT COUNT(*) FROM review_preparation_presentation "
        "WHERE row_kind='work' AND recovery_high_water_stage IS NOT NULL "
        "AND work_id NOT IN (SELECT work_id FROM review_preparation_work)"
    ).fetchone() == (0,)
    library.repository.close()
