"""Covers are compared again after the cover reviewer changes or recovers,
with no Policy change (#2289).

Two synthetic works go through the real composed preparation with an
OpenRouter fake answering every reviewer task, as in
`test_reviewer_answer_reuse`. A reviewer save is made through the real
reviewer access, and the eager request a committed save makes
(`ReviewApplication._reviewer_changed`) is made through the real
supervisor, and once through the composed review application; the next
scan's discovery is the backstop. Each read counts the reviewer's cover requests and the comparisons
stored.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence import review_preparation
from mechanical_librarian.adapters.persistence.cover_considerations import (
    SQLiteCoverConsiderationRepository,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.preparation_presentation import (
    refresh_preparation_work,
)
from mechanical_librarian.application import cover_consideration, review_pipeline
from mechanical_librarian.application.catalogue import TargetConnectionError
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.application.review_application import (
    compose_review_application,
)
from mechanical_librarian.application.reviewer_access import (
    OpenRouterFactory,
    ReviewerAccessOperations,
)
from mechanical_librarian.application.reviewer_contracts import QuestionCharge
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import MetadataReport, TargetFacts
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from mechanical_librarian.domain.proposal_set import ProposalSet, ProposalValueError
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support import reviewer_answer_volume
from tests.support.preparation_pipeline import _pipeline_configuration
from tests.support.reviewer_answer_volume import (
    ITEMS,
    KEY,
    PRODUCER,
    _report,
    _Reviewer,
    _Volume,
    prepared_volume,
)

_OTHER_MODEL = "synthetic/other-reviewer"
_HOUR = 3600


class _HookedReviewer(_Reviewer):
    """The fake whose volume sees each cover request after it is sent and
    before it is answered."""

    answering: Callable[[], None] = staticmethod(lambda: None)

    def run(
        self,
        *args: Any,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str:
        def answering() -> None:
            if sent is not None:
                sent()
            self.answering()

        return super().run(*args, charge=charge, sent=answering)


@dataclass
class _Library(_Volume):
    """A volume whose cover answers can be made to fail, or a reviewer save
    made while one is asked, read with the eager request a save makes."""

    covers_fail: bool = False
    # Whether the reviewer cannot be dispatched at all, as a fault that is
    # no reviewer access refusal leaves it: the comparison records the live
    # reviewer (#2327).
    dispatch_fails: bool = False
    # Whether the reviewer's service cannot be reached: reviewer access
    # refuses the dispatch and names the access revision it refused at.
    unreachable: bool = False
    during: Callable[[], None] | None = None
    # How many more cover requests each see a reviewer save to a new model
    # before they are answered.
    interrupts: int = 0
    # Whether Audiobookshelf no longer lists the library, as after it was
    # deleted and added again under a new id: each discovery is held as a
    # connection condition.
    library_gone: bool = False

    def access(
        self, repository: SQLiteMetadataReportRepository
    ) -> ReviewerAccessOperations:
        def client(_key: str, model: str) -> _Reviewer:
            if self.unreachable:
                raise ConnectionError("synthetic unreachable reviewer")
            reviewer = _HookedReviewer(model, self.counts, refusal=self.refusal)
            reviewer.answering = self._answering
            return reviewer

        operations = ReviewerAccessOperations(
            repository.reviewer_access_store(),
            openrouter_factory=cast("OpenRouterFactory", client),
            clock=lambda: self.now,
        )
        dispatch = operations.dispatch_cover_observation

        def dispatched(*, owner: bool = False) -> Any:
            if self.dispatch_fails:
                raise RuntimeError("synthetic dispatch fault")
            return dispatch(owner=owner)

        cast(Any, operations).dispatch_cover_observation = dispatched
        return operations

    def _answering(self) -> None:
        if self.during is not None:
            during, self.during = self.during, None
            during()
        if self.interrupts:
            self.interrupts -= 1
            self.save(
                api_key=KEY,
                model=f"synthetic/interrupting-{self.interrupts}",
                task="cover_observation",
            )
        if self.covers_fail:
            self.counts["cover_observation"] += 1
            raise RuntimeError("synthetic reviewer failure")

    def save(self, **change: Any) -> None:
        """One reviewer save through the real reviewer access, over the
        store a read has open, as the server makes it, or else over its own."""
        live = self._live
        repository = live or open_repository(self.database, cross_thread=True)
        try:
            access = self.access(repository)
            access.configure_openrouter(
                expected_revision=access.read().revision, **change
            )
        finally:
            if live is None:
                repository.close()

    def read(self, *, saved: bool = False, scan_now: bool = False) -> int | None:
        """Read the library through preparation; after a reviewer ``saved``,
        first make the eager request a committed save makes and return how
        many covers it queued, and with ``scan_now`` request the scan as Scan
        now does."""
        self._before = (saved, scan_now)
        try:
            with self.composed(kept=True):
                pass
        finally:
            self._live = None
        return self._queued

    _live: SQLiteMetadataReportRepository | None = None
    _before: tuple[bool, bool] = (False, False)
    _queued: int | None = None

    def _pipeline(self, repository: Any, supervisor: Any) -> Any:
        pipeline = super()._pipeline(repository, supervisor)
        self._live = repository
        saved, scan_now = self._before
        self._queued = None
        if saved:
            replay, ready = cast(
                "tuple[str, tuple[int, str] | None]",
                cast(Any, supervisor)._pipeline._cover_comparison(repository),
            )
            self._queued = pipeline.request_cover_comparison(replay, ready)
        if scan_now:
            pipeline.request(
                "primary", "ebooks", trigger=PreparationTrigger.MANUAL_SCAN
            )
        discover = pipeline._discover

        def discovering(*args: Any) -> Any:
            if self.library_gone:
                raise TargetConnectionError("unavailable")
            return discover(*args)

        cast(Any, pipeline)._discover = discovering
        return pipeline

    def comparisons(self) -> list[tuple[str, str, str | None, str, int]]:
        """Each case's current comparison: case, id, model, status and how
        many comparisons the case has, by case."""
        with sqlite3.connect(self.database) as connection:
            return connection.execute(
                "SELECT pointer.review_case_id,pointer.consideration_id,"
                "json_extract(c.document,'$.reviewer_model'),"
                "json_extract(c.document,'$.reviewer_status'),"
                "(SELECT count(*) FROM cover_considerations every "
                "WHERE every.review_case_id=pointer.review_case_id) "
                "FROM current_cover_considerations pointer "
                "JOIN cover_considerations c "
                "ON c.consideration_id=pointer.consideration_id "
                "ORDER BY pointer.review_case_id"
            ).fetchall()

    def asked(self) -> int:
        """Cover requests since the last call."""
        return self.taken()["cover_observation"]

    def triggers(self) -> list[tuple[str, int]]:
        """What Activity says started the run it shows, as it reads it: each
        cause and how often it was asked for; none without a run."""
        repository = open_repository(self.database)
        try:
            presentation = repository.preparation_presentation(self.now)
        finally:
            repository.close()
        if presentation is None:
            return []
        return [
            (item.trigger.value, item.accepted_count) for item in presentation.triggers
        ]


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Library:
    value = prepared_volume(tmp_path, monkeypatch, _Library)
    # Every clock composition builds, the comparisons' among them, reads the
    # volume's, so a test moves time for preparation and comparison alike.
    monkeypatch.setattr(
        composition, "time", SimpleNamespace(time=lambda: float(value.now))
    )
    # The two works open with no reviewer request owed.
    value.read()
    assert value.asked() == 2
    assert [row[2:] for row in value.comparisons()] == [
        ("synthetic/reviewer", "completed", 1),
        ("synthetic/reviewer", "completed", 1),
    ]
    return value


def _kept(monkeypatch: pytest.MonkeyPatch, report_id: str) -> None:
    """Make the ProposalSet of ``report_id`` have nothing actionable, as a
    recent write or a changed pin leaves a kept case (ADR-0105)."""
    actionable = review_preparation.is_actionable

    def is_actionable(proposal: ProposalSet) -> bool:
        return proposal.report_id != report_id and actionable(proposal)

    monkeypatch.setattr(review_preparation, "is_actionable", is_actionable)


@pytest.mark.parametrize("eager", [True, False], ids=["eager", "discovery"])
def test_a_cover_model_change_compares_each_actionable_cover_again_once(
    library: _Library, monkeypatch: pytest.MonkeyPatch, eager: bool
) -> None:
    """A1, A6: a new cover model compares each actionable current cover
    again exactly once, by the save's eager request or, without it, by the
    next scan's discovery; a kept case is untouched and a second read adds
    nothing. The eager request names the reviewer change in Activity.

    Negative control: with the replay test dropped from `_COVER_DUE_SQL`
    (main before #2289), no cover is compared again under the new model, by
    either path."""
    before = library.comparisons()
    kept_case = before[1][0]
    with sqlite3.connect(library.database) as connection:
        (item,) = connection.execute(
            "SELECT item_id FROM review_preparation_work WHERE review_case_id=?",
            (kept_case,),
        ).fetchone()
    _kept(monkeypatch, library.reports[item].report_id)
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    # A reviewer save also asks for description work, whose projection
    # would compare the cover anyway; without it only the cover's own test
    # brings the work back.
    with sqlite3.connect(library.database) as connection:
        assert connection.execute(
            "DELETE FROM description_preparation_pending"
        ).rowcount
    queued = library.read(saved=eager)

    assert queued == (1 if eager else None)
    assert library.asked() == 1
    after = library.comparisons()
    assert after[0][2:] == (_OTHER_MODEL, "completed", 2)
    assert after[1] == before[1]
    if eager:
        assert library.triggers() == [(PreparationTrigger.REVIEWER_CHANGED.value, 1)]
    else:
        assert PreparationTrigger.REVIEWER_CHANGED.value not in dict(library.triggers())

    assert library.read(saved=eager) == (0 if eager else None)
    assert library.asked() == 0
    assert library.comparisons() == after


@pytest.mark.parametrize(
    "change",
    [
        {"api_key": "synthetic-openrouter-key-1111", "task": "cover_observation"},
        {"model": _OTHER_MODEL, "task": "description_rewrite"},
    ],
    ids=["key_replaced", "description_model"],
)
def test_a_save_that_keeps_the_cover_observer_compares_no_cover(
    library: _Library, change: dict[str, str]
) -> None:
    """A2: a reviewer save that leaves the cover observer's engine, model
    and profile as they were queues no cover, and every comparison stays
    current, though the save moved the access revision.

    Negative control: with the access revision back in the replay reference
    (main before #2289), both covers are compared again."""
    before = library.comparisons()
    library.save(**({"api_key": KEY, "model": "synthetic/reviewer"} | change))

    assert library.read(saved=True) == 0
    assert library.asked() == 0
    assert library.comparisons() == before
    assert PreparationTrigger.REVIEWER_CHANGED.value not in dict(library.triggers())


def _failed_twice(library: _Library) -> list[tuple[str, str, str | None, str, int]]:
    """Make the reviewer fail and both covers be compared again under a new
    model, so each case's current comparison holds a failed answer."""
    library.covers_fail = True
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    assert library.read(saved=True) == 2
    assert library.asked() == 2
    failed = library.comparisons()
    assert [row[3:] for row in failed] == [("failed", 2), ("failed", 2)]
    return failed


def test_a_failed_cover_answer_is_asked_again_by_its_pace_then_stops(
    library: _Library,
) -> None:
    """A3: a failed answer is asked again by itself 1, 2, 4, 8 and 16 hours
    after each failure in a row, not before, and not after the fifth retry.

    Negative control: with `_FAILED_ANSWER_PACE_SQL` dropped from
    `_COVER_DUE_SQL`, no failed answer is asked again by itself."""
    _failed_twice(library)
    library.read()
    assert library.asked() == 0
    for failures, hours in enumerate((1, 2, 4, 8, 16), start=1):
        # Each wait runs from the latest failed comparison.
        library.now += hours * _HOUR - 60
        library.read()
        assert library.asked() == 0, failures
        library.now += 60
        library.read()
        assert library.asked() == 2, failures
        assert [row[3:] for row in library.comparisons()] == [
            ("failed", 2 + failures),
            ("failed", 2 + failures),
        ]
    library.now += 100 * _HOUR
    library.read()
    assert library.asked() == 0


@pytest.mark.parametrize("how", ["reviewer_save", "scan_now"])
def test_a_failed_cover_answer_is_asked_again_after_a_save_or_scan_now(
    library: _Library, how: str
) -> None:
    """A3: a failed answer is asked again after any reviewer save while the
    cover reviewer is ready, and at Scan now, whatever its pace; once the
    reviewer answers, the comparison is complete and nothing more is asked.

    Negative control: with `make_failed_cover_answers_due` not called on a
    manual scan, or the revision test dropped from `_COVER_DUE_SQL`, nothing
    is asked."""
    _failed_twice(library)
    library.covers_fail = False
    if how == "reviewer_save":
        library.save(
            api_key="synthetic-openrouter-key-1111",
            task="cover_observation",
            model=_OTHER_MODEL,
        )
        assert library.read(saved=True) == 2
    else:
        library.read(scan_now=True)
    assert library.asked() == 2
    assert [row[2:] for row in library.comparisons()] == [
        (_OTHER_MODEL, "completed", 3),
        (_OTHER_MODEL, "completed", 3),
    ]
    library.read(saved=True, scan_now=True)
    assert library.asked() == 0


def test_each_scan_now_scans_a_library_whose_cover_answer_keeps_failing(
    library: _Library,
) -> None:
    """Scan now on a library at rest is a fresh scan, however often a failed
    cover answer it asks again fails again. Making that answer due opens the
    closed scan to project the work, and the request once read the scan as
    running: each press added a rediscovery to the earlier run's three, and
    the third ended the scan with a Preparation enrollment the table refuses,
    which stopped preparation for good, a restart included.

    Negative control: with the scan read after `make_failed_cover_answers_due`
    in `_request_review_scan_unpaused`, the first press leaves the scan queued
    for a rediscovery counted on the earlier run's, and without the
    `_adopt_enrollment_states` fix a later press stops preparation."""
    _failed_twice(library)
    for _press in range(5):
        library.read(scan_now=True)
        assert library.asked() == 2
        with sqlite3.connect(library.database) as connection:
            assert connection.execute(
                "SELECT state,rescan_requested,refresh_count "
                "FROM review_preparation_scans"
            ).fetchall() == [("completed", 0, 1)]
            assert connection.execute(
                "SELECT state,total FROM review_preparation_presentation "
                "WHERE row_id='run'"
            ).fetchone() == ("completed_clean", 2)
    assert [row[3:] for row in library.comparisons()] == [
        ("failed", 7),
        ("failed", 7),
    ]


def test_scan_now_while_a_rescan_waits_on_a_missing_library_keeps_the_store(
    library: _Library,
) -> None:
    """Scan now asks each failed cover answer again by putting its work back
    in the queue. When the run that shows those works is still open, here
    because its rescan found the library gone from Audiobookshelf (deleted
    and added again under a new id), Preparation's rows for the works follow
    them back to the queue. They once kept saying complete: the store
    refused the mismatch at the next start, so the service could not start
    and the owner could not reach Settings to correct the library id.

    Negative control: without the no-trigger branch of
    `requeue_projection_work` (main's function before this fix), the open
    after Scan now fails with "database is unavailable or incompatible"."""
    _failed_twice(library)
    library.now += 60
    # A reviewer save's requeue opens a run over both works; the read's own
    # request then asks for a rescan, which finds the library gone once the
    # works are complete.
    repository = open_repository(library.database)
    try:
        connection = repository._connection
        rows = connection.execute(
            "SELECT work_id,scan_id FROM review_preparation_work ORDER BY work_id"
        ).fetchall()
        connection.execute("BEGIN IMMEDIATE")
        review_preparation.requeue_projection_work(
            connection, rows, library.now, PreparationTrigger.REVIEWER_CHANGED
        )
        connection.execute("COMMIT")
    finally:
        repository.close()
    library.now += 60
    library.library_gone = True
    library.read()
    with sqlite3.connect(library.database) as connection:
        assert connection.execute(
            "SELECT state FROM review_preparation_scans"
        ).fetchall() == [("queued",)]
        assert connection.execute(
            "SELECT cycle_state FROM review_preparation_presentation "
            "WHERE row_kind='enrollment'"
        ).fetchall() == [("queued",)]
        assert connection.execute(
            "SELECT current_work_state FROM review_preparation_presentation "
            "WHERE row_kind='work'"
        ).fetchall() == [("complete",), ("complete",)]

    library.now += 60
    repository = open_repository(library.database)
    try:
        repository.request_review_scan(
            "primary",
            "ebooks",
            "lib-1",
            PRODUCER,
            library.now,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
    finally:
        repository.close()

    reopened = open_repository(library.database)
    try:
        assert (
            reopened._connection.execute(
                "SELECT w.state,p.current_work_state,p.work_outcome "
                "FROM review_preparation_work w JOIN review_preparation_presentation p "
                "ON p.work_id=w.work_id ORDER BY w.work_id"
            ).fetchall()
            == [("queued", "queued", "ready")] * 2
        )
    finally:
        reopened.close()
    # Once Audiobookshelf lists the library again, the works are prepared
    # and their failed cover answers asked again.
    library.library_gone = False
    library.covers_fail = False
    library.read()
    assert library.asked() == 2
    assert [row[3] for row in library.comparisons()] == ["completed", "completed"]


def _copied_store(library: _Library, copy: Path) -> None:
    """Copy the store as a stop at this moment leaves it."""
    source = sqlite3.connect(library.database)
    target = sqlite3.connect(copy)
    try:
        source.backup(target)
    finally:
        source.close()
        target.close()


@pytest.mark.parametrize("press", ["resume", "scan_now"])
def test_a_requeue_with_no_trigger_while_a_run_prepares_keeps_the_store(
    library: _Library, tmp_path: Path, press: str
) -> None:
    """Resume, or a Scan now in the second a book finished, puts a book the
    open run has just completed back in the queue with no trigger. The
    stored run keeps the outcome the book reached as its recovery high
    water, so a stop at that moment leaves a store the next start opens.

    Negative control: with the `mark_preparation_recovery` loop dropped from
    `requeue_projection_work`, the copy is refused as "database is
    unavailable or incompatible"; on main before this change it was too."""
    copy = tmp_path / "copy" / library.database.name
    copy.parent.mkdir(mode=0o700)
    calls = 0

    def during() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            # The first cover is being compared; wait for the second, when
            # the first book is complete under the open run.
            library.during = during
            return
        if press == "resume":
            library.now += 60
            connection = sqlite3.connect(library.database, isolation_level=None)
            try:
                connection.execute("BEGIN IMMEDIATE")
                for (case,) in connection.execute(
                    "SELECT review_case_id FROM review_preparation_work "
                    "WHERE state='complete'"
                ).fetchall():
                    review_preparation.requeue_case_projection(
                        connection, case, library.now
                    )
                connection.execute("COMMIT")
            finally:
                connection.close()
        else:
            assert library._live is not None
            library._live.request_review_scan(
                "primary",
                "ebooks",
                "lib-1",
                PRODUCER,
                library.now,
                trigger=PreparationTrigger.MANUAL_SCAN,
            )
        _copied_store(library, copy)

    library.covers_fail = True
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.during = during
    library.read(saved=True)
    assert calls == 2
    open_repository(copy).close()
    # The live store goes on to finish preparing.
    library.covers_fail = False
    library.read()
    with sqlite3.connect(library.database) as connection:
        assert connection.execute(
            "SELECT state FROM review_preparation_work"
        ).fetchall() == [("complete",), ("complete",)]


def _queue(library: _Library) -> None:
    """Queue each current case's projection again with no trigger, as
    Resume's request does (`requeue_case_projection`)."""
    repository = open_repository(library.database)
    try:
        connection = repository._connection
        connection.execute("BEGIN IMMEDIATE")
        for (case,) in connection.execute(
            "SELECT review_case_id FROM current_cover_considerations"
        ).fetchall():
            review_preparation.requeue_case_projection(connection, case, library.now)
        connection.execute("COMMIT")
    finally:
        repository.close()


def _resume(library: _Library) -> None:
    """Queue each current case's projection again, as Resume does, and read."""
    _queue(library)
    library.read()


def test_a_triggered_requeue_opens_the_cycle_of_a_scan_now_on_a_reopened_scan(
    library: _Library,
) -> None:
    """A Scan now made while Resume's requeue has the closed scan open again
    under a finished run is enrolled with only its pending cycle; a reviewer
    save's requeue then opens that cycle for the projections it shows,
    instead of refusing the save's comparison request, and a further press
    within that second is the same request again.

    Negative control: with the enrollment's `cycle_id` alone read in
    `reopen_preparation_projection`, the requeue fails the presentation
    table's CHECK constraint; without the same-cycle return in
    `accept_preparation_trigger`, the further press fails it."""
    _queue(library)
    repository = open_repository(library.database)
    try:
        connection = repository._connection
        repository.request_review_scan(
            "primary",
            "ebooks",
            "lib-1",
            PRODUCER,
            library.now,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
        assert connection.execute(
            "SELECT cycle_id IS NULL,pending_cycle_id IS NULL,cycle_state "
            "FROM review_preparation_presentation WHERE row_kind='enrollment'"
        ).fetchall() == [(1, 0, "queued")]
        rows = connection.execute(
            "SELECT work_id,scan_id FROM review_preparation_work ORDER BY work_id"
        ).fetchall()
        connection.execute("BEGIN IMMEDIATE")
        review_preparation.requeue_projection_work(
            connection, rows, library.now, PreparationTrigger.REVIEWER_CHANGED
        )
        connection.execute("COMMIT")
        assert connection.execute(
            "SELECT cycle_id IS NULL,pending_cycle_id IS NULL,cycle_state "
            "FROM review_preparation_presentation WHERE row_kind='enrollment'"
        ).fetchall() == [(0, 1, "processing")]
        # A second press in the same second is the same request again.
        repository.request_review_scan(
            "primary",
            "ebooks",
            "lib-1",
            PRODUCER,
            library.now,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
    finally:
        repository.close()
    library.read()
    assert library.triggers() == [("manual_scan", 1), ("reviewer_changed", 1)]


def test_scan_now_scans_a_library_whose_closed_scan_resume_opened_again(
    library: _Library,
) -> None:
    """Scan now made while Resume's requeue has a closed scan open again to
    project its works scans the library, though the run that closed it had
    rediscovered it three times: that run ended, and the reopened scan has
    made no rediscovery of its own, so the owner's request is not counted
    against the earlier run's (#2062). The press was absorbed: the scan
    completed with no discovery of the library.

    Negative control: with `refresh_count=0` dropped from
    `_REOPEN_LATEST_SCAN_SQL`, the scan completes when its projections are
    done, with no discovery queued."""
    with sqlite3.connect(library.database) as connection:
        # The closed run rediscovered the library three times.
        connection.execute("UPDATE review_preparation_scans SET refresh_count=3")
    library.now += 60
    _queue(library)
    library.read(scan_now=True)
    scan = "SELECT state,rescan_requested,refresh_count FROM review_preparation_scans"
    with sqlite3.connect(library.database) as connection:
        # The projections done, the scan is queued to discover the library.
        assert connection.execute(scan).fetchall() == [("queued", 0, 0)]
    library.read()
    with sqlite3.connect(library.database) as connection:
        assert connection.execute(scan).fetchall() == [("completed", 0, 1)]
    assert library.triggers() == [("manual_scan", 1)]


def test_a_requeue_asks_a_failed_cover_answer_only_when_it_is_due(
    library: _Library,
) -> None:
    """A3: a projection queued again for another reason, as by Resume,
    asks no failed answer that is not due, so it costs the owner nothing;
    Scan now still asks it whatever its pace, and once its pace is reached
    a plain requeue asks it.

    Negative control: with every projection asking a failed answer again,
    the first Resume asks both."""
    _failed_twice(library)
    library.now += 60
    _resume(library)
    assert library.asked() == 0
    assert _compared(library) == [2, 2]
    library.read(scan_now=True)
    assert library.asked() == 2
    assert _compared(library) == [3, 3]
    library.now += 60
    _resume(library)
    assert library.asked() == 0
    # The Scan now answer was the second failure in a row: due 2 hours on.
    library.now += 2 * _HOUR
    _resume(library)
    assert library.asked() == 2
    assert _compared(library) == [4, 4]


def test_a_cover_written_since_it_failed_is_compared_after_its_fresh_read(
    library: _Library,
) -> None:
    """A3: a reviewer save leaves a work a cover write asked to be read
    afresh to its next discovery, which reads the written cover before it
    compares, so the reviewer is asked about that picture alone and never
    about the one from before the write.

    Negative control: with works awaiting a fresh read projected at the
    save, the save queues both, and the reviewer is asked about the
    superseded pictures too."""
    _failed_twice(library)
    library.covers_fail = False
    library.stage((5, 6, 7, 8))
    library.reports = {
        "item-1": _report("item-1", "A first synthetic description.", (5, 6)),
        "item-2": _report("item-2", "A second synthetic description.", (7, 8)),
    }
    with sqlite3.connect(library.database) as connection:
        for item in ITEMS:
            review_preparation.mark_preparation_work_fresh(
                connection, "primary", "ebooks", item
            )
    library.save(
        api_key="synthetic-openrouter-key-1111",
        task="cover_observation",
        model=_OTHER_MODEL,
    )
    assert library.read(saved=True) == 0
    assert library.asked() == 2
    with sqlite3.connect(library.database) as connection:
        compared = {
            row[0]
            for row in connection.execute(
                "SELECT c.report_id FROM current_review_case_lineages lineage "
                "JOIN current_cover_considerations pointer "
                "ON pointer.review_case_id=lineage.review_case_id "
                "JOIN cover_considerations c "
                "ON c.consideration_id=pointer.consideration_id"
            )
        }
    assert compared == {report.report_id for report in library.reports.values()}


def test_scan_now_asks_a_failed_answer_awaiting_a_fresh_read(
    library: _Library,
) -> None:
    """A3: Scan now leaves a work awaiting a fresh read to its extraction,
    and the projection that follows still asks its failed answer again,
    whatever its pace.

    Negative control: with only the works Scan now projects marked, the
    fresh read's projection keeps the failure and asks nothing."""
    _failed_twice(library)
    library.covers_fail = False
    with sqlite3.connect(library.database) as connection:
        for item in ITEMS:
            review_preparation.mark_preparation_work_fresh(
                connection, "primary", "ebooks", item
            )
    library.read(scan_now=True)
    assert library.asked() == 2
    assert [row[3] for row in library.comparisons()] == ["completed", "completed"]


def test_scan_now_asks_a_failed_answer_of_a_work_already_queued(
    library: _Library,
) -> None:
    """A3: Scan now over works another request already queued, as
    Automatic's confirmation does, keeps their place and still asks each
    failed answer again, whatever its pace.

    Negative control: with only the works Scan now projects marked, the
    queued works keep their failures and nothing is asked."""
    _failed_twice(library)
    library.covers_fail = False
    _queue(library)
    library.read(scan_now=True)
    assert library.asked() == 2
    assert [row[3] for row in library.comparisons()] == ["completed", "completed"]


def test_scan_now_asks_once_though_the_projection_then_fails(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A3: the comparison that answers Scan now meets its request as it is
    recorded, so when the projection then fails, its retry keeps the new
    failure until its own pace rather than asking again under the same
    request.

    Negative control: with the mark cleared only when a projection
    completes, the retry an hour later asks both again."""
    _failed_twice(library)
    persist = SQLiteMetadataReportRepository.persist_shadow_outcome
    failed: set[str] = set()

    def fail_once(self: Any, review_case_id: str, *args: Any, **kwargs: Any) -> Any:
        if review_case_id not in failed:
            failed.add(review_case_id)
            raise sqlite3.OperationalError("synthetic projection failure")
        return persist(self, review_case_id, *args, **kwargs)

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "persist_shadow_outcome", fail_once
    )
    library.read(scan_now=True)
    assert library.asked() == 2
    assert _compared(library) == [3, 3]
    # The failed projections are tried again an hour on (#2198); the new
    # failure, the second in a row, is due two hours on.
    library.now += _HOUR
    library.read()
    assert library.asked() == 0
    assert _compared(library) == [3, 3]
    library.now += _HOUR
    library.read()
    assert library.asked() == 2


def test_a_store_whose_closed_scan_ran_again_without_a_trigger_opens(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reviewer save whose projections fail once leaves its run finished
    with failures; an hour on, the retry reopens the closed scan with no
    trigger and closes it again in the same state, the works now complete.
    The finished cycle Preparation shows is history from then on, so its
    works may differ from the authoritative ones, and the store still opens
    and reads.

    Negative control: with `_enrollment_updated_at < scan_updated_at`
    dropped from `validate_preparation_presentation`, the next open refuses
    the store as incompatible."""
    persist = SQLiteMetadataReportRepository.persist_shadow_outcome
    failed: set[str] = set()

    def fail_once(self: Any, review_case_id: str, *args: Any, **kwargs: Any) -> Any:
        if review_case_id not in failed:
            failed.add(review_case_id)
            raise sqlite3.OperationalError("synthetic projection failure")
        return persist(self, review_case_id, *args, **kwargs)

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "persist_shadow_outcome", fail_once
    )
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    assert library.read(saved=True) == 2
    library.now += _HOUR
    library.read()
    library.now += _HOUR
    library.read()
    assert library.triggers() == [("reviewer_changed", 1)]


def test_scan_now_while_a_projection_runs_past_its_comparison_asks_next(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A3: Scan now made while a projection runs past its comparison, which
    kept a failure not yet due, marks that work too, and the next
    discovery projects it and asks; the comparison that answers consumes
    the request, so later reads ask nothing.

    Negative control: with a running work left unmarked, the request is
    lost and the next read asks nothing."""
    _failed_twice(library)
    persist = SQLiteMetadataReportRepository.persist_shadow_outcome
    seen: list[str] = []

    def scan_now_once(self: Any, review_case_id: str, *args: Any, **kwargs: Any) -> Any:
        # The owner's Scan now lands while the first projection runs, after
        # its comparison; the other work is still queued.
        if not seen:
            outer = self._connection.in_transaction
            if not outer:
                self._connection.execute("BEGIN IMMEDIATE")
            review_preparation.make_failed_cover_answers_due(
                self._connection, "primary", "ebooks", library.now
            )
            if not outer:
                self._connection.execute("COMMIT")
        seen.append(review_case_id)
        return persist(self, review_case_id, *args, **kwargs)

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "persist_shadow_outcome", scan_now_once
    )
    library.now += 60
    _resume(library)
    # The queued work asks at its projection; the running one has passed.
    assert library.asked() == 1
    library.read()
    assert library.asked() == 1
    assert [row[3] for row in library.comparisons()] == ["failed", "failed"]
    assert _compared(library) == [3, 3]
    library.read()
    assert library.asked() == 0


def test_a_comparison_that_copies_a_failure_keeps_the_owners_request(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A3: the owner's Scan now request is met only by a comparison that asked
    the reviewer, that holds no failed answer, or whose failure came from an
    attempt of its own. One recorded without a live request that still holds
    a failure and carries the attempt it copied, as a failure copied to a new
    Book matching level does (#2292), keeps the mark for the next projection.

    Negative control: with the mark cleared by every comparison, the copied
    failure ends the owner's request."""
    _failed_twice(library)
    record = SQLiteCoverConsiderationRepository.record_cover_consideration

    def copied(self: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs["reviewer_asked"] = False
        return record(self, *args, **kwargs)

    def copied_attempt(_case: str, supersedes_id: str | None, *_args: Any) -> Any:
        with sqlite3.connect(library.database) as connection:
            return connection.execute(
                "SELECT json_extract(document,'$.reviewer_attempt_id') "
                "FROM cover_considerations WHERE consideration_id=?",
                (supersedes_id,),
            ).fetchone()[0]

    monkeypatch.setattr(
        SQLiteCoverConsiderationRepository, "record_cover_consideration", copied
    )
    monkeypatch.setattr(cover_consideration, "_reviewer_attempt_id", copied_attempt)
    library.read(scan_now=True)
    assert _compared(library) == [3, 3]
    with sqlite3.connect(library.database) as connection:
        marks = connection.execute(
            "SELECT cover_reask FROM review_preparation_work ORDER BY work_id"
        ).fetchall()
    assert marks == [(1,), (1,)]


def _marks(library: _Library) -> list[int]:
    """Each work's mark that the owner asked its failed cover answer again,
    in the order of its case, as `_compared` and `comparisons` read them."""
    with sqlite3.connect(library.database) as connection:
        return [
            row[0]
            for row in connection.execute(
                "SELECT cover_reask FROM review_preparation_work "
                "ORDER BY review_case_id"
            )
        ]


def _attempts(library: _Library) -> list[str | None]:
    """The reviewer attempt each case's current comparison holds (#2292)."""
    with sqlite3.connect(library.database) as connection:
        return [
            row[0]
            for row in connection.execute(
                "SELECT json_extract(c.document,'$.reviewer_attempt_id') "
                "FROM current_cover_considerations pointer "
                "JOIN cover_considerations c "
                "ON c.consideration_id=pointer.consideration_id "
                "ORDER BY pointer.review_case_id"
            )
        ]


def _mark_queued(library: _Library) -> None:
    """Queue each work's projection again, then make the owner's Scan now
    request over them: queued, they keep their place and are only marked."""
    _queue(library)
    with sqlite3.connect(library.database) as connection:
        connection.execute("BEGIN IMMEDIATE")
        review_preparation.make_failed_cover_answers_due(
            connection, "primary", "ebooks", library.now
        )
        connection.execute("COMMIT")
    assert _marks(library) == [1, 1]


def test_a_failure_copied_by_a_book_matching_change_keeps_its_pace(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S1, S2 (#2292): a Book matching change before a failed answer is due
    copies the failure without asking, and the copy carries the attempt it
    copied. The pace counts that one attempt from the original failure, so
    the answer is asked again an hour after the failure, not delayed by the
    copy.

    Negative control: counting every failed comparison from the latest
    (main before #2292), the copy waits two hours from itself and nothing
    is asked at the hour."""
    _failed_twice(library)
    failed_at = library.now
    attempts = _attempts(library)
    assert None not in attempts and len(set(attempts)) == 2
    configuration = _pipeline_configuration()
    assert configuration.review is not None
    monkeypatch.setattr(
        reviewer_answer_volume,
        "_pipeline_configuration",
        lambda: replace(
            configuration,
            review=replace(
                configuration.review,
                work_identity=WorkIdentityLevel.TITLE_AND_CREATOR,
            ),
        ),
    )
    library.now += 300
    library.read()
    assert library.asked() == 0
    assert [row[3:] for row in library.comparisons()] == [
        ("failed", 3),
        ("failed", 3),
    ]
    assert _attempts(library) == attempts
    library.now = failed_at + _HOUR - 60
    library.read()
    assert library.asked() == 0
    library.now = failed_at + _HOUR
    library.read()
    assert library.asked() == 2
    assert _compared(library) == [4, 4]


def test_scan_now_over_an_unreachable_reviewer_compares_each_cover_once(
    library: _Library,
) -> None:
    """S3 (#2292): Scan now over a cover reviewer that cannot be reached
    stores one comparison per cover, whose refused dispatch is an attempt
    of its own and meets the owner's request, so later discoveries neither
    project the works again nor store another comparison.

    Negative control: with the mark cleared only by a comparison that asked
    or holds no failure (main before #2292), every poll stores one more
    comparison per cover and the marks stay."""
    _failed_twice(library)
    library.unreachable = True
    library.read(scan_now=True)
    assert _compared(library) == [3, 3]
    assert _marks(library) == [0, 0]
    for _poll in range(3):
        library.now += 900
        library.read()
        assert _compared(library) == [3, 3]
        assert _marks(library) == [0, 0]
    assert library.asked() == 0


def test_an_owner_retry_that_fails_live_meets_the_scan_now_request(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S3 (#2292): the owner's Retry visual review on a cover whose queued
    work Scan now marked asks the reviewer live; when that fails, its
    comparison holds a failure of its own and meets the request, so the
    queued projection keeps it for its pace rather than asking again at
    once. Request accounting is unchanged: the Retry counts no request.

    Negative control: with the mark cleared only by a comparison the
    upgrade's accounting asked (main before #2292), the queued projection
    asks the retried cover again at once."""
    monkeypatch.setattr(
        review_pipeline,
        "time",
        SimpleNamespace(
            time=lambda: float(library.now),
            monotonic=time.monotonic,
            sleep=time.sleep,
        ),
    )
    _failed_twice(library)
    library.now += 60
    _mark_queued(library)
    counted = library.counted()["cover_observation"]
    retried = library.comparisons()[0][0]
    with _application(library) as (application, _repository, _considerations):
        retry = application.retry_cover_consideration(retried)
    assert retry["reviewer_status"] == "failed"
    assert library.asked() == 1
    assert library.counted()["cover_observation"] == counted
    assert _compared(library) == [3, 2]
    assert _marks(library) == [0, 1]
    library.read()
    assert library.asked() == 1
    assert _compared(library) == [3, 3]
    assert _marks(library) == [0, 0]


def test_a_save_and_failed_retry_after_the_readiness_read_ask_nothing_at_once(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S4 (#2292): preparation reads the cover reviewer ready at one access
    revision; a reviewer save and the owner's failed Retry visual review at
    the new revision land before its due check. The check reads the live
    revision in its own statement, so the new failure is not due at once
    under the revision read before the save.

    Negative control: with the live revision left unread (main before
    #2292), the failure at the new revision reads as another recorded one
    and is due at once."""
    monkeypatch.setattr(
        review_pipeline,
        "time",
        SimpleNamespace(
            time=lambda: float(library.now),
            monotonic=time.monotonic,
            sleep=time.sleep,
        ),
    )
    _failed_twice(library)
    repository = open_repository(library.database, cross_thread=True)
    try:
        ready = library.access(repository).cover_observation_ready()
    finally:
        repository.close()
    assert ready is not None
    library.save(
        api_key="synthetic-openrouter-key-1111",
        model=_OTHER_MODEL,
        task="cover_observation",
    )
    retried = library.comparisons()[0][0]
    with _application(library) as (application, repository, considerations):
        retry = application.retry_cover_consideration(retried)
        assert retry["reviewer_status"] == "failed"
        assert retry["reviewer_access_revision"] == ready[0] + 1
        considerations.refresh_authority()
        (work,) = repository._connection.execute(
            "SELECT work_id FROM review_preparation_work WHERE review_case_id=?",
            (retried,),
        ).fetchone()
        assert not review_preparation.cover_answer_due(
            repository._connection,
            work,
            retried,
            considerations.replay_reference,
            ready,
            library.now,
        )


def _count_prepared(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The case of every cover observation prepared from now on."""
    prepared: list[str] = []
    prepare = cover_consideration.CoverConsiderationService.prepare_observation

    def counted(self: Any, review_case_id: str, *args: Any, **kwargs: Any) -> Any:
        prepared.append(review_case_id)
        return prepare(self, review_case_id, *args, **kwargs)

    monkeypatch.setattr(
        cover_consideration.CoverConsiderationService, "prepare_observation", counted
    )
    return prepared


def test_a_dispatch_fault_after_scan_now_is_not_prepared_again(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S5 (#2292, #2327): after Scan now, a dispatch that raises a fault no
    reviewer access refusal names is stored as an unavailable answer, which
    meets the owner's request, so later discoveries before its pace do not
    prepare the covers again."""
    _failed_twice(library)
    prepared = _count_prepared(monkeypatch)
    library.dispatch_fails = True
    library.read(scan_now=True)
    assert len(prepared) == 2
    assert _compared(library) == [3, 3]
    assert _marks(library) == [0, 0]
    prepared.clear()
    for _poll in range(3):
        library.now += 900
        library.read()
    assert prepared == []
    assert _compared(library) == [3, 3]
    assert library.asked() == 0


def test_a_dispatch_fault_that_is_not_recorded_meets_the_scan_now_request(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S5 (#2292): after Scan now, a dispatch fault whose comparison then
    fails to be recorded, as on a busy store, still meets the owner's
    request, so the covers are not asked again once the store recovers.

    Negative control: with no dispatch fault callback in the pipeline, the
    marks stay and the retry prepares both covers again."""
    _failed_twice(library)
    record = SQLiteCoverConsiderationRepository.record_cover_consideration

    def busy(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(
        SQLiteCoverConsiderationRepository, "record_cover_consideration", busy
    )
    library.dispatch_fails = True
    library.read(scan_now=True)
    assert _marks(library) == [0, 0]
    monkeypatch.setattr(
        SQLiteCoverConsiderationRepository, "record_cover_consideration", record
    )
    prepared = _count_prepared(monkeypatch)
    for _poll in range(3):
        library.now += 900
        library.read()
    assert prepared == []
    assert _compared(library) == [2, 2]


def test_a_reviewer_whose_dispatch_keeps_faulting_is_prepared_at_its_pace(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2327: once a failed answer is due, a dispatch that keeps raising a
    fault no reviewer access refusal names prepares each cover once at each
    step of the failed-answer pace, not at every poll, and stops after the
    fifth attempt in a row. Once the fault clears, a reviewer save asks each
    cover again.

    Negative control: with the fault bound to no reviewer (main before
    #2327), the fence refuses each comparison, so from the first hour on
    every poll prepares both covers again."""
    _failed_twice(library)
    prepared = _count_prepared(monkeypatch)
    library.dispatch_fails = True
    for attempts, hours in enumerate((1, 2, 4, 8), start=3):
        library.now += hours * _HOUR - 900
        library.read()
        assert prepared == []
        library.now += 900
        library.read()
        assert len(prepared) == 2
        prepared.clear()
        for _poll in range(2):
            library.read()
        assert prepared == []
        assert _compared(library) == [attempts, attempts]
    assert [row[2:4] for row in library.comparisons()] == [
        (_OTHER_MODEL, "unavailable"),
        (_OTHER_MODEL, "unavailable"),
    ]
    library.now += 16 * _HOUR
    library.read()
    assert len(prepared) == 2
    prepared.clear()
    library.now += 100 * _HOUR
    library.read()
    assert prepared == []
    assert library.asked() == 0

    library.dispatch_fails = library.covers_fail = False
    library.save(
        api_key="synthetic-openrouter-key-1111",
        model=_OTHER_MODEL,
        task="cover_observation",
    )
    library.read(saved=True)
    assert library.asked() == 2
    assert [row[3] for row in library.comparisons()] == ["completed", "completed"]


def test_an_answer_that_fails_to_be_recorded_after_scan_now_is_recorded_at_the_retry(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S5 bound (#2292, second review): with the pace spent, the owner's
    Scan now reaches a reviewer that answers, but recording the comparison
    meets one busy database. The answer came back, so the owner's request is
    not used up: the failed preparation's retry records the answer.

    Negative control: with the dispatch fault callback called for any
    failure, the marks clear at Scan now and the failed answers stay."""
    _failed_twice(library)
    for hours in (1, 2, 4, 8, 16):
        library.now += hours * _HOUR
        library.read()
        assert library.asked() == 2
    library.now += 100 * _HOUR
    library.read()
    assert library.asked() == 0
    assert [row[3] for row in library.comparisons()] == ["failed", "failed"]
    library.covers_fail = False
    record = SQLiteCoverConsiderationRepository.record_cover_consideration
    busy: set[str] = set()

    def busy_once(self: Any, document: str, **kwargs: Any) -> Any:
        case = kwargs["review_case_id"]
        if case not in busy:
            busy.add(case)
            raise sqlite3.OperationalError("database is locked")
        return record(self, document, **kwargs)

    monkeypatch.setattr(
        SQLiteCoverConsiderationRepository, "record_cover_consideration", busy_once
    )
    library.read(scan_now=True)
    assert library.asked() == 2
    assert _marks(library) == [1, 1]
    library.now += _HOUR
    library.read()
    assert [row[3] for row in library.comparisons()] == ["completed", "completed"]
    assert _marks(library) == [0, 0]


def test_a_failed_answer_the_owner_decided_on_is_not_asked_again(
    library: _Library,
) -> None:
    """A3: a comparison the owner decided on is not compared again for its
    failed answer, by a save, Scan now or its pace; the other one is."""
    failed = _failed_twice(library)
    library.covers_fail = False
    decided = failed[0]
    with sqlite3.connect(library.database) as connection:
        connection.execute(
            "INSERT INTO cover_consideration_events VALUES(?,?,?,?,NULL,?,?)",
            (
                "cover_consideration_event_" + "e" * 64,
                decided[1],
                decided[0],
                "no_action",
                1,
                json.dumps({"kind": "no_action"}),
            ),
        )
    library.save(
        api_key="synthetic-openrouter-key-1111",
        task="cover_observation",
        model=_OTHER_MODEL,
    )
    assert library.read(saved=True, scan_now=True) == 1
    library.now += 100 * _HOUR
    library.read()
    assert library.asked() == 1
    after = library.comparisons()
    assert after[0] == decided
    assert after[1][2:] == (_OTHER_MODEL, "completed", 3)


def test_a_save_while_a_cover_is_compared_leaves_no_cover_out_of_date(
    library: _Library,
) -> None:
    """A4: a reviewer save made while a cover is being compared under the
    model before it fails that comparison `stale` under the ADR-0062 fence,
    so no comparison under that model is kept; the read still ends with
    every cover compared under the model saved last and each work complete,
    and the next read adds nothing."""
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.during = lambda: library.save(
        api_key=KEY, model="synthetic/third-reviewer", task="cover_observation"
    )

    assert library.read(saved=True) == 2

    assert library.during is None
    # The interrupted request, then each cover under the last model.
    assert library.asked() == 3
    assert [row[2:] for row in library.comparisons()] == [
        ("synthetic/third-reviewer", "completed", 2),
        ("synthetic/third-reviewer", "completed", 2),
    ]
    with sqlite3.connect(library.database) as connection:
        assert connection.execute(
            "SELECT count(*) FROM cover_considerations "
            "WHERE json_extract(document,'$.reviewer_model')=?",
            (_OTHER_MODEL,),
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT DISTINCT stage,state FROM review_preparation_work"
        ).fetchall() == [("complete", "complete")]
    library.read(saved=True)
    assert library.asked() == 0


def test_a_cover_compared_again_reads_the_kept_answer_first(
    library: _Library,
) -> None:
    """A3: comparing a cover again asks the reviewer nothing it has a kept
    answer for (ADR-0112): moving back to a model that already answered
    compares both covers again with no request."""
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    assert library.read(saved=True) == 2
    assert library.asked() == 2
    library.save(api_key=KEY, model="synthetic/reviewer", task="cover_observation")

    assert library.read(saved=True) == 2

    assert library.asked() == 0
    assert [row[2:] for row in library.comparisons()] == [
        ("synthetic/reviewer", "completed", 3),
        ("synthetic/reviewer", "completed", 3),
    ]


def _compared(library: _Library) -> list[int]:
    """How many comparisons each case has."""
    return [row[4] for row in library.comparisons()]


def test_a_reviewer_that_cannot_be_dispatched_adds_one_comparison(
    library: _Library,
) -> None:
    """A3 bound (#2327): a reviewer that cannot be dispatched, by a fault that
    is no reviewer access refusal, is stored once for each cover as an
    unavailable answer of the live reviewer, like an access refusal. None is
    added at the polls before its pace and no request is made.

    Negative control: with the fault bound to no reviewer (main before
    #2327), the fence refuses the answer and no comparison is stored."""
    library.dispatch_fails = True
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    assert library.read(saved=True) == 2
    for _poll in range(3):
        library.now += 900
        library.read()
        assert [row[2:] for row in library.comparisons()] == [
            (_OTHER_MODEL, "unavailable", 2),
            (_OTHER_MODEL, "unavailable", 2),
        ]
    assert library.asked() == 0


def test_an_unreachable_reviewer_waits_for_its_pace_or_a_save(
    library: _Library,
) -> None:
    """A3: a cover reviewer that cannot be reached is refused by reviewer
    access, which names the revision it was refused at. Each cover is
    stored unavailable at that revision and is not asked again at the next
    discoveries; a save of the key at a new revision asks each once."""
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.unreachable = True
    assert library.read(saved=True) == 2
    assert library.asked() == 0
    with sqlite3.connect(library.database) as connection:
        assert connection.execute(
            "SELECT json_extract(c.document,'$.reviewer_status'),"
            "json_extract(c.document,'$.reviewer_access_revision') IS NOT NULL,"
            "json_extract(c.document,'$.reviewer_failure') IS NOT NULL "
            "FROM current_cover_considerations pointer JOIN cover_considerations c "
            "ON c.consideration_id=pointer.consideration_id"
        ).fetchall() == [("unavailable", 1, 1), ("unavailable", 1, 1)]
    for _poll in range(3):
        library.now += 900
        library.read()
        assert _compared(library) == [2, 2]

    library.unreachable = False
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.taken()
    assert library.read(saved=True) == 2
    assert library.asked() == 2
    assert [row[2:] for row in library.comparisons()] == [
        (_OTHER_MODEL, "completed", 3),
        (_OTHER_MODEL, "completed", 3),
    ]
    library.now += 900
    library.read()
    assert library.asked() == 0


def test_a_cover_reviewer_set_up_later_compares_each_cover_once(
    library: _Library,
) -> None:
    """A3: covers compared with no cover reviewer are each compared once
    more when one is saved, and then not again."""
    repository = open_repository(library.database, cross_thread=True)
    try:
        access = library.access(repository)
        access.clear_openrouter(expected_revision=access.read().revision)
        assert access.cover_observation_ready() is None
    finally:
        repository.close()
    library.read(saved=True)
    assert library.asked() == 0
    assert [row[3:] for row in library.comparisons()] == [
        ("unavailable", 2),
        ("unavailable", 2),
    ]
    library.now += 100 * _HOUR
    library.read()
    assert _compared(library) == [2, 2]

    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    assert library.read(saved=True) == 2
    assert library.asked() == 2
    assert [row[2:] for row in library.comparisons()] == [
        (_OTHER_MODEL, "completed", 3),
        (_OTHER_MODEL, "completed", 3),
    ]
    library.now += 900
    assert library.read(saved=True) == 0
    assert library.asked() == 0


@pytest.mark.parametrize("eager", [True, False], ids=["eager", "discovery"])
def test_a_cover_whose_stale_retries_ran_out_is_compared_at_the_next_read(
    library: _Library, eager: bool
) -> None:
    """A4: saves made while every attempt at a cover is being compared use
    up its stale retries, and its work ends `stale`; the next read, by the
    eager request a save makes or by discovery alone, compares it under the
    model saved last and completes the work. The stale work is run again by
    the existing stale handling, which brings it back with
    `_COVER_DUE_SQL` reading nothing as due."""
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.interrupts = 12
    library.read(saved=True)
    with sqlite3.connect(library.database) as connection:
        states = connection.execute(
            "SELECT stage,state FROM review_preparation_work ORDER BY item_id"
        ).fetchall()
        assert ("projection", "stale") in states, states
        # A reviewer save also asks for description work; without it only
        # the cover's own test brings the work back.
        connection.execute("DELETE FROM description_preparation_pending")
    library.interrupts = 0
    library.save(
        api_key=KEY, model="synthetic/third-reviewer", task="cover_observation"
    )
    library.taken()

    library.now += 900
    library.read(saved=eager)

    assert [row[2:4] for row in library.comparisons()] == [
        ("synthetic/third-reviewer", "completed"),
        ("synthetic/third-reviewer", "completed"),
    ]
    with sqlite3.connect(library.database) as connection:
        assert connection.execute(
            "SELECT DISTINCT stage,state FROM review_preparation_work"
        ).fetchall() == [("complete", "complete")]
    library.taken()
    library.now += 900
    library.read(saved=eager)
    assert library.asked() == 0


@contextmanager
def _application(
    library: _Library,
) -> Iterator[tuple[Any, SQLiteMetadataReportRepository, Any]]:
    """The review application over the volume, composed as the server
    composes it: the reviewer access whose change hook and serialization the
    application attaches, the store's admission and operation lock, the real
    preparation supervisor and cover comparisons. Yields the application,
    its store and its cover comparisons."""
    review = _pipeline_configuration().review
    assert review is not None
    repository = open_repository(
        library.database, cross_thread=True, admission=OperationAdmission()
    )
    recovery = composition.SQLiteProviderRecoveryStore.open(
        library.root / "provider-recovery.sqlite"
    )
    access = library.access(repository)
    supervisor = composition.create_review_pipeline(
        _pipeline_configuration(),
        library.database,
        library.root / "catalogue.sqlite",
        library.root / "artifacts",
        access,
        database_authority=repository.authority,
        provider_recovery=recovery,
        private_root=library.root / "private",
    )
    # The scan was asked for by the fixture's own producer. Asked for by the
    # composed one, as the server's was, it goes on where it is.
    ((library_id, producer),) = supervisor._pipeline._libraries.values()
    for table in ("review_preparation_scans", "review_preparation_work"):
        repository._connection.execute(
            f"UPDATE {table} SET library_id=?,producer_fingerprint=?",
            (library_id, producer),
        )
    repository._connection.commit()
    try:
        considerations = composition._compose_cover_considerations(
            repository,
            library.root / "artifacts",
            review,
            access,
            recovery,
            retained_root=library.root / "private" / "retained-covers",
        )
        application = compose_review_application(
            state_owner=repository,
            session_store=composition._OfflineSessionStore(),
            case_store=repository,
            decision_store=repository,
            library_store=repository,
            policy_store=repository,
            admission=repository.operation_admission,
            operation_lock=repository.operation_lock,
            verify_password=lambda _: False,
            session_digest=lambda _: "",
            client_digest=lambda _: "",
            clock=lambda: library.now,
            session_lifetime_seconds=1,
            graceful_shutdown_seconds=1,
            close_state_owner=False,
            preparation=supervisor,
            cover_considerations=considerations,
            reviewer_access=access,
        )
        yield application, repository, considerations
    finally:
        supervisor.stop()
        recovery.close()
        repository.close()


def test_a_reviewer_save_through_the_application_queues_each_cover(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A1 composed: a Settings → Reviewer save made through the review
    application, composed as the server composes it (the reviewer access
    whose change hook and serialization the application attaches, the
    store's admission and operation lock, the real preparation supervisor
    and cover comparisons), rebinds the live cover authority and queues
    each cover at projection with Activity naming the reviewer change. The
    save makes no reviewer request and returns within the test's bound.

    Negative control: with `_compare_covers_again` doing nothing, no work
    is queued and the bound replay reference is unchanged."""
    # The supervisor's pipeline keeps its own clock; it reads the volume's
    # too, so the read after the save moves on from the run it began.
    monkeypatch.setattr(
        review_pipeline,
        "time",
        SimpleNamespace(
            time=lambda: float(library.now),
            monotonic=time.monotonic,
            sleep=time.sleep,
        ),
    )
    with _application(library) as (application, repository, considerations):
        considerations.refresh_authority()
        before = cast(Any, repository)._current_cover_authority[1]
        assert before == considerations.replay_reference
        library.taken()

        reviewer = application.reviewer_access
        assert reviewer is not None
        failure: list[BaseException] = []

        def save() -> None:
            try:
                reviewer.configure_openrouter(
                    expected_revision=reviewer.read().revision,
                    api_key=KEY,
                    model=_OTHER_MODEL,
                    task="cover_observation",
                )
            except BaseException as error:  # noqa: BLE001 - reported below
                failure.append(error)

        thread = threading.Thread(target=save, daemon=True)
        thread.start()
        thread.join(30)
        assert not thread.is_alive(), "the reviewer save did not return"
        assert failure == []

        after = cast(Any, repository)._current_cover_authority[1]
        assert after != before
        assert after == considerations.replay_reference
        assert library.asked() == 0
        with sqlite3.connect(library.database) as connection:
            assert connection.execute(
                "SELECT stage,state,count(*) FROM review_preparation_work "
                "GROUP BY stage,state"
            ).fetchall() == [("projection", "queued", 2)]
        presentation = repository.preparation_presentation(library.now)
        assert presentation is not None
        assert (
            PreparationTrigger.REVIEWER_CHANGED.value,
            1,
        ) in [
            (item.trigger.value, item.accepted_count) for item in presentation.triggers
        ]

    library.read()
    assert library.asked() == 2
    assert [row[2:4] for row in library.comparisons()] == [
        (_OTHER_MODEL, "completed"),
        (_OTHER_MODEL, "completed"),
    ]


def test_a_stored_proposal_that_fails_validation_ends_the_request_unchanged(
    library: _Library,
) -> None:
    """A ProposalSet that no longer validates refuses the cover comparison
    request with its own error, and the request's transaction is rolled
    back: nothing is queued and the store takes the next write."""
    with sqlite3.connect(library.database) as connection:
        (trigger,) = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='proposal_sets_no_update'"
        ).fetchone()
        connection.execute("DROP TRIGGER proposal_sets_no_update")
        connection.execute(
            "UPDATE proposal_sets SET document="
            "json_set(document,'$.proposals',json('[{\"synthetic\":1}]'))"
        )
        connection.execute(trigger)
        (live,) = connection.execute(
            "SELECT DISTINCT json_extract(document,'$.replay_reference') "
            "FROM cover_considerations"
        ).fetchone()
    repository = open_repository(library.database)
    try:
        with pytest.raises(ProposalValueError):
            repository.request_cover_comparison("cover_replay_" + "b" * 64, None, 20)
        assert not repository._connection.in_transaction
        assert repository.request_cover_comparison(live, None, 20) == 0
    finally:
        repository.close()
    with sqlite3.connect(library.database) as connection:
        assert connection.execute(
            "SELECT DISTINCT stage,state FROM review_preparation_work"
        ).fetchall() == [("complete", "complete")]


def test_a_cover_question_a_save_interrupts_is_counted_as_it_was_sent(
    library: _Library,
) -> None:
    """The upgrade notice counts each cover question the reviewer was sent
    (#2189): the one a reviewer save interrupts, which the fence then
    refuses as stale, is counted too, so the count equals the questions
    sent.

    Negative control: with the count made in the transaction that records
    the comparison (main before #2189), the interrupted question rolls back
    with it and the count is one short."""
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.interrupts = 1
    library.read(saved=True)
    sent = library.asked()
    # The interrupted question, then each cover under the model saved last.
    assert sent == 3
    # The fixture's first read asked both covers.
    assert library.counted()["cover_observation"] == 2 + sent


def test_a_failed_cover_answer_asked_again_is_counted_each_time_it_is_sent(
    library: _Library,
) -> None:
    """Each question that fails after it was sent is counted, and so is
    asking it again, so the count equals the questions sent (#2189)."""
    _failed_twice(library)
    library.read(scan_now=True)
    assert library.asked() == 2
    assert [row[3:] for row in library.comparisons()] == [("failed", 3), ("failed", 3)]
    # Two at the fixture's read, two failed, two asked again.
    assert library.counted()["cover_observation"] == 6


def test_each_due_delayed_work_a_claim_promotes_keeps_its_row_true(
    library: _Library,
) -> None:
    """A claim promotes every due delayed work to the queue and runs one.
    Each promoted work's Preparation row follows it, so a stop after that
    claim leaves a store the next start opens.

    Negative control: with the `refresh_preparation_work` loop dropped from
    the promotion in `claim_review_pipeline_action`, the reopen fails with
    "database is unavailable or incompatible"."""
    library.now += 60
    repository = open_repository(library.database)
    try:
        connection = repository._connection
        rows = connection.execute(
            "SELECT work_id,scan_id FROM review_preparation_work ORDER BY work_id"
        ).fetchall()
        connection.execute("BEGIN IMMEDIATE")
        review_preparation.requeue_projection_work(
            connection, rows, library.now, PreparationTrigger.REVIEWER_CHANGED
        )
        # As a projection's retry leaves both: delayed, due, and shown so.
        connection.execute(
            "UPDATE review_preparation_work SET state='delayed',retry_not_before=?",
            (library.now,),
        )
        for work_id, _scan_id in rows:
            refresh_preparation_work(connection, work_id, library.now)
        connection.execute("COMMIT")
    finally:
        repository.close()
    library.now += 60
    repository = open_repository(library.database)
    try:
        action = repository.claim_review_pipeline_action(library.now)
        assert action is not None and action.stage == "projection"
    finally:
        repository.close()
    reopened = open_repository(library.database)
    try:
        assert sorted(
            reopened._connection.execute(
                "SELECT w.state,p.current_work_state "
                "FROM review_preparation_work w JOIN review_preparation_presentation p "
                "ON p.work_id=w.work_id"
            ).fetchall()
        ) == [("queued", "queued"), ("running", "running")]
    finally:
        reopened.close()


def _activate_asking_policy(
    repository: SQLiteMetadataReportRepository, at: int
) -> None:
    """Activate a changed policy over the ebooks library, as Policy does."""
    options = dict(DEFAULT_OPTIONS)
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    options["contributor_names"] = "canonical"
    profile = MetadataPolicyProfile.create("Ask for names", options, destinations)
    resolved = resolve_policy(profile, "ebooks")
    repository.create_metadata_policy_draft(profile.canonical_json)
    active, generation = repository._connection.execute(
        "SELECT active_policy_id,generation FROM metadata_policy_state"
    ).fetchone()
    repository.activate_metadata_policy(
        profile.policy_id,
        active,
        (("ebooks", resolved.resolved_id, resolved.canonical_json),),
        at,
        expected_active_generation=generation,
    )


def _restart(site: str, library: _Library) -> None:
    """Move the open run's complete work back to an earlier stage through
    one of the three places that do so with no trigger (#2445)."""
    live = library._live
    assert live is not None
    if site == "policy":
        _activate_asking_policy(live, library.now)
        return
    connection = live._connection
    connection.execute("BEGIN IMMEDIATE")
    try:
        item, report_id, case_id = connection.execute(
            "SELECT item_id,report_id,review_case_id "
            "FROM review_preparation_work WHERE state='complete'"
        ).fetchone()
        if site == "provider_retry":
            # The retry's successor is published over the same reading.
            live.stage_provider_retry_successor(
                report_id, library.reports[item], library.now
            )
        else:
            case = ReviewCase.from_json(
                connection.execute(
                    "SELECT document FROM review_cases WHERE review_case_id=?",
                    (case_id,),
                ).fetchone()[0]
            )
            # Admission retired the case while its shadow outcome was formed.
            connection.execute(
                "UPDATE current_review_case_lineages SET review_case_id=NULL,"
                "outcome='retired' WHERE review_case_id=?",
                (case_id,),
            )
            live._schedule_current_shadow_work(case, library.now)
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


@pytest.mark.parametrize("site", ["policy", "provider_retry", "shadow"])
def test_a_finished_work_restarted_while_a_run_prepares_keeps_the_store(
    library: _Library, tmp_path: Path, site: str
) -> None:
    """A Policy activation, a provider retry's successor, or a shadow outcome
    whose case went stale moves a work the open run has just completed back
    to an earlier stage. The run keeps the stage and outcome the work reached
    as its recovery high water, so a stop at that moment leaves a store the
    next start opens (#2445).

    Negative control: with `follow_requeued_works` dropped from the site, the
    copy is refused as "database is unavailable or incompatible"."""
    copy = tmp_path / "copy" / library.database.name
    copy.parent.mkdir(mode=0o700)
    calls = 0
    failures: list[BaseException] = []

    def during() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            # The first cover is being compared; wait for the second, when
            # the first book is complete under the open run.
            library.during = during
            return
        library.now += 60
        try:
            _restart(site, library)
        except BaseException as error:
            failures.append(error)
            raise
        _copied_store(library, copy)

    library.covers_fail = True
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.during = during
    library.read(saved=True)
    assert calls == 2
    assert failures == []
    assert copy.exists()
    open_repository(copy).close()
    # The live store opens again and goes on preparing. This fixture's
    # reports do not prepare under the asking policy, and a shadow work
    # whose case was retired by hand cannot be admitted again, so only the
    # provider retry's successor is followed to completion.
    library.covers_fail = False
    library.read()
    if site == "provider_retry":
        with sqlite3.connect(library.database) as connection:
            assert connection.execute(
                "SELECT state FROM review_preparation_work"
            ).fetchall() == [("complete",), ("complete",)]


def test_a_policy_retry_while_a_run_prepares_keeps_the_store(
    library: _Library, tmp_path: Path
) -> None:
    """Retrying a Policy activation's failed works restarts them under the
    run that is still open; the run keeps each work's recovery high water,
    so a stop then leaves a store the next start opens (#2445).

    Negative control: with `_follow_transition_works` dropped from
    `retry_metadata_policy_transition`, the copy is refused as "database is
    unavailable or incompatible"."""
    calls = 0

    def during() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            library.during = during
            return
        library.now += 60
        assert library._live is not None
        _activate_asking_policy(library._live, library.now)
        # A scan asked for now cannot list the library, so the run stays open
        # once the activation's works have failed.
        library._live.request_review_scan(
            "primary", "ebooks", "lib-1", PRODUCER, library.now
        )
        library.library_gone = True

    library.covers_fail = True
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.during = during
    library.read(saved=True)
    with sqlite3.connect(library.database) as connection:
        # This fixture's proposer ignores the active policy, so each of the
        # works was refused a proposal.
        assert connection.execute(
            "SELECT state FROM review_preparation_presentation WHERE row_id='run'"
        ).fetchone() in {("starting",), ("running",), ("blocked",)}
        (transition_id,) = connection.execute(
            "SELECT transition_id FROM metadata_policy_transitions "
            "ORDER BY generation DESC LIMIT 1"
        ).fetchone()
        assert connection.execute(
            "SELECT state FROM metadata_policy_transition_items WHERE transition_id=?",
            (transition_id,),
        ).fetchall() == [("failed",), ("failed",)]
    library.now += 60
    repository = open_repository(library.database)
    try:
        repository.retry_metadata_policy_transition(transition_id, library.now)
    finally:
        repository.close()
    copy = tmp_path / "copy" / library.database.name
    copy.parent.mkdir(mode=0o700)
    _copied_store(library, copy)
    open_repository(copy).close()


def _held(library: _Library) -> list[tuple[str, str, int, int]]:
    with sqlite3.connect(library.database) as connection:
        return connection.execute(
            "SELECT engine,reason,refusals,next_check_at FROM reviewer_service_holds"
        ).fetchall()


def _cover_failures(library: _Library) -> list[tuple[str, str | None]]:
    """Each current comparison's status and stored failure code, by case."""
    with sqlite3.connect(library.database) as connection:
        return connection.execute(
            "SELECT json_extract(c.document,'$.reviewer_status'),"
            "json_extract(c.document,'$.reviewer_failure.code') "
            "FROM current_cover_considerations pointer JOIN cover_considerations c "
            "ON c.consideration_id=pointer.consideration_id "
            "ORDER BY pointer.review_case_id"
        ).fetchall()


def _descriptions(library: _Library) -> list[tuple[str, str | None, str]]:
    """Each current case's description attempt: state, failure and model."""
    with sqlite3.connect(library.database) as connection:
        return connection.execute(
            "SELECT a.state,a.failure,a.model FROM current_description_advice p "
            "JOIN description_advice_attempts a ON a.attempt_id=p.attempt_id "
            "ORDER BY p.review_case_id"
        ).fetchall()


def test_a_reviewer_out_of_credit_is_asked_nothing_more_until_its_check_answers(
    library: _Library,
) -> None:
    """#2279 criteria 2 and 4: the first credit refusal pauses the service,
    so the other questions are never sent and the books still finish; no
    question is sent before the check is due, Scan now's included, and then
    only one, which reaches its projection unasked for by the owner; once the
    check is answered, each refused cover and description is asked once.

    Negative controls: with the pause gate (`_admit`) disabled, every
    question of the first read is sent and refused; without the projecting
    work among the check's candidates (`_PAUSED_ANSWERS_SQL`), the check is
    never asked."""
    for task in ("description_rewrite", "cover_observation"):
        library.save(api_key=KEY, model=_OTHER_MODEL, task=task)
    library.taken()
    library.refusal[0] = "quota_exhausted"
    library.read(saved=True)
    asked = library.taken()
    assert sum(asked.values()) == 1, asked
    with sqlite3.connect(library.database) as connection:
        assert connection.execute(
            "SELECT DISTINCT stage,state FROM review_preparation_work"
        ).fetchall() == [("complete", "complete")]
    failures = _cover_failures(library)
    assert {code for _status, code in failures} == {"quota_exhausted"}
    assert sorted(status for status, _code in failures).count("unavailable") >= 1
    assert {row[:2] for row in _descriptions(library)} == {("failed", "unavailable")}
    [(engine, reason, refusals, check_at)] = _held(library)
    assert (engine, reason, refusals) == ("openrouter", "quota_exhausted", 1)
    refused_at = check_at - _HOUR

    # Nothing is sent at the polls before the check is due.
    library.now = refused_at + _HOUR - 60
    library.read()
    assert sum(library.taken().values()) == 0
    # At the check, one cover question goes through, and is refused again.
    library.now = check_at
    library.read()
    assert library.taken() == {
        "description_rewrite": 0,
        "cover_observation": 1,
        "cover_taste_judge": 0,
    }
    [(_engine, _reason, refusals, check_at)] = _held(library)
    assert (refusals, check_at) == (2, library.now + 2 * _HOUR)
    # Scan now asks the refused questions again, but sends none before the
    # next check is due.
    library.now = check_at - 60
    library.read(scan_now=True)
    assert sum(library.taken().values()) == 0

    # Credit is back: the next check is answered, which ends the pause; the
    # refused questions are then asked once each.
    library.refusal[0] = None
    library.now = check_at
    library.read()
    assert _held(library) == []
    for _poll in range(2):
        library.now += 900
        library.read()
    asked = library.taken()
    assert asked["cover_observation"] == 2, asked
    assert asked["description_rewrite"] == 2, asked
    assert [row[2:] for row in library.comparisons()][0][:2] == (
        _OTHER_MODEL,
        "completed",
    )
    assert {row[2:4] for row in library.comparisons()} == {(_OTHER_MODEL, "completed")}
    assert {row[0] for row in _descriptions(library)} == {"succeeded"}
    library.now += 100 * _HOUR
    library.read()
    assert sum(library.taken().values()) == 0


def _pauses(library: _Library) -> tuple[dict[str, object], ...]:
    """The paused services the preparation answer carries, read through real
    reviewer access over the library's store."""
    repository = open_repository(library.database)
    try:
        return library.access(repository).paused_services()
    finally:
        repository.close()


@pytest.mark.parametrize("fault", ["unreachable", "dispatch_fails"])
def test_a_due_check_that_fails_before_it_is_sent_waits_for_its_own_pace(
    library: _Library, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """#2831: while the cover service is paused and its check is due, a
    cover question that fails before it is sent leaves the check untaken and
    is asked again by its own pace, 1, 2, 4, 8 and 16 hours on and then once
    a day, and the pages show that time. The other cover waits with it, so
    each step prepares one cover. Once the fault ends, that check is sent,
    ends the pause and both covers are answered.

    Negative control: with the oldest failed answer the check whatever came
    of it (main before #2831), one cover is prepared at every poll."""
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.refusal[0] = "quota_exhausted"
    library.read(saved=True)
    [(_engine, _reason, _refusals, check_at)] = _held(library)
    library.taken()
    prepared = _count_prepared(monkeypatch)
    setattr(library, fault, True)
    library.now = check_at
    library.read()
    assert len(prepared) == 1
    assert sorted(_compared(library)) == [2, 3]
    for step, hours in enumerate((1, 2, 4, 8, 16, 24, 24), start=4):
        prepared.clear()
        assert [pause["next_check_at"] for pause in _pauses(library)] == [
            library.now + hours * _HOUR
        ]
        library.read()
        library.now += hours * _HOUR - 60
        library.read()
        assert prepared == [], hours
        library.now += 60
        library.read()
        assert len(prepared) == 1, hours
        assert sorted(_compared(library)) == [2, step]
    assert [row[3] for row in _held(library)] == [check_at]
    assert library.asked() == 0

    setattr(library, fault, False)
    library.refusal[0] = None
    library.now += 24 * _HOUR
    library.read()
    assert library.asked() == 1
    assert _held(library) == []
    library.read()
    assert library.asked() == 1
    assert {row[3] for row in library.comparisons()} == {"completed"}


def test_a_paused_cover_service_shows_its_next_check_only_while_a_cover_waits(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2279: the cover service's next check is shown while a failed cover
    answer a projection will reach waits on it; once each case is kept, with
    nothing actionable, no cover drives the check and none is shown, so the
    owner is not told a retry is due that never comes.

    Negative control: with `paused_services` showing the cover service's
    next check whatever `cover_check_at` says, the kept library shows
    one."""
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.taken()
    library.refusal[0] = "quota_exhausted"
    library.read(saved=True)
    [(_engine, _reason, _refusals, check_at)] = _held(library)
    pause = {"service": "openrouter", "reason": "quota_exhausted"}
    assert _pauses(library) == ({**pause, "next_check_at": check_at},)
    for report in library.reports.values():
        _kept(monkeypatch, report.report_id)
    assert _pauses(library) == ({**pause, "next_check_at": None},)


def test_a_removed_librarys_cover_never_holds_the_check_of_a_listed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2279: a library removed from Settings keeps its works and failed
    covers in the store, and no discovery reaches them. While its cover is
    the oldest refused, the listed library's cover is still the check of its
    own discovery, so the pause ends without the owner once credit is back.

    Negative control: with the oldest answer of the whole store the check,
    ten daily reads send no question and the pause stays for good."""
    pipeline = reviewer_answer_volume.ReviewPreparationPipeline
    listed = [("primary", "ebooks", "lib-1", PRODUCER)]
    libraries = [*listed, ("primary", "old", "lib-0", PRODUCER)]

    def with_libraries(**kwargs: Any) -> Any:
        """The volume's pipeline, with its first book in the library `old`."""
        discover = kwargs["discover"]

        def discovered(*args: Any) -> Any:
            generation, fingerprint, entries = discover(*args)
            return (
                generation,
                fingerprint,
                tuple(
                    replace(entry, library="old", library_id="lib-0")
                    if entry.item_id == ITEMS[0]
                    else entry
                    for entry in entries
                ),
            )

        kwargs.update(libraries=tuple(libraries), discover=discovered)
        return pipeline(**kwargs)

    class _TwoLibraries(_Library):
        def _pipeline(self, repository: Any, supervisor: Any) -> Any:
            built = super()._pipeline(repository, supervisor)
            if len(libraries) == 2:
                built.request("primary", "old")
            return built

    monkeypatch.setattr(
        reviewer_answer_volume, "ReviewPreparationPipeline", with_libraries
    )
    library = prepared_volume(tmp_path, monkeypatch, _TwoLibraries)
    report = library.reports[ITEMS[0]]
    library.reports[ITEMS[0]] = MetadataReport.create(
        target=TargetFacts("primary", "old", ITEMS[0], report.target.fields),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=report.cover_sources,
    )
    monkeypatch.setattr(
        composition, "time", SimpleNamespace(time=lambda: float(library.now))
    )
    library.read()
    assert library.asked() == 2
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    library.taken()
    library.refusal[0] = "quota_exhausted"
    library.read(saved=True)
    assert len(_held(library)) == 1
    # The listed library's cover is refused again at the first check, so the
    # removed library's is the older of the two from then on.
    libraries[:] = listed
    library.now += _HOUR
    library.read()
    assert [refusals for _engine, _reason, refusals, _at in _held(library)] == [2]
    library.refusal[0] = None
    library.taken()
    library.now += 24 * _HOUR
    library.read()
    assert library.taken()["cover_observation"] == 1
    assert _held(library) == []
