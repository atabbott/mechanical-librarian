"""Mid-run events that once left a store the next start refused, or a write
the store refused: Audiobookshelf unreachable (#2568), a library removed and
added back while paused (#2569), a change of sources (#2508, #2570) and work
waiting for a scan (#2509). Each test reopens the store as a start does."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.owner_settings import OwnerSettingsStore
from mechanical_librarian.adapters.persistence.review_scans import (
    SQLiteReviewScanRepository,
)
from mechanical_librarian.application.review_pipeline import pipeline_scan_id
from mechanical_librarian.domain.owner_settings import OwnerSettingsDocument
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.owner_settings_stores import seed_full_store as _seed_full_store
from tests.support.owner_settings_stores import (
    settings_with_libraries as _settings_with_libraries,
)
from tests.support.preparation_pipeline import PRODUCER, entry
from tests.support.review_cases import _report
from tests.unit.test_preparation_presentation import _discovered_run
from tests.unit.test_preparation_scan_takeover import (
    _change_matching,
    _closed_first_boot_library,
    _entries,
)


def _scan_now(repository, library: str, library_id: str, at: int) -> None:
    repository.request_review_scan(
        "primary",
        library,
        library_id,
        PRODUCER,
        at,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )


def test_listing_deferred_for_the_connection(tmp_path: Path) -> None:
    path = tmp_path / "application.sqlite3"
    repository = open_repository(path)
    _scan_now(repository, "fiction", "lib-1", 10)
    discovery = repository.claim_review_pipeline_action(11)
    assert discovery is not None and discovery.stage == "discovery"
    repository.defer_for_target_connection(discovery, "unavailable", 12)
    repository.close()
    open_repository(path, create=False).close()


@pytest.mark.parametrize("route", ("guard", "qualify"))
def test_second_listing_returned_while_the_connection_is_held(
    tmp_path: Path, route: str
) -> None:
    path = tmp_path / "application.sqlite3"
    repository = open_repository(path)
    _scan_now(repository, "fiction", "lib-1", 10)
    _scan_now(repository, "history", "lib-2", 10)
    first = repository.claim_review_pipeline_action(11)
    second = repository.claim_review_pipeline_action(11)
    assert first is not None and second is not None
    assert {first.stage, second.stage} == {"discovery"}
    repository.defer_for_target_connection(first, "unavailable", 12)
    if route == "guard":
        assert repository.guard_target_connection(second, 13) is False
    else:
        assert repository.qualify_review_discovery(second, 13) is False
    repository.close()
    open_repository(path, create=False).close()


def test_connection_check_recovers_a_blocked_run(tmp_path: Path) -> None:
    path = tmp_path / "application.sqlite3"
    repository = _discovered_run(path, (("fiction", "lib-1", 2),))
    work = repository.claim_review_pipeline_action(30)
    assert work is not None and work.stage != "discovery"
    repository.defer_for_target_connection(work, "unavailable", 31)
    condition = repository.begin_target_connection_check("primary", 32)
    assert condition is not None
    assert repository.finish_target_connection_check(
        "primary", condition.epoch, None, 33
    )
    repository.close()
    open_repository(path, create=False).close()


def _scan_library_with_nothing(repository, library: str, at: int) -> None:
    discovery = repository.claim_review_pipeline_action(at)
    assert discovery is not None and discovery.stage == "discovery"
    assert discovery.library == library
    repository.complete_review_discovery(discovery, 1, "1" * 64, (), at)
    # A scan with nothing listed closes at the next claim.
    assert repository.claim_review_pipeline_action(at) is None


def test_waiting_work_asks_again_in_the_second_of_its_last_scan(
    tmp_path: Path,
) -> None:
    """Work waiting for a scan asks for one in the second its library's last
    scan, and the first-preparation scan before it, were asked for: the store
    once tried to make the library's ordinary scan a second time (#2509)."""

    library = "ebooks"
    # The first-preparation scan sorts above the ordinary one in a tie.
    assert pipeline_scan_id("primary", library, first_boot=True) > pipeline_scan_id(
        "primary", library
    )
    path = tmp_path / "application.sqlite3"
    repository = open_repository(path)
    repository.request_review_scan(
        "primary", library, "lib-1", PRODUCER, 10, first_boot=True
    )
    _scan_library_with_nothing(repository, library, 10)
    scans = SQLiteReviewScanRepository(repository._connection)
    scans.request_review_scan(
        "primary", library, "lib-1", PRODUCER, 10, waiting_work=True
    )
    _scan_library_with_nothing(repository, library, 10)
    scans.request_review_scan(
        "primary", library, "lib-1", PRODUCER, 10, waiting_work=True
    )
    assert dict(
        repository._connection.execute(
            "SELECT scan_id,state FROM review_preparation_scans"
        ).fetchall()
    ) == {
        pipeline_scan_id("primary", library, first_boot=True): "completed",
        pipeline_scan_id("primary", library): "queued",
    }
    repository.close()
    open_repository(path, create=False).close()


