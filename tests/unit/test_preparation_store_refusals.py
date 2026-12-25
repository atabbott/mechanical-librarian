"""The store opens after ordinary clock and timing events (#2479-#2482).

Each case was a sequence of ordinary steps that left a store the next start
refused with "database is unavailable or incompatible": the host clock set
back a second, a Scan now cleared by a book that went stale, a rediscovery in
the second a book failed, and Book matching saved twice around a failed book.
Every test reopens the store with ``open_repository(..., create=False)``,
which runs the start-up check of the Preparation presentation.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from tests.support.preparation_pipeline import PRODUCER
from tests.unit.test_preparation_scan_takeover import (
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


@pytest.mark.parametrize("step_back", (0, 1, 30), ids=("steady", "one_second", "half_minute"))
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
    library.repository.fail_review_pipeline_action(action, "failed", False, 35 - step_back)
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


# --- #2481: a stale rediscovery in the second a book failed -------------------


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
