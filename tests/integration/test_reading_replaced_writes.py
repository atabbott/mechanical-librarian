"""No change Automatic decided on an earlier reading of a work is sent once a
newer report is the work's current one (#2325).

Preparation stores a work's new report as its current report before it admits
that report's case. Until it does, or for as long as a failed preparation is
not tried again, the earlier case is still the work's current case and its
package still names it. A change Automatic decided on that case waits there:
it was decided from evidence the newer reading replaced. Admission ends the
wait, and so does the earlier report becoming current again.

The stage matrix uses the works and writer of `test_link_change_writes.py`,
with the newer report published as preparation's extraction publishes it: with
a receipt, so the package keeps naming the earlier case. The last tests drive
the real preparation pipeline of `tests/support/prepared_library.py` one
action at a time.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.application.field_effects import GuardedApplicationError
from mechanical_librarian.domain.field_effect import (
    FIELD_EFFECT_RETRY_ROUNDS,
    FieldEffectPlan,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from tests.integration.test_link_change_writes import (
    STAGES,
    _reach,
    _stopped,
    _Work,
    _work,
)
from tests.integration.test_owner_field_record import _writes
from tests.support.author_evidence import author_report
from tests.support.owner_links import WORK_LINK
from tests.support.owner_values import rewritten
from tests.support.prepared_library import (
    PRODUCER,
    Library,
    applier,
    current_proposal,
    planned,
    prepared,
)

AUTOMATIC = ("automatic_authors", "automatic_cover", "automatic_description")
OWNER = ("owner_authors", "owner_cover")


def _newer(report: MetadataReport) -> MetadataReport:
    """The work as a later reading finds it: another title in the library."""
    newer = rewritten(report, title="Another title")
    assert newer.report_id != report.report_id
    return newer


def _publish(work: _Work, report: MetadataReport, replaces: MetadataReport) -> None:
    """Make `report` the work's current report as preparation's extraction
    does: its receipt runs in the publication, so the package is not reset
    and the work's case stays where it was until admission."""
    work.repository.publish(report, lambda: True, replaces.report_id, lambda *_: None)
    connection = work.repository._connection
    assert connection.execute(
        "SELECT report_id FROM current_metadata_report_lineages"
    ).fetchall() == [(report.report_id,)]
    assert connection.execute(
        "SELECT review_case_id FROM current_review_case_lineages"
    ).fetchall() == [(work.review_case_id,)]
    assert connection.execute(
        "SELECT review_case_id FROM current_review_packages"
    ).fetchall() == [(work.review_case_id,)]


@pytest.mark.parametrize("stage", STAGES)
@pytest.mark.parametrize("kind", AUTOMATIC)
def test_an_automatic_change_waits_while_a_newer_report_is_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, stage: str
) -> None:
    """Nothing Automatic decided on the earlier reading is written while a
    newer report is current: the change stays waiting, and it is written once
    if the earlier report is current again, as a scheduled search that keeps
    it leaves it. One already claimed closes unsent.

    Negative control (main at 0b1290a): every authors and cover case is
    written under the newer report, and a description stops, to be tried
    again within a day, where it now waits."""
    with _work(tmp_path, monkeypatch, kind) as work:
        newer = _newer(work.report)
        _reach(work, monkeypatch, stage, lambda: _publish(work, newer, work.report))
        work.run()
        assert work.library.writes == []
        if stage == "claimed":
            assert work.effects() == [("stale", "authority")]
            return
        waiting = work.effects()
        if (kind, stage) == ("automatic_description", "unplanned"):
            # Advice bound to a replaced report is not planned at all.
            assert waiting == []
        else:
            assert waiting == [
                ("retryable", "not_applied")
                if stage in {"sent", "retryable"}
                else ("planned", None)
            ]
            (plan_id,) = (
                row[0]
                for row in work.repository._connection.execute(
                    "SELECT plan_id FROM field_effects"
                )
            )
            assert work.repository.field_effect_deferred(plan_id)
            assert work.repository.next_field_effect_plan_id(None) is None
            with pytest.raises(GuardedApplicationError) as refused:
                work.service.apply(plan_id)
            assert refused.value.code == "deferred"
            assert work.effects() == waiting
            # Activity says why it waits (#2346).
            assert work.notes() == {"waiting_for_preparation"}
            assert work.awaiting_preparation() == 1
        _publish(work, work.report, newer)
        assert work.notes() <= {None}
        assert work.awaiting_preparation() == 0
        work.run()
        assert work.effects() == [("verified", None)]
        assert len(work.library.writes) == 1