def test_listing_fails_after_a_source_change_requeued_a_failed_book(
    tmp_path: Path,
) -> None:
    """A change of sources sends a run's books back to be read; when the
    library's next listing then fails, the scan ends with them unread. The
    failure was once refused, which stopped preparation (#2508)."""

    path = tmp_path / "application.sqlite3"
    repository = _discovered_run(path, (("fiction", "lib-1", 2),))
    work = repository.claim_review_pipeline_action(30)
    assert work is not None and work.stage == "extraction"
    repository.fail_review_pipeline_action(work, "failed", False, 31)
    repository.recover_review_pipeline((("primary", "fiction", "lib-1", "e" * 64),))
    discovery = repository.claim_review_pipeline_action(40)
    assert discovery is not None and discovery.stage == "discovery"
    repository.fail_review_pipeline_action(discovery, "library_unavailable", True, 41)
    shown = repository.preparation_presentation(42)
    # The book that failed stays counted as failed.
    assert shown is not None and shown.passage.failed == 1
    repository.close()
    open_repository(path, create=False).close()


def _read_one_book(tmp_path: Path, *, scan_now_first: bool):
    """A Scan now run that has read item-1, all in one second."""

    path = tmp_path / "application.sqlite3"
    repository = open_repository(path)
    report = _report()
    repository.publish(report, lambda: True)
    _scan_now(repository, "ebooks", "lib-1", 10)
    discovery = repository.claim_review_pipeline_action(10)
    assert discovery is not None and discovery.stage == "discovery"
    repository.complete_review_discovery(discovery, 1, "a" * 64, _entries(report), 10)
    if scan_now_first:
        _scan_now(repository, "ebooks", "lib-1", 10)
    extraction = repository.claim_review_pipeline_action(10)
    assert extraction is not None
    assert (extraction.item_id, extraction.stage) == ("item-1", "extraction")
    repository.advance_review_pipeline_action(extraction, report.report_id, 10)
    return path, repository


def test_source_change_in_the_second_of_a_scan_now(tmp_path: Path) -> None:
    """A change of sources in the second a Scan now's next cycle starts sends
    a book the run read back to be read; the store that left was once refused
    at the next start (#2570)."""

    path, repository = _read_one_book(tmp_path, scan_now_first=True)
    repository.recover_review_pipeline((("primary", "ebooks", "lib-1", "e" * 64),))
    repository.close()
    open_repository(path, create=False).close()


def test_listing_fails_after_a_source_change_requeued_a_read_book(
    tmp_path: Path,
) -> None:
    """As the failed book's case, for a book that was read: the run's row
    stays above its book, which the store once refused (#2508)."""

    path, repository = _read_one_book(tmp_path, scan_now_first=False)
    repository.recover_review_pipeline((("primary", "ebooks", "lib-1", "e" * 64),))
    discovery = repository.claim_review_pipeline_action(10)
    assert discovery is not None and discovery.stage == "discovery"
    repository.fail_review_pipeline_action(discovery, "library_unavailable", True, 10)
    shown = repository.preparation_presentation(10)
    assert shown is not None and shown.passage.read == 1
    repository.close()
    open_repository(path, create=False).close()


