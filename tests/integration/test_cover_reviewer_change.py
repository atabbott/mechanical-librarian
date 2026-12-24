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
from collections.abc import Callable
from dataclasses import dataclass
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
from mechanical_librarian.application import review_pipeline
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.application.review_application import (
    compose_review_application,
)
from mechanical_librarian.application.reviewer_access import (
    OpenRouterFactory,
    ReviewerAccessOperations,
)
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from mechanical_librarian.domain.proposal_set import ProposalSet, ProposalValueError
from tests.support.preparation_pipeline import _pipeline_configuration
from tests.support.reviewer_answer_volume import (
    ITEMS,
    KEY,
    _report,
    _Reviewer,
    _Volume,
    prepared_volume,
)

_OTHER_MODEL = "synthetic/other-reviewer"
_HOUR = 3600


class _HookedReviewer(_Reviewer):
    """The fake whose volume sees each cover request before it is answered."""

    answering: Callable[[], None] = staticmethod(lambda: None)

    def run(self, *args: Any) -> str:
        self.answering()
        return super().run(*args)


@dataclass
class _Library(_Volume):
    """A volume whose cover answers can be made to fail, or a reviewer save
    made while one is asked, read with the eager request a save makes."""

    covers_fail: bool = False
    # Whether the reviewer cannot be dispatched at all, as a fault that is
    # no reviewer access refusal leaves it: the comparison records no
    # access revision.
    dispatch_fails: bool = False
    # Whether the reviewer's service cannot be reached: reviewer access
    # refuses the dispatch and names the access revision it refused at.
    unreachable: bool = False
    during: Callable[[], None] | None = None
    # How many more cover requests each see a reviewer save to a new model
    # before they are answered.
    interrupts: int = 0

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

        def dispatched() -> Any:
            if self.dispatch_fails:
                raise RuntimeError("synthetic dispatch fault")
            return dispatch()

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
    the reviewer, or that holds no failed answer. One recorded without a
    live request that still holds a failure, as a failure copied to a new
    Book matching level is, keeps the mark for the next projection.

    Negative control: with the mark cleared by every comparison, the copied
    failure ends the owner's request."""
    _failed_twice(library)
    record = SQLiteCoverConsiderationRepository.record_cover_consideration

    def copied(self: Any, *args: Any, **kwargs: Any) -> Any:
        kwargs["reviewer_asked"] = False
        return record(self, *args, **kwargs)

    monkeypatch.setattr(
        SQLiteCoverConsiderationRepository, "record_cover_consideration", copied
    )
    library.read(scan_now=True)
    assert _compared(library) == [3, 3]
    with sqlite3.connect(library.database) as connection:
        marks = connection.execute(
            "SELECT cover_reask FROM review_preparation_work ORDER BY work_id"
        ).fetchall()
    assert marks == [(1,), (1,)]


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


def test_a_reviewer_that_cannot_be_dispatched_adds_no_comparison(
    library: _Library,
) -> None:
    """A3 bound: a reviewer that cannot be dispatched, by a fault that is no
    reviewer access refusal, gives an answer with no access revision under
    another replay reference than the live one. The fence refuses it, so
    no comparison is stored, none is added at later polls and no request
    is made."""
    library.dispatch_fails = True
    library.save(api_key=KEY, model=_OTHER_MODEL, task="cover_observation")
    assert library.read(saved=True) == 2
    for _poll in range(3):
        library.now += 900
        library.read()
        assert [row[2:] for row in library.comparisons()] == [
            ("synthetic/reviewer", "completed", 1),
            ("synthetic/reviewer", "completed", 1),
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
    finally:
        supervisor.stop()
        recovery.close()
        repository.close()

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


def test_a_paused_cover_service_shows_its_next_check_only_while_a_cover_waits(
    library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2279: the cover service's next check is shown while a failed cover
    answer a projection will reach waits on it; once each case is kept, with
    nothing actionable, no cover drives the check and none is shown, so the
    owner is not told a retry is due that never comes.

    Negative control: with `paused_services` showing the cover service's
    next check whatever `cover_check_waits` says, the kept library shows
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
