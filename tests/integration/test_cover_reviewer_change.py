"""Covers are compared again after the cover reviewer changes or recovers,
with no Policy change (#2289).

Two synthetic works go through the real composed preparation with an
OpenRouter fake answering every reviewer task, as in
`test_reviewer_answer_reuse`. A reviewer save is made through the real
reviewer access, and the eager request a committed save makes
(`ReviewApplication._reviewer_changed`, tested in `test_review_application`)
is made through the real supervisor; the next scan's discovery is the
backstop. Each read counts the reviewer's cover requests and the comparisons
stored.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence import review_preparation
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.reviewer_access import (
    OpenRouterFactory,
    ReviewerAccessOperations,
)
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from mechanical_librarian.domain.proposal_set import ProposalSet
from tests.integration.test_reviewer_answer_reuse import (
    KEY,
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
    during: Callable[[], None] | None = None

    def access(
        self, repository: SQLiteMetadataReportRepository
    ) -> ReviewerAccessOperations:
        def client(_key: str, model: str) -> _Reviewer:
            reviewer = _HookedReviewer(model, self.counts)
            reviewer.answering = self._answering
            return reviewer

        return ReviewerAccessOperations(
            repository.reviewer_access_store(),
            openrouter_factory=cast("OpenRouterFactory", client),
        )

    def _answering(self) -> None:
        if self.during is not None:
            during, self.during = self.during, None
            during()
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
                "tuple[str, int | None]",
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