@pytest.mark.parametrize("then", ("nothing", "another_library_and_resume"))
def test_library_removed_and_added_back_while_paused(tmp_path: Path, then: str) -> None:
    """A library removed in Settings mid-run and added back while preparation
    is paused keeps its run's rows beside the addition waiting for Resume;
    those rows once lost their books' state, which the next start refused.
    At Resume the addition joins the library's earlier enrollment, which
    once left a gap in the order of a library added after it (#2569)."""

    path = tmp_path / "application.sqlite3"
    repository, store = _seed_full_store(path, ("ebooks", "history"))
    for library, library_id in (("ebooks", "library-1"), ("history", "library-2")):
        # The history scan keeps the run open past the removal.
        repository.request_review_scan(
            "primary",
            library,
            library_id,
            "f" * 64,
            80,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
    discovery = repository.claim_review_pipeline_action(81)
    assert discovery is not None and discovery.library == "ebooks"
    repository.complete_review_discovery(
        discovery,
        1,
        "1" * 64,
        (replace(entry("item-1", "1" * 64), library="ebooks", library_id="library-1"),),
        81,
    )
    store.write(_settings_with_libraries(2, ("history",)), 1, (), accepted_at=90)
    # The start after the save closes the removed library's scan.
    repository.recover_review_pipeline((("primary", "history", "library-2", "f" * 64),))
    # The run then counts the removed library's book as failed.
    history = repository.claim_review_pipeline_action(91)
    assert history is not None and history.library == "history"
    shown = repository.preparation_presentation(91)
    assert shown is not None and shown.passage.failed == 1
    repository.set_review_pipeline_paused(True, 95)
    store.write(
        _settings_with_libraries(3, ("ebooks", "history")), 2, (), accepted_at=100
    )
    if then == "another_library_and_resume":
        names = ("ebooks", "history", "poetry")
        store.write(_settings_with_libraries(4, names), 3, (), accepted_at=101)
        repository.resume_review_pipeline(
            tuple(
                ("primary", name, f"library-{index}", "f" * 64)
                for index, name in enumerate(names, 1)
            ),
            102,
        )
    repository.close()
    open_repository(path, create=False).close()


@pytest.mark.parametrize("read_at", (50, 3700))
def test_rediscovery_sends_a_requeued_projection_back_to_be_read(
    tmp_path: Path, read_at: int
) -> None:
    """A Book matching change requeues a prepared book's projection, and the
    rediscovery after a change of producer sends that book back to be read.
    The run's row stays above its book, which the store once refused in the
    second of the rediscovery and, an hour later, once the book was read
    again (#2599)."""

    path = tmp_path / "state.sqlite3"
    library = _closed_first_boot_library(path)
    repository = library.repository
    repository.request_review_scan(
        "primary",
        "ebooks",
        "lib-1",
        "e" * 64,
        50,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )
    _change_matching(library, 50)
    discovery = repository.claim_review_pipeline_action(50)
    assert discovery is not None and discovery.stage == "discovery"
    repository.complete_review_discovery(
        discovery, 1, "b" * 64, _entries(library.report), 50
    )
    _reopened(path)
    extraction = repository.claim_review_pipeline_action(read_at)
    assert extraction is not None
    assert (extraction.item_id, extraction.stage) == ("item-1", "extraction")
    repository.advance_review_pipeline_action(
        extraction, library.report.report_id, read_at + 1
    )
    repository.close()
    open_repository(path, create=False).close()


def _reopened(path: Path) -> None:
    """Open a copy of the store as the next start would."""
    # A folder of its own: an open store holds the folder it is in.
    folder = path.parent / "next-start"
    folder.mkdir(mode=0o700, exist_ok=True)
    copy = folder / path.name
    source = sqlite3.connect(path)
    target = sqlite3.connect(copy)
    source.backup(target)
    source.close()
    target.close()
    open_repository(copy, create=False).close()


@pytest.mark.parametrize("gap", (0, 5))
def test_a_book_sent_back_by_a_retry_keeps_the_store(tmp_path: Path, gap: int) -> None:
    """A retryable failure past reading sends the book back below its row;
    the store that left was once refused at the next start (#2599)."""

    path = tmp_path / "application.sqlite3"
    repository = open_repository(path)
    report = _report()
    repository.publish(report, lambda: True)
    _scan_now(repository, "ebooks", "lib-1", 10)
    discovery = repository.claim_review_pipeline_action(10)
    assert discovery is not None and discovery.stage == "discovery"
    repository.complete_review_discovery(discovery, 1, "a" * 64, _entries(report), 10)
    extraction = repository.claim_review_pipeline_action(11)
    assert extraction is not None
    assert (extraction.item_id, extraction.stage) == ("item-1", "extraction")
    repository.advance_review_pipeline_action(extraction, report.report_id, 11)
    at = 12 + gap
    while True:
        action = repository.claim_review_pipeline_action(at)
        assert action is not None
        if action.item_id == "item-1":
            assert action.stage == "provider"
            repository.fail_review_pipeline_action(action, "transient", True, at)
            break
        repository.fail_review_pipeline_action(action, "failed", False, at)
        at += 1
    repository.close()
    open_repository(path, create=False).close()


def test_a_held_connection_for_a_book_the_run_does_not_show(tmp_path: Path) -> None:
    """Audiobookshelf unreachable while a book of a library outside the
    visible run is read holds the run all the same; the run once stayed
    running, which the next start refused (#2568)."""

    path = tmp_path / "application.sqlite3"
    repository = _discovered_run(path, (("fiction", "lib-1", 2),))
    # A scan no trigger asked for, so the run does not show it.
    repository.request_review_scan("primary", "history", "lib-2", PRODUCER, 25)
    at = 30
    while True:
        action = repository.claim_review_pipeline_action(at)
        assert action is not None
        if action.stage == "discovery":
            assert action.library == "history"
            repository.complete_review_discovery(
                action,
                1,
                "9" * 64,
                (
                    replace(
                        entry("h-1", "8" * 64), library="history", library_id="lib-2"
                    ),
                ),
                at,
            )
        elif action.library == "history":
            repository.defer_for_target_connection(action, "unavailable", at)
            break
        else:
            repository.fail_review_pipeline_action(action, "transient", True, at)
        at += 1
    shown = repository.preparation_presentation(at)
    assert shown is not None and shown.state.value == "blocked"
    repository.close()
    open_repository(path, create=False).close()


def _settings(
    revision: int, names: tuple[str, ...], level: str
) -> OwnerSettingsDocument:
    document = _settings_with_libraries(revision, ("ebooks",)).model_dump()
    template = document["libraries"][0]
    ids = {"ebooks": "library-1", "history": "library-2"}
    document["libraries"] = [
        {**template, "name": name, "library_id": ids[name]} for name in sorted(names)
    ]
    document["matching"]["work_identity"] = level
    return OwnerSettingsDocument.model_validate(document)


def _prepared_case(path: Path) -> tuple[Any, OwnerSettingsStore]:
    """A store whose one book of "ebooks" is prepared to a review case."""

    repository, store = _seed_full_store(path, ("ebooks",))
    report = _report()
    repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
    repository.request_review_scan(
        "primary",
        "ebooks",
        "library-1",
        "f" * 64,
        10,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )
    discovery = repository.claim_review_pipeline_action(11)
    assert discovery is not None and discovery.stage == "discovery"
    listed = tuple(
        replace(item, library="ebooks", library_id="library-1")
        for item in _entries(report)
    )
    repository.complete_review_discovery(discovery, 1, "1" * 64, listed, 11)
    outputs = {
        "extraction": report.report_id,
        "proposal": proposal.proposal_set_id,
        "admission": case_id,
    }
    at = 12
    while (action := repository.claim_review_pipeline_action(at)) is not None:
        if action.item_id == "item-1":
            repository.advance_review_pipeline_action(
                action, outputs.get(action.stage), at + 1
            )
        else:
            repository.fail_review_pipeline_action(action, "failed", False, at)
        at += 2
    return repository, store


def test_book_matching_waits_for_a_library_added_back_while_paused(
    tmp_path: Path,
) -> None:
    """Book matching's check, made at every save, once reopened the old scan
    of a library added back while paused, beside the addition waiting for
    Resume, which the next start refused. It now waits for Resume, which
    checks that library's books (#2569)."""

    path = tmp_path / "application.sqlite3"
    repository, store = _prepared_case(path)
    other = "title_and_creator"
    store.write(_settings(2, ("ebooks", "history"), other), 1, (), accepted_at=100)
    store.write(_settings(3, ("history",), other), 2, (), accepted_at=101)
    repository.recover_review_pipeline((("primary", "history", "library-2", "f" * 64),))
    repository.set_review_pipeline_paused(True, 103)
    store.write(_settings(4, ("ebooks", "history"), other), 3, (), accepted_at=104)
    _reopened(path)
    work = "SELECT stage,state FROM review_preparation_work WHERE item_id='item-1'"
    assert repository._connection.execute(work).fetchone() != ("projection", "queued")
    repository.resume_review_pipeline(
        (
            ("primary", "ebooks", "library-1", "f" * 64),
            ("primary", "history", "library-2", "f" * 64),
        ),
        105,
    )
    assert repository._connection.execute(work).fetchone() == ("projection", "queued")
    repository.close()
    open_repository(path, create=False).close()


_HISTORY = (("primary", "history", "library-2", "f" * 64),)
_BOTH = (("primary", "ebooks", "library-1", "f" * 64), *_HISTORY)
_SCAN = "SELECT state FROM review_preparation_scans WHERE library_name='ebooks'"


def test_book_matching_leaves_a_removed_library_alone(tmp_path: Path) -> None:
    """A Book matching change saved while a library is removed once reopened
    that library's closed scan, which stayed open until preparation
    recovered after the save. Adding the library back while paused before
    then was refused as a conflict. The check now leaves libraries Settings no longer lists, and
    Resume checks the one added back (#2657)."""

    path = tmp_path / "application.sqlite3"
    repository, store = _prepared_case(path)
    store.write(
        _settings(2, ("ebooks", "history"), "identifier"), 1, (), accepted_at=100
    )
    store.write(_settings(3, ("history",), "identifier"), 2, (), accepted_at=101)
    repository.recover_review_pipeline(_HISTORY)
    store.write(_settings(4, ("history",), "title_and_creator"), 3, (), accepted_at=102)
    assert repository._connection.execute(_SCAN).fetchone() == ("completed",)
    repository.set_review_pipeline_paused(True, 103)
    store.write(
        _settings(5, ("ebooks", "history"), "title_and_creator"), 4, (), accepted_at=104
    )
    _reopened(path)
    repository.resume_review_pipeline(_BOTH, 105)
    work = "SELECT stage,state FROM review_preparation_work WHERE item_id='item-1'"
    assert repository._connection.execute(work).fetchone() == ("projection", "queued")
    repository.close()
    open_repository(path, create=False).close()


def test_aligning_book_matching_leaves_a_removed_library_alone(tmp_path: Path) -> None:
    """A start aligns Book matching before preparation recovers, so it too
    leaves a library the configuration no longer lists (#2657)."""

    path = tmp_path / "application.sqlite3"
    repository, store = _prepared_case(path)
    store.write(
        _settings(2, ("ebooks", "history"), "identifier"), 1, (), accepted_at=100
    )
    store.write(_settings(3, ("history",), "identifier"), 2, (), accepted_at=101)
    repository.recover_review_pipeline(_HISTORY)
    repository.align_book_matching(
        "title_and_creator", 102, libraries=(("primary", "history"),)
    )
    assert repository._connection.execute(_SCAN).fetchone() == ("completed",)
    repository.align_book_matching(
        "title_and_creator", 103, libraries=(("primary", "ebooks"),)
    )
    assert repository._connection.execute(_SCAN).fetchone() == ("processing",)
    repository.close()


def test_a_library_added_back_unpaused_is_checked_when_the_save_takes_effect(
    tmp_path: Path,
) -> None:
    """Added back while preparation runs, before preparation recovered after
    the matching save, the library's addition was refused in the same way.
    The generation the re-adding save starts now enrolls it and checks its
    books against Book matching (#2657)."""

    path = tmp_path / "application.sqlite3"
    repository, store = _prepared_case(path)
    store.write(
        _settings(2, ("ebooks", "history"), "identifier"), 1, (), accepted_at=100
    )
    store.write(_settings(3, ("history",), "identifier"), 2, (), accepted_at=101)
    repository.recover_review_pipeline(_HISTORY)
    store.write(_settings(4, ("history",), "title_and_creator"), 3, (), accepted_at=102)
    store.write(
        _settings(5, ("ebooks", "history"), "title_and_creator"), 4, (), accepted_at=103
    )
    work = "SELECT stage,state FROM review_preparation_work WHERE item_id='item-1'"
    assert repository._connection.execute(work).fetchone() == ("complete", "complete")
    # The re-adding save's generation as it starts: align, recover, drain.
    repository.align_book_matching(
        "title_and_creator", 104, libraries=tuple(pair[:2] for pair in _BOTH)
    )
    repository.recover_review_pipeline(_BOTH)
    repository.drain_library_additions(_BOTH, 105)
    assert repository._connection.execute(work).fetchone() == ("projection", "queued")
    repository.close()
    open_repository(path, create=False).close()
