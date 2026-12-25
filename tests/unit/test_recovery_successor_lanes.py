"""A recovery successor finishes while the other preparation lane is busy.

Recovery runs on lane 0 while lane 1 keeps preparing (the supervisor's
``_run``). A successor the provider answered must not be reported as an
incomplete package because lane 1 happened to hold the claim gate, or had
already claimed the staged work, at the moment lane 0 wanted it. Lane 1
finishes that work in both cases, so the answer was good and the package
completes; only the recovery job's record was wrong.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from types import TracebackType

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application import review_pipeline
from mechanical_librarian.application.metadata_report import CurrentnessError
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    ReviewPipelineDraining,
    ReviewPreparationPipeline,
    ReviewSuccessorAwaitingDiscovery,
    ReviewSuccessorAwaitingTarget,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.preparation_pipeline import PRODUCER, entry
from tests.support.review_cases import _report


class _GateHeldOnce:
    """A claim gate another lane holds for one nonblocking acquisition.

    Lane 1 holds the real gate while it claims, and a stage advance on lane 0
    takes it only without blocking, so that acquisition fails exactly as this
    one does when ``refuse`` is armed.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.refuse = False
        self.refused = 0

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if not blocking and self.refuse:
            self.refuse = False
            self.refused += 1
            return False
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(
        self,
        _type: type[BaseException] | None,
        _value: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        self.release()


@pytest.fixture
def staged(tmp_path: Path) -> Iterator[_Staged]:
    value = _Staged(tmp_path / "reports.sqlite3")
    try:
        yield value
    finally:
        value.owner.close()


class _Staged:
    """One prepared predecessor and its staged, unfinished retry successor."""

    def __init__(
        self, reports_path: Path, *, rescan_first: bool = False, stage: bool = True
    ) -> None:
        self.reports_path = reports_path
        self.predecessor = _report(
            title="Visible predecessor", content_digest="a", file_identity="b"
        )
        self.successor = _report(
            title="Recovered successor", content_digest="a", file_identity="b"
        )
        self.proposals: list[str] = []
        self.on_propose: list[Callable[[], None]] = []
        self.on_providers: list[Callable[[], None]] = []
        # Every lane opens its own connection under the one binding the
        # process holds, as the composition's repository factory does.
        self.owner = open_repository(reports_path)
        self.owner.enter_shadow_preview(1, ())
        initial = self.pipeline_for(self.predecessor, 20)
        initial.request("primary", "ebooks")
        for _ in range(5):
            assert initial.run_next(1)
        if rescan_first:
            # The first scan finishes, and a rescan is requested and not yet
            # discovered when the retry's answer is published, so the staged
            # work joins that scan.
            while initial.run_next(1):
                pass
            self.pipeline_for(self.predecessor, 25).request("primary", "ebooks")
        if stage:
            self.stage()

    def stage(self) -> None:
        """Publish the provider's answer and stage its successor."""
        repository = self.open()
        try:
            package = repository.current_review_package("primary", "ebooks", "item-1")
            assert package is not None
            repository.publish(
                self.successor,
                lambda: True,
                self.predecessor.report_id,
                after_publication=lambda bound, report: (
                    bound.stage_provider_retry_successor(
                        self.predecessor.report_id, report, 30
                    )
                ),
                expected_package=package,
            )
        finally:
            repository.close()

    def pipeline_for(
        self, report: MetadataReport, now: int, producer: str = PRODUCER
    ) -> ReviewPreparationPipeline:
        proposal = evaluate_report(report)

        def extract(bound, action: PipelineAction, claim_next: bool):
            bound.publish(
                report,
                lambda: True,
                after_publication=lambda current, published: (
                    current.complete_review_extraction_publication(
                        action, published.report_id, now, 0, None, claim_next, None
                    )
                ),
            )
            return report.report_id, True

        def propose(bound, _: str) -> str:
            self.proposals.append(report.report_id)
            for hook in self.on_propose:
                hook()
            bound.publish_proposal(proposal)
            return proposal.proposal_set_id

        def providers(_bound, report_id: str) -> tuple[()]:
            if report_id == self.successor.report_id:
                for hook in self.on_providers:
                    hook()
            return ()

        def admit(bound, _: str) -> tuple[str, str | None]:
            value = json.loads(bound.admit_review_case(proposal))
            return value["status"], value.get("review_case_id")

        def project(bound, action: PipelineAction) -> str:
            outcome = bound.persist_shadow_outcome(
                action.review_case_id or "", now, staged_action=action
            )
            return "stale" if outcome == "stale" else "complete"

        return ReviewPreparationPipeline(
            repository_factory=self.open,
            libraries=(("primary", "ebooks", "lib-1", producer),),
            discover=lambda *_: (
                1,
                report.file.content_digest,
                (replace(entry("item-1", report.file.identity), library="ebooks"),),
            ),
            extract=extract,
            providers=providers,
            propose=propose,
            admit=admit,
            project=project,
            clock=lambda: now,
        )

    def open(self) -> SQLiteMetadataReportRepository:
        return open_repository(
            self.reports_path, create=False, authority=self.owner.authority
        )

    def package_is_successor(self) -> bool:
        repository = self.open()
        try:
            current = repository.current_review_package("primary", "ebooks", "item-1")
            return current is not None and current[1] == self.successor.report_id
        finally:
            repository.close()


def test_successor_finishes_when_another_lane_holds_the_gate_at_an_advance(
    staged: _Staged,
) -> None:
    recovery = staged.pipeline_for(staged.successor, 30)
    gate = _GateHeldOnce()
    recovery._claim_lock = gate  # type: ignore[assignment]
    # Lane 1 is claiming when lane 0's proposal stage advances.
    staged.on_propose.append(lambda: setattr(gate, "refuse", True))

    assert recovery.run_recovery_successor(staged.successor.report_id)

    assert gate.refused == 1
    assert staged.proposals.count(staged.successor.report_id) == 1
    assert staged.package_is_successor()
    assert not recovery.owned_claims


@pytest.mark.parametrize(
    ("draining", "renewal_seconds"),
    [(False, 0.0), (False, 3600.0), (True, 0.0)],
    ids=("finishes", "finishes-between-renewals", "draining"),
)
def test_successor_waits_for_the_lane_that_claimed_it_first(
    staged: _Staged,
    draining: bool,
    renewal_seconds: float,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        review_pipeline, "_SUCCESSOR_HANDOVER_HEARTBEAT_SECONDS", renewal_seconds
    )
    pipeline = staged.pipeline_for(staged.successor, 30)
    waiting = threading.Event()
    results: list[bool | BaseException] = []
    beats: list[None] = []
    beats_at_waits: list[int] = []

    def handover_wait() -> None:
        beats_at_waits.append(len(beats))
        if draining:
            # The service starts stopping while lane 1 still owns the work.
            pipeline.begin_drain()
        if draining or len(beats_at_waits) > 1:
            # Lane 1 goes on only once lane 0 has waited twice.
            waiting.set()
        time.sleep(0.01)

    pipeline._handover_wait = handover_wait

    def recover() -> None:
        try:
            results.append(
                pipeline.run_recovery_successor(
                    staged.successor.report_id, lambda: beats.append(None)
                )
            )
        except BaseException as error:  # noqa: BLE001 - reported below
            results.append(error)

    recovery_lane = threading.Thread(target=recover)
    gave_up_while_owned: list[bool] = []

    def lane_zero_arrives() -> None:
        # Lane 1 already owns the staged work's provider stage, which holds
        # no write transaction, when lane 0 asks for it; lane 1 then
        # finishes it.
        recovery_lane.start()
        while not waiting.wait(0.01) and recovery_lane.is_alive():
            pass
        if draining:
            # Lane 1 keeps the work until lane 0 has given up its wait.
            recovery_lane.join(5)
            gave_up_while_owned.append(not recovery_lane.is_alive())

    staged.on_providers.append(lane_zero_arrives)

    # Lane 1: the ordinary claim takes the staged work first.
    while pipeline.run_next(1):
        pass
    recovery_lane.join(10)

    assert not recovery_lane.is_alive()
    assert not pipeline.owned_claims
    if draining:
        # Lane 0 holds its member; lane 1 stopped after the provider stage.
        assert gave_up_while_owned == [True]
        assert len(results) == 1 and type(results[0]) is ReviewPipelineDraining
        assert not staged.package_is_successor()
        restarted = staged.pipeline_for(staged.successor, 30)
        assert restarted.run_recovery_successor(staged.successor.report_id)
    else:
        assert results == [True]
        # The member's lease is renewed while lane 0 waits, and no more often
        # than the renewal interval.
        assert len(beats_at_waits) >= 2
        if renewal_seconds:
            assert beats_at_waits[1] == beats_at_waits[0]
        else:
            assert beats_at_waits[1] > beats_at_waits[0]
    assert staged.proposals.count(staged.successor.report_id) == 1
    assert staged.package_is_successor()


def test_successor_stops_waiting_after_the_handover_wait(
    staged: _Staged, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(review_pipeline, "_SUCCESSOR_HANDOVER_SECONDS", 0.2)
    pipeline = staged.pipeline_for(staged.successor, 30)
    pipeline._handover_wait = lambda: time.sleep(0.01)
    results: list[bool | BaseException] = []

    def recover() -> None:
        try:
            results.append(pipeline.run_recovery_successor(staged.successor.report_id))
        except BaseException as error:  # noqa: BLE001 - reported below
            results.append(error)

    recovery_lane = threading.Thread(target=recover)

    def lane_one_keeps_the_work() -> None:
        # Lane 1 owns the provider stage until lane 0 has stopped waiting.
        recovery_lane.start()
        recovery_lane.join(10)

    staged.on_providers.append(lane_one_keeps_the_work)
    while pipeline.run_next(1):
        pass

    assert not recovery_lane.is_alive()
    assert results == [False]
    assert not pipeline.owned_claims
    # Lane 1 still finished the work it owned.
    assert staged.proposals.count(staged.successor.report_id) == 1
    assert staged.package_is_successor()


def test_draining_holds_the_successor_for_after_restart(staged: _Staged) -> None:
    recovery = staged.pipeline_for(staged.successor, 30)
    recovery.begin_drain()

    with pytest.raises(ReviewPipelineDraining):
        recovery.run_recovery_successor(staged.successor.report_id)

    assert staged.proposals.count(staged.successor.report_id) == 0
    restarted = staged.pipeline_for(staged.successor, 30)
    assert restarted.run_recovery_successor(staged.successor.report_id)
    assert staged.package_is_successor()


def test_successor_claims_again_when_the_other_lane_lets_it_go_mid_look(
    staged: _Staged, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lane 1 owns the work at lane 0's claim and releases it just after."""
    pipeline = staged.pipeline_for(staged.successor, 30)
    at_gate, lane1_owns, lane0_read, lane1_released = (
        threading.Event() for _ in range(4)
    )
    results: list[bool | BaseException] = []
    lane0: list[int] = []
    real = pipeline._claim_lock

    class Gate:
        def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
            if lane0 and threading.get_ident() == lane0[0] and not at_gate.is_set():
                # Lane 0 passed its ownership look and now waits for the gate.
                at_gate.set()
                assert lane1_owns.wait(10)
            return real.acquire(blocking, timeout)

        def release(self) -> None:
            real.release()

        def __enter__(self) -> bool:
            return self.acquire()

        def __exit__(self, *_args: object) -> None:
            self.release()

    pipeline._claim_lock = Gate()  # type: ignore[assignment]
    original = SQLiteMetadataReportRepository.provider_retry_complete

    def complete(self: SQLiteMetadataReportRepository, report_id: str) -> bool:
        if lane0 and threading.get_ident() == lane0[0] and not lane0_read.is_set():
            # Lane 0's claim found the work running in lane 1.
            lane0_read.set()
            assert lane1_released.wait(10)
        return original(self, report_id)

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "provider_retry_complete", complete
    )

    def recover() -> None:
        lane0.append(threading.get_ident())
        try:
            results.append(pipeline.run_recovery_successor(staged.successor.report_id))
        except BaseException as error:  # noqa: BLE001 - reported below
            results.append(error)

    def in_provider() -> None:
        lane1_owns.set()
        assert lane0_read.wait(10)

    staged.on_providers.append(in_provider)
    recovery_lane = threading.Thread(target=recover)
    recovery_lane.start()
    assert at_gate.wait(10)
    # Lane 1 runs the provider stage alone and claims nothing after it.
    assert pipeline.run_next(1)
    assert not pipeline.owned_claims
    lane1_released.set()
    recovery_lane.join(10)

    assert not recovery_lane.is_alive()
    assert results == [True]
    assert staged.package_is_successor()


def test_successor_is_held_while_the_scan_it_joined_is_discovered(
    tmp_path: Path,
) -> None:
    staged = _Staged(tmp_path / "reports.sqlite3", rescan_first=True)
    try:
        recovery = staged.pipeline_for(staged.successor, 30)

        # The rescan's discovery has not run, so the staged work cannot be
        # claimed yet; that is a hold, not a failed retry.
        with pytest.raises(ReviewSuccessorAwaitingDiscovery):
            recovery.run_recovery_successor(staged.successor.report_id)
        assert not recovery.owned_claims
        assert not staged.package_is_successor()

        # Lane 1 discovers the rescan; the next attempt finishes the work.
        lane_one = staged.pipeline_for(staged.successor, 30)
        while lane_one.run_next(1):
            pass
        later = staged.pipeline_for(staged.successor, 30)
        assert later.run_recovery_successor(staged.successor.report_id)
        assert staged.proposals.count(staged.successor.report_id) == 1
        assert staged.package_is_successor()
    finally:
        staged.owner.close()


@pytest.mark.parametrize("paused", ("before", "during"))
def test_successor_is_held_while_its_target_connection_is_paused(
    staged: _Staged, paused: str
) -> None:
    # The provider answered and the staged work is only waiting for the
    # library server, so a pause is a hold, not a failed retry (#2336).
    recovery = staged.pipeline_for(staged.successor, 30)
    if paused == "before":
        recovery.hold_connection("primary", "unavailable")
    else:
        # The pause lands after the provider stage and before the next one.
        staged.on_providers.append(
            lambda: recovery.hold_connection("primary", "unavailable")
        )

    with pytest.raises(ReviewSuccessorAwaitingTarget):
        recovery.run_recovery_successor(staged.successor.report_id)
    assert not recovery.owned_claims
    assert staged.successor.report_id not in staged.proposals
    assert not staged.package_is_successor()

    # The connection answers again: a later attempt finishes the staged work.
    staged.on_providers.clear()
    repository = staged.open()
    try:
        condition = repository.begin_target_connection_check("primary", 31)
        assert condition is not None
        assert repository.finish_target_connection_check(
            "primary", condition.epoch, None, 32
        )
    finally:
        repository.close()
    later = staged.pipeline_for(staged.successor, 33)
    assert later.run_recovery_successor(staged.successor.report_id)
    assert staged.proposals.count(staged.successor.report_id) == 1
    assert staged.package_is_successor()


def test_a_successor_is_refused_as_stale_once_its_work_is_prepared_again(
    tmp_path: Path,
) -> None:
    # A rescan takes the work back for reading while the provider answers. The
    # current report and package have not moved yet, so only the staging sees
    # it: a source that moved on, not an invalid one (#2316).
    staged = _Staged(tmp_path / "reports.sqlite3", stage=False)
    try:
        first = staged.pipeline_for(staged.predecessor, 22)
        while first.run_next(1):
            pass
        # A new producer reads every work again, this unchanged one included.
        rescan = staged.pipeline_for(staged.predecessor, 25, "e" * 64)
        rescan.request("primary", "ebooks")
        assert rescan.run_next(1)
        with pytest.raises(CurrentnessError):
            staged.stage()
        # Nothing was published, and the rescan prepares the work as usual.
        while rescan.run_next(1):
            pass
        assert not staged.package_is_successor()
    finally:
        staged.owner.close()