@pytest.mark.parametrize("stage", ("unplanned", "planned"))
@pytest.mark.parametrize("kind", OWNER)
def test_an_owner_choice_does_not_wait_on_a_newer_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, stage: str
) -> None:
    """The wait is Automatic's alone: a change the owner chose on the work's
    current case is written as before."""
    with _work(tmp_path, monkeypatch, kind) as work:
        newer = _newer(work.report)
        _reach(work, monkeypatch, stage, lambda: _publish(work, newer, work.report))
        assert work.notes() <= {None}
        work.run()
        assert work.effects() == [("verified", None)]
        assert len(work.library.writes) == 1


def _retrying(work: _Work) -> object:
    return work.repository.field_effect_activity_summary()["retry_waiting"]


def test_a_stopped_change_says_it_waits_for_preparation_until_it_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that stopped is not tried again while it waits this way, so
    its row says what it waits for, not that it is tried within a day, and
    the count of writes tried again leaves it out (#2346). A changed book
    link still says so first, and a write that waits for the owner's Try
    again still says that."""
    with _work(tmp_path, monkeypatch, "automatic_authors") as work:
        repository = work.repository
        assert work.application.schedule() == 1
        (plan_id,) = repository._connection.execute(
            "SELECT plan_id FROM field_effects"
        ).fetchone()
        repository.transition_field_effect(
            plan_id, "planned", "stale", work.clock(), "retry_exhausted"
        )
        assert _stopped(work) == ("stale", 1, {"retry_waiting"})
        assert _retrying(work) == 1

        newer = _newer(work.report)
        _publish(work, newer, work.report)
        assert _stopped(work) == ("stale", 1, {"waiting_for_preparation"})
        assert _retrying(work) == 0
        assert work.awaiting_preparation() == 1

        work.link(WORK_LINK)
        assert _stopped(work) == ("stale", 1, {"waiting_for_link"})
        work.link(None)

        _publish(work, work.report, newer)
        for _ in range(FIELD_EFFECT_RETRY_ROUNDS - 1):
            work.clock.value += 2 * 86_400
            assert repository.revive_due_field_effect_retries(work.clock()) == 1
            repository.transition_field_effect(
                plan_id, "retryable", "stale", work.clock(), "retry_exhausted"
            )
        _publish(work, newer, work.report)
        assert _stopped(work) == (
            "stale",
            FIELD_EFFECT_RETRY_ROUNDS,
            {"retry_stopped"},
        )
        # It waits for the owner's Try again first.
        assert work.awaiting_preparation() == 0


@pytest.mark.parametrize("stopped", (False, True), ids=("unsent", "stopped"))
@pytest.mark.parametrize(
    ("in_settings", "waiting"),
    ((True, 1), (False, 0)),
    ids=("library_in_settings", "library_removed"),
)
def test_only_a_library_in_settings_counts_as_waiting_for_preparation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    in_settings: bool,
    waiting: int,
    stopped: bool,
) -> None:
    """Resuming preparation reads no library removed from Settings, so a
    change in one does not wait for it (#2260)."""
    with _work(tmp_path, monkeypatch, "automatic_authors") as work:
        assert work.application.schedule() == 1
        if stopped:
            (plan_id,) = work.repository._connection.execute(
                "SELECT plan_id FROM field_effects"
            ).fetchone()
            work.repository.transition_field_effect(
                plan_id, "planned", "stale", work.clock(), "retry_exhausted"
            )
        _publish(work, _newer(work.report), work.report)
        target = work.report.target
        summary = work.repository.field_effect_activity_summary(
            configured=((target.connection, target.library),) if in_settings else ()
        )
        assert summary["awaiting_preparation"] == waiting


def test_a_change_held_while_automatic_is_off_keeps_saying_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing is written until the owner turns Automatic on again, whatever
    the work waits for, so that note stays (#2346)."""
    with _work(tmp_path, monkeypatch, "automatic_authors") as work:
        assert work.application.schedule() == 1
        _publish(work, _newer(work.report), work.report)
        assert work.notes() == {"waiting_for_preparation"}
        assert work.awaiting_preparation() == 1
        with work.repository._connection as connection:
            connection.execute("UPDATE metadata_policy_state SET posture='review'")
        assert work.notes() == {"held_back"}
        # Preparing the work again would not move it.
        assert work.awaiting_preparation() == 0


def test_admitting_the_newer_report_ends_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the newer report's case is admitted, the waiting change closes
    unsent, and only what Automatic decides on the new case is written."""
    with _work(tmp_path, monkeypatch, "automatic_authors") as work:
        repository = work.repository
        assert work.application.schedule() == 1
        newer = _newer(work.report)
        _publish(work, newer, work.report)
        work.run()
        assert (work.effects(), work.library.writes) == ([("planned", None)], [])

        proposal = current_proposal(repository, newer)
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        assert case_id != work.review_case_id
        repository.persist_shadow_outcome(case_id, 20)
        work.application.case_changed(case_id)
        work.application._run_until_idle()

        (closed, *after) = work.effects()
        assert closed in {
            ("stale", "authority"),
            ("superseded", "authority_superseded"),
        }
        assert after == [("verified", None)]
        (written,) = work.library.writes
        assert repository._connection.execute(
            "SELECT review_case_id FROM automatic_decisions WHERE decision_id=?",
            (written,),
        ).fetchone() == (case_id,)


def _stage(library: Library) -> tuple[str, str]:
    stage, state = library.root._connection.execute(
        "SELECT stage,state FROM review_preparation_work"
    ).fetchone()
    return str(stage), str(state)


def _read_until_published(library: Library, tmp_path: Path, at: int) -> str:
    """Read the work again, its sources now naming other authors, and stop
    preparation where its extraction has published the new report and the
    proposal step is next. Returns the new report."""
    held = library.held
    assert held is not None
    held.providers = author_report(tmp_path / "other", "long").providers
    held.revision = at
    library.root.request_review_scan("primary", "ebooks", "lib-1", PRODUCER, at)
    library.now[0] = at + 1
    for _ in range(16):
        assert library.pipeline.run_next(1)
        if _stage(library) == ("proposal", "queued"):
            break
    else:
        pytest.fail("the new report never reached the proposal step")
    (report_id,) = library.root._connection.execute(
        "SELECT report_id FROM current_metadata_report_lineages"
    ).fetchone()
    return str(report_id)


@pytest.mark.parametrize("planned_first", [True, False], ids=["planned", "unplanned"])
@pytest.mark.parametrize("proposal", ["runs", "fails"])
def test_preparation_holds_the_earlier_readings_automatic_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    proposal: str,
    planned_first: bool,
) -> None:
    """The real pipeline: between its extraction's publication and its
    admission the earlier case is still current, and the writer's own cycle
    sends nothing Automatic decided on it. A proposal step that fails leaves
    the change waiting, and the admission that follows closes it unsent.

    Negative control (main at 0b1290a): the writer's cycle sends the earlier
    reading's authors under the new report."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        root = library.root
        decision = library.automatic()
        earlier_case = library.case_id()
        (earlier_report,) = root._connection.execute(
            "SELECT report_id FROM current_metadata_report_lineages"
        ).fetchone()
        root.grant_field_effect_consents("primary", ("ebooks",), ("authors",), 11)
        scheduler, _, target = applier(library, tmp_path)
        writes = _writes(target)
        read = target.read

        def held_as_planned(plan: FieldEffectPlan) -> Any:
            # The library holds each field as its plan read it.
            if target._key(plan) not in target._values:
                target.seed(plan)
            return read(plan)

        monkeypatch.setattr(target, "read", held_as_planned)
        library.now[0] = 12
        if planned_first:
            assert scheduler.schedule() == 1

        newer_report = _read_until_published(library, tmp_path, 20)
        assert newer_report != earlier_report
        assert library.case_id() == earlier_case

        def cycle() -> None:
            scheduler.wake()
            for _ in range(40):
                if not scheduler.run_cycle():
                    return
            pytest.fail("the writer did not come to rest")

        cycle()
        waiting = planned(library)[decision.decision_id]
        assert (waiting.state, writes) == ("planned", [])
        assert not root.field_effect_authority_is_current(waiting.plan.authority)

        if proposal == "fails":

            def fails(*_: object) -> str:
                raise RuntimeError("synthetic proposal failure")

            with monkeypatch.context() as patch:
                patch.setattr(library.pipeline, "_propose", fails)
                while library.pipeline.run_next(1):
                    pass
            assert _stage(library) == ("proposal", "failed")
            assert library.case_id() == earlier_case
            cycle()
            assert (planned(library)[decision.decision_id].state, writes) == (
                "planned",
                [],
            )
            # The item changes again, so the next scan reads it afresh.
            assert library.held is not None
            library.held.revision = 30
            root.request_review_scan("primary", "ebooks", "lib-1", PRODUCER, 30)
            library.now[0] = 31

        library.drain()
        assert library.case_id() != earlier_case
        cycle()
        closed = planned(library)[decision.decision_id]
        assert (closed.state, closed.failure) in {
            ("stale", "authority"),
            ("superseded", "authority_superseded"),
        }
        assert decision.decision_id not in writes
