"""The question check where the projection runs it, and its retry (ADR-0108,
"The question check"; #2040 packets 3 and 4).

Each proof publishes a work through the real store, answers a field, then
publishes a later case of the same work, and reads the `carry_outcomes` row,
the carried decision and the record the check left. Every proof ends by
recomputing the record from the ledger (`assert_record_recomputes`).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mechanical_librarian.domain import audiobook_decision_qualification
from mechanical_librarian.domain.human_decision import (
    HumanDecision,
    HumanDecisionError,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
)
from tests.support.audiobook_reports import admitted_audiobook_report
from tests.support.automatic_title import SOURCES
from tests.support.automatic_title import activate_policy as _activate
from tests.support.automatic_title import automatic_decisions as _automatic
from tests.support.automatic_title import case_field as _field
from tests.support.automatic_title import title_profile as _profile
from tests.support.automatic_title import title_store as _store
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.genre_reports import genre_report
from tests.support.owner_field_record import (
    assert_record_recomputes,
    request_resume,
)
from tests.support.owner_field_writes import _read_back
from tests.support.owner_values import OwnerStore, rewritten
from tests.support.prepared_library import accept, prepared
from tests.support.question_outcomes import _outcomes, _publisher_changed, _record
from tests.support.review_web_doubles import review_web_context


def _carried(store: OwnerStore, decision_id: str) -> HumanDecision:
    (document,) = store.repository._connection.execute(
        "SELECT document FROM human_decisions WHERE decision_id=?", (decision_id,)
    ).fetchone()
    return HumanDecision.from_json(document)


def _review_store(tmp_path: Path, report: MetadataReport) -> OwnerStore:
    """A store in the Review posture, which no current writer sets but the
    projection still reads, so it is set here behind the store: the
    projection returns inactive after its guard."""
    store = OwnerStore(tmp_path, None)
    store.resolved = resolve_policy(
        MetadataPolicyProfile.builtin(), report.target.library
    )
    store.repository._connection.execute(
        "UPDATE metadata_policy_state SET posture='review'"
    )
    store.repository._connection.commit()
    return store


@pytest.mark.parametrize(
    "posture",
    ("automatic", "preview", "review"),
    ids=("automatic", "preview", "review"),
)
def test_the_same_question_carries_the_answer_on_every_projection_path(
    tmp_path: Path, posture: str
) -> None:
    """T4: a keep given on X is carried `settled` to the later case Y that
    asks the same title question, from Automatic (after the automatic
    block), Preview and the Review posture's early return. The carried row
    names its root, the record takes it with Y's case and episode and
    restores the root, the audit event is `human_decision_carried`, and a
    requeued projection of Y writes nothing more."""
    if posture == "review":
        report = isbn_title_report()
        store = _review_store(tmp_path, report)
        store.publish(report)
    else:
        store, report, _ = _store(tmp_path, posture=posture)
        store.publish(report)
    first = store.case.review_case_id
    kept = store.decide("keep_current")
    later = store.publish(
        rewritten(report, publisher="Another Publisher")
    ).review_case_id
    assert later != first
    if posture == "review":
        store.repository.persist_shadow_outcome(later, store.clock())

    ((case, outcome, episode, carried_id),) = _outcomes(store)
    assert (case, outcome, episode) == (later, "carried", 0)
    assert carried_id is not None
    carried = _carried(store, carried_id)
    assert (carried.carried_from, carried.outcome, carried.application) == (
        kept.decision_id,
        "keep_current",
        "settled",
    )
    assert carried.review_case_id == later
    assert _record(store) == (carried_id, later, 0, kept.decision_id, 1)
    assert store.repository._connection.execute(
        "SELECT kind FROM human_decision_events WHERE decision_id=?", (carried_id,)
    ).fetchall() == [("human_decision_carried",)]
    # The carry writes no no-change row of its own (ADR-0108; agreed with C3).
    assert (
        store.repository._connection.execute(
            "SELECT COUNT(*) FROM field_effect_no_changes WHERE decision_id=?",
            (carried_id,),
        ).fetchone()[0]
        == 0
    )
    # A settled row plans nothing.
    assert carried_id not in {
        json.loads(document)["decision_id"]
        for document in store.repository.pending_field_effect_decision_documents(32)
    }

    store.repository.persist_shadow_outcome(later, store.clock())
    assert len(_outcomes(store)) == 1
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_the_audiobook_abstention_runs_the_check_under_its_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T4: while no audiobook tranche is qualified the projection abstains
    before any guard; it now runs the guard and the check before it
    returns inactive. A projection whose staged guard fails leaves the check
    to the retry and still returns inactive, never stale."""
    # No audiobook tranche qualified: the projection abstains.
    monkeypatch.setattr(
        audiobook_decision_qualification,
        "F46_PASSING_AUTOMATIC_OPTIONS",
        frozenset(),
    )
    report = admitted_audiobook_report()
    store = OwnerStore(tmp_path, None)
    store.repository.enter_shadow_preview(1, ())
    _activate(
        store,
        _profile("First policy", "ask"),
        MetadataPolicyProfile.builtin(),
        report.target.library,
    )
    store.publish(report)
    first = store.case.review_case_id
    assert store.case.media_kind == "audiobook"
    kept = store.decide("keep_current", destination="narrators")
    target = report.target
    later = store.publish(
        MetadataReport.create(
            target=TargetFacts(
                target.connection,
                target.library,
                target.item,
                tuple(
                    TargetField(
                        field.destination,
                        TargetFieldState.VALUE,
                        "Another Recording House",
                    )
                    if field.destination is TargetDestination.PUBLISHER
                    else field
                    for field in target.fields
                ),
            ),
            file=report.file,
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=report.providers,
            cover_sources=report.cover_sources,
            audio=report.audio,
        )
    ).review_case_id
    assert later != first

    assert store.repository.persist_shadow_outcome(later, store.clock()) == "inactive"

    outcomes = _outcomes(store)
    # The first case is no longer current: its guard fails, so the check is
    # skipped and the abstention still returns inactive.
    assert store.repository.persist_shadow_outcome(first, store.clock()) == "inactive"
    assert _outcomes(store) == outcomes
    assert [(case, outcome) for case, outcome, *_ in outcomes] == [(later, "carried")]
    carried = _carried(store, str(outcomes[0][3]))
    assert carried.carried_from == kept.decision_id
    assert carried.application == "settled"
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_a_different_question_is_asked_again_and_not_checked_twice(
    tmp_path: Path,
) -> None:
    """Step 5: the library's title changed elsewhere, so the later case's
    target part differs: `target_changed`, the record keeps the answer
    from X, and the next projection of Y does not check it again."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    first = store.case.review_case_id
    kept = store.decide("keep_current")
    later = store.publish(rewritten(report, title="Retitled Elsewhere")).review_case_id

    assert [(case, outcome) for case, outcome, *_ in _outcomes(store)] == [
        (later, "target_changed")
    ]
    assert _record(store) == (kept.decision_id, first, 0, None, 1)
    store.repository.persist_shadow_outcome(later, store.clock())
    assert len(_outcomes(store)) == 1
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_x_y_x_y_carries_one_row_per_visit(tmp_path: Path) -> None:
    """ADR-0108: a work that moves X, Y, X, Y gets one carried row per
    visit, each naming the root original, and the record restores the root."""
    store, report, _ = _store(tmp_path, posture="preview")
    x = store.publish(report).review_case_id
    kept = store.decide("keep_current")
    y_report = _publisher_changed(report)
    visits = []
    for case_report in (y_report, report, y_report):
        visits.append(store.publish(case_report).review_case_id)
    assert visits[1] == x and visits[0] == visits[2] != x

    carried = [row for row in _outcomes(store) if row[1] == "carried"]
    assert [case for case, *_ in carried] == visits
    # Each visit is its own case and episode.
    assert len({(case, episode) for case, _, episode, _ in carried}) == 3
    roots = {_carried(store, str(row[3])).carried_from for row in carried}
    assert roots == {kept.decision_id}
    assert _record(store)[3] == kept.decision_id
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_withdrawing_a_carried_answer_restores_its_root_not_carried(
    tmp_path: Path,
) -> None:
    """Withdrawal and carry eligibility: withdrawing the carried row restores
    its root as not carry-eligible, so the next case asks the field again
    (step 1, `asked_again`)."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    kept = store.decide("keep_current")
    store.publish(_publisher_changed(report))
    ((_, _, _, carried_id),) = _outcomes(store)
    store.decide("withdraw")
    answer = _record(store)
    assert (answer[0], answer[4]) == (kept.decision_id, 0)

    later = store.publish(rewritten(report, publisher="Third Publisher"))
    assert [(case, outcome) for case, outcome, *_ in _outcomes(store)][-1] == (
        later.review_case_id,
        "asked_again",
    )
    assert carried_id is not None
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_withdrawing_a_carried_answer_its_root_wrote_is_refused(
    tmp_path: Path,
) -> None:
    """A carried copy is written wherever its chain was: the title an earlier
    case's answer wrote cannot be taken back through the copy on the later
    case, and the record keeps the copy (ADR-0108)."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    accepted = store.decide("accept", {"kind": "text", "value": SOURCES})
    store.write(accepted)
    store.publish(rewritten(report, title=SOURCES, publisher="Changed Elsewhere"))
    ((_, outcome, _, carried_id),) = _outcomes(store)
    assert outcome == "carried"

    with pytest.raises(HumanDecisionError, match="decision_written"):
        store.decide("withdraw")

    assert _record(store)[0] == carried_id
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_genres_put_back_after_a_write_are_carried_unwritten(tmp_path: Path) -> None:
    """The owner puts back genres only the write before them removed: a value
    the case offers because the field held it before its latest verified
    write. A later case that asks the same question offers it too, so the
    unwritten answer is carried and waits to be written there."""
    report = genre_report(current=("Drama",), genres=("Fantasy", "Mystery"))
    store = OwnerStore(tmp_path, None)
    store.automatic("genres", "replace", report.target.library)
    store.publish(report)
    store.write(
        store.decide(
            "owner_entered",
            {"kind": "list", "value": ["Fantasy"]},
            destination="genres",
        )
    )
    store.publish(rewritten(report, genres=("Fantasy",)))
    entered = store.decide(
        "owner_entered", {"kind": "list", "value": ["Drama"]}, destination="genres"
    )

    later = store.publish(
        rewritten(report, genres=("Fantasy",), publisher="Changed Elsewhere")
    ).review_case_id

    case, outcome, _, carried_id = _outcomes(store)[-1]
    assert (case, outcome) == (later, "carried")
    carried = _carried(store, str(carried_id))
    assert (carried.carried_from, carried.selected_value, carried.application) == (
        entered.decision_id,
        {"kind": "list", "value": ["Drama"]},
        "apply",
    )
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_the_retry_runs_a_check_the_projection_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check the projection never ran (here its case was admitted without
    a projection) is run by the retry on the published current case, once:
    a second retry finds nothing owed."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    kept = store.decide("keep_current")
    with monkeypatch.context() as patch:
        patch.setattr(
            store.repository, "persist_shadow_outcome", lambda *_args: "inactive"
        )
        later = store.publish(_publisher_changed(report)).review_case_id
    assert _outcomes(store) == []

    assert store.repository.retry_question_checks(None, store.clock()) == 1

    ((case, outcome, _, carried_id),) = _outcomes(store)
    assert (case, outcome) == (later, "carried")
    assert _carried(store, str(carried_id)).carried_from == kept.decision_id
    assert store.repository.retry_question_checks(None, store.clock()) == 0
    assert store.repository.retry_question_checks(("primary", "elsewhere"), 1) == 0
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_a_plan_in_flight_defers_until_the_schedule_sweep(tmp_path: Path) -> None:
    """Step 2 and T12: the answer's plan is still planned at the later case,
    so the outcome is `deferred`; the schedule's sweep leaves it while the
    plan is out, and once the plan has ended checks it again: the answer is
    still unwritten and the later case asks the same question, so it is
    carried with its application and plans there."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    accepted = store.decide("accept", {"kind": "text", "value": SOURCES})
    operation = store.plan(accepted)
    later = store.publish(_publisher_changed(report)).review_case_id
    assert [(case, outcome) for case, outcome, *_ in _outcomes(store)] == [
        (later, "deferred")
    ]
    # Nothing has ended yet: the sweep leaves the provisional row as it is.
    assert (
        store.repository.retry_question_checks(
            None, store.clock(), provisional_only=True
        )
        == 1
    )
    assert [outcome for _, outcome, *_ in _outcomes(store)] == ["deferred"]

    # The plan was formed on the earlier case, so it ends without writing.
    ended = store.service.apply(operation.plan.plan_id)
    assert (ended.state, ended.failure) == ("stale", "authority")
    store.repository.retry_question_checks(None, store.clock(), provisional_only=True)
    ((case, outcome, _, carried_id),) = _outcomes(store)
    assert (case, outcome) == (later, "carried")
    # Still unwritten: carried with its application, so it plans on the
    # later case once, under the consent current then.
    carried = _carried(store, str(carried_id))
    assert (carried.carried_from, carried.application) == (
        accepted.decision_id,
        "apply",
    )
    assert carried.decision_id in {
        json.loads(document)["decision_id"]
        for document in store.repository.pending_field_effect_decision_documents(32)
    }
    assert (
        store.repository.retry_question_checks(
            None, store.clock(), provisional_only=True
        )
        == 0
    )
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_a_carried_answer_starts_from_the_write_its_case_landed_meanwhile(
    tmp_path: Path,
) -> None:
    """ADR-0108, step 4: a carried answer's write follows what the case's
    episode last wrote. Automatic's write of the first case is sent but its
    read-back fails; the owner answers on a later case, and the work returns
    to the first one before the read-back confirms the write. The answer
    carried there follows that write and starts from the value it left."""
    report = genre_report(current=("Drama",), genres=("Fantasy", "Mystery"))
    store = OwnerStore(tmp_path, None)
    store.automatic("genres", "replace", report.target.library)
    first = store.publish(report).review_case_id
    (automatic,) = _automatic(store, "genres")
    sent = store.plan(automatic).plan
    store.target.fail_read_after_apply_for.add(sent.plan_id)
    assert store.service.apply(sent.plan_id).state == "reconciling"

    store.publish(_publisher_changed(report))
    entered = store.decide(
        "owner_entered", {"kind": "list", "value": ["Mystery"]}, destination="genres"
    )
    waiting = store.plan(entered, seed=False).plan
    assert store.publish(report).review_case_id == first
    assert [outcome for _, outcome, *_ in _outcomes(store)] == ["deferred"]

    store.target.fail_reads_for.clear()
    store.service.recover_startup()
    assert store.repository.get_field_effect(sent.plan_id).state == "verified"
    assert store.service.apply(waiting.plan_id).state == "stale"
    store.repository.retry_question_checks(None, store.clock(), provisional_only=True)
    ((case, outcome, _, carried_id),) = _outcomes(store)
    assert (case, outcome) == (first, "carried")
    carried = _carried(store, str(carried_id))
    assert carried.follows == automatic.decision_id
    written = store.write(carried).plan
    assert (written.pre_value, written.desired_value) == (
        ["Fantasy", "Mystery"],
        ["Mystery"],
    )
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_an_answer_equal_to_the_write_its_case_landed_is_asked_again(
    tmp_path: Path,
) -> None:
    """#1523 S5: an entry equal to the value the case's own write left is
    refused as unchanged. The owner types that value on a later case while the
    first case's write has no read-back; once it is confirmed, the entry is
    not carried to the first case and the owner is asked again there."""
    report = genre_report(current=("Drama",), genres=("Fantasy", "Mystery"))
    store = OwnerStore(tmp_path, None)
    store.automatic("genres", "replace", report.target.library)
    first = store.publish(report).review_case_id
    (automatic,) = _automatic(store, "genres")
    sent = store.plan(automatic).plan
    store.target.fail_read_after_apply_for.add(sent.plan_id)
    assert store.service.apply(sent.plan_id).state == "reconciling"

    store.publish(_publisher_changed(report))
    entered = store.decide(
        "owner_entered",
        {"kind": "list", "value": ["Fantasy", "Mystery"]},
        destination="genres",
    )
    waiting = store.plan(entered, seed=False).plan
    assert store.publish(report).review_case_id == first
    store.target.fail_reads_for.clear()
    store.service.recover_startup()
    assert store.repository.get_field_effect(sent.plan_id).state == "verified"
    assert store.service.apply(waiting.plan_id).state == "stale"

    store.repository.retry_question_checks(None, store.clock(), provisional_only=True)
    assert [(case, outcome) for case, outcome, *_ in _outcomes(store)] == [
        (first, "invalid")
    ]
    store.close()


def test_an_open_resume_waits_and_a_failed_one_hands_the_field_back(
    tmp_path: Path,
) -> None:
    """Step 0: a Resume open at the later case leaves `resume_pending`; once
    its scan fails, the sweep closes the request `resume_superseded` naming
    the answer, the record loses carry eligibility, and the outcome becomes
    `asked_again`."""
    store, report, _ = _store(tmp_path)
    store.publish(report)
    first = store.case.review_case_id
    kept = store.decide("keep_current")
    request = request_resume(store.repository, first, "title", store.clock())
    assert request is not None
    later = store.publish(_publisher_changed(report)).review_case_id
    assert [(case, outcome) for case, outcome, *_ in _outcomes(store)] == [
        (later, "resume_pending")
    ]
    (scan,) = store.repository._connection.execute(
        "SELECT scan_id FROM owner_field_events WHERE event_id=?", (request,)
    ).fetchone()
    assert store.repository._fail_open_resumes_for_scan(scan, store.clock()) == 1
    store.repository._connection.commit()

    store.repository.retry_question_checks(None, store.clock(), provisional_only=True)

    assert [outcome for _, outcome, *_ in _outcomes(store)] == ["asked_again"]
    answer = _record(store)
    assert (answer[0], answer[4]) == (kept.decision_id, 0)
    assert store.repository._connection.execute(
        "SELECT kind,answer_id FROM owner_field_events WHERE request_id=? "
        "ORDER BY rowid",
        (request,),
    ).fetchall() == [
        ("resume_failed", None),
        ("resume_superseded", kept.decision_id),
    ]
    assert store.repository._connection.execute(
        "SELECT open_resume_id FROM owner_field_answers WHERE destination='title'"
    ).fetchone() == (None,)
    assert_record_recomputes(store.repository._connection)
    store.close()


@pytest.mark.parametrize(
    ("refusal", "outcome"),
    (
        (HumanDecisionError("stale"), None),
        (HumanDecisionError("already_decided"), None),
        (sqlite3.OperationalError("refused"), None),
        (HumanDecisionError("unsupported"), "invalid"),
    ),
    ids=("stale", "already_decided", "store", "domain"),
)
def test_a_refused_carry_writes_no_row_or_invalid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Exception,
    outcome: str | None,
) -> None:
    """T6 (Q11): a store refusal, or a refusal of the carried row a retry may
    not meet again, writes no row and keeps nothing of the carry, and the
    retry carries it; any other refusal of the constructor is `invalid`,
    final, with no carried row."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    kept = store.decide("keep_current")
    decisions = store.repository._decisions
    record = decisions.record_carried_decision

    def refused(*args: object) -> str:
        record(*args)  # type: ignore[arg-type]  # reason: the recorder's own arguments, passed through.
        raise refusal

    with monkeypatch.context() as patch:
        patch.setattr(decisions, "record_carried_decision", refused)
        later = store.publish(_publisher_changed(report)).review_case_id

    connection = store.repository._connection
    assert connection.execute(
        "SELECT count(*) FROM human_decisions WHERE carried_from IS NOT NULL"
    ).fetchone() == (0,)
    assert _record(store)[0] == kept.decision_id
    if outcome is None:
        assert _outcomes(store) == []
        assert store.repository.retry_question_checks(None, store.clock()) == 1
        ((case, carried, _, _),) = _outcomes(store)
        assert (case, carried) == (later, "carried")
    else:
        assert [(case, value) for case, value, *_ in _outcomes(store)] == [
            (later, outcome)
        ]
        store.repository.retry_question_checks(None, store.clock())
        assert len(_outcomes(store)) == 1
    assert_record_recomputes(connection)
    store.close()


def test_a_carried_row_plans_only_once_its_case_is_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's arm after a carry: a carried unwritten accept takes the
    automatic arm's package join, so while the projection that carried it
    has only staged its case it is not pending; once the case is published,
    it is. The work moves X, Y, X: the return to X asks the question the
    answer was given against."""
    from mechanical_librarian.adapters.persistence import metadata_reports

    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        root = library.root
        held = library.held
        assert held is not None
        original, first = held.authors, library.case_id()
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        root.record_human_decision(owner)
        _read_back(library, ("Someone Else",), 12)

        seen: list[tuple[str, bool]] = []
        counted: list[bool] = []
        check = metadata_reports.SQLiteMetadataReportRepository._check_record_answers

        def observed(self: Any, case: Any, checked_at: int) -> None:
            check(self, case, checked_at)
            for (decision_id,) in self._connection.execute(
                "SELECT decision_id FROM human_decisions WHERE carried_from=?",
                (owner.decision_id,),
            ):
                seen.append(
                    (
                        str(decision_id),
                        decision_id
                        in {
                            json.loads(document)["decision_id"]
                            for document in self.pending_field_effect_decision_documents(
                                32
                            )
                        },
                    )
                )
                # Nor is it counted as a prepared change.
                counted.append(
                    str(decision_id)
                    in self.prepared_field_effect_decisions((str(decision_id),))
                )

        monkeypatch.setattr(
            metadata_reports.SQLiteMetadataReportRepository,
            "_check_record_answers",
            observed,
        )
        _read_back(library, original, 14)
        assert library.case_id() == first
        assert seen and all(pending is False for _, pending in seen)
        assert counted and not any(counted)
        carried = seen[0][0]
        assert carried in library.pending()
        assert owner.decision_id not in library.pending()
        assert_record_recomputes(root._connection)


def test_a_carried_description_plans_only_once_its_case_is_published(
    tmp_path: Path,
) -> None:
    """The same for an owner's chosen description (#2153): carried on a case
    that is not yet its book's published one (here, its package taken back
    inside a savepoint, as a projection that has only staged it leaves it),
    it is neither pending nor counted; once the case is published, it is
    pending and the root is not."""
    from tests.support import authored_descriptions as carry

    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        root = library.root
        carry._store(library)
        _, chosen = carry._choose(library, carry._book())
        case_id = carry._read(
            library, carry._book(publisher="Publisher read again"), 900
        )
        outcome, carried = carry._outcome(library, chosen, case_id)
        assert outcome == "carried" and carried is not None

        def pending() -> tuple[bool, bool]:
            documents = {
                json.loads(document)["decision_id"]
                for document in root.pending_field_effect_decision_documents(32)
            }
            return (
                carried in documents,
                carried in root.prepared_field_effect_decisions((carried,)),
            )

        connection = root._connection
        connection.execute("SAVEPOINT staged")
        assert (
            connection.execute(
                "DELETE FROM current_review_packages WHERE review_case_id=?",
                (case_id,),
            ).rowcount
            == 1
        )
        assert pending() == (False, False)
        connection.execute("ROLLBACK TO staged")
        connection.execute("RELEASE staged")
        assert pending() == (True, True)
        assert chosen not in library.pending()
        assert_record_recomputes(connection)


def test_an_answer_on_the_tidied_case_is_carried_at_the_next_case(
    tmp_path: Path,
) -> None:
    """Amendment 1, R3: the consensus decoration tidy is asked again once the
    tidy is written (an expected non-carry, T11), and the owner's answer on
    that post-write case is carried at the next case asking the same
    question, so it is asked once. The same question under new proposal ids,
    as after a regeneration, is `test_decision_question`'s; the whole flow
    across the offline command is the shared regeneration proof (packet 7)."""
    from tests.support.decorated_titles import _DECORATED, _title_report

    report = _title_report("Plain Work", _DECORATED, ("Plain Work", "Plain Work"))
    store = OwnerStore(tmp_path, None)
    store.repository.enter_shadow_preview(1, ())
    _activate(
        store,
        _profile("First policy", "ask"),
        MetadataPolicyProfile.builtin(),
        report.target.library,
    )
    store.publish(report)
    first = store.case.review_case_id
    kept = store.decide("keep_current")
    later = store.publish(_publisher_changed(report)).review_case_id
    assert later != first

    ((case, outcome, _, carried_id),) = _outcomes(store)
    assert (case, outcome) == (later, "carried")
    carried = _carried(store, str(carried_id))
    assert (carried.carried_from, carried.application) == (
        kept.decision_id,
        "settled",
    )
    assert_record_recomputes(store.repository._connection)
    store.close()


@pytest.mark.parametrize("scan_start", [False, True], ids=["recovery", "scan_start"])
def test_recovery_and_scan_start_retry_the_question_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scan_start: bool
) -> None:
    """A refused or never-run check is retried at startup and dormant start
    (the pipeline's recovery, after it has reset the pipeline) for every
    library, and at scan start for the library the scan reads (ADR-0108).
    The retry itself then finds the owed case: here a check whose carry was
    refused on the later case. It names the case it settled, since the writer
    may have walked already (#2246)."""
    from mechanical_librarian.adapters.persistence import decisions, metadata_reports

    calls: list[object] = []
    retry = metadata_reports.SQLiteMetadataReportRepository.retry_question_checks

    def recorded(self: Any, library: Any, retried_at: int, **options: Any) -> int:
        checked = retry(self, library, retried_at, **options)
        calls.append((library, options.get("provisional_only", False), checked))
        return checked

    monkeypatch.setattr(
        metadata_reports.SQLiteMetadataReportRepository,
        "retry_question_checks",
        recorded,
    )
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        root = library.root
        held = library.held
        assert held is not None
        original = held.authors
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        root.record_human_decision(owner)
        _read_back(library, ("Someone Else",), 12)
        assert (("primary", "ebooks"), False, 0) in calls

        def refused(*args: Any) -> str:
            raise HumanDecisionError("stale")

        with monkeypatch.context() as patch:
            patch.setattr(
                decisions.SQLiteDecisionRepository, "record_carried_decision", refused
            )
            _read_back(library, original, 14)
        assert [
            outcome
            for (outcome,) in root._connection.execute(
                "SELECT outcome FROM carry_outcomes WHERE review_case_id=?",
                (library.case_id(),),
            )
        ] == []

        calls.clear()
        announced: list[tuple[str, str | None]] = []
        library.pipeline.attach_updates(
            lambda topic, case: announced.append((topic, case))
        )
        if scan_start:
            library.pipeline.request("primary", "ebooks")
            assert library.pipeline.run_next(1)
            assert calls[0] == (("primary", "ebooks"), False, 1)
        else:
            library.pipeline.recover()
            assert calls == [(None, False, 1)]

        # The writer reads each case "library" names, so it plans the carry.
        # An open page of the case hears it too. Activity's row for a carried
        # answer changes only once the writer plans it.
        case = library.case_id()
        settled = announced.index(("library", case))
        assert announced[settled + 1] == ("case", case)
        if not scan_start:
            assert announced == [("library", case), ("case", case)]
            # Asked again, the answer's own row in Activity says so.
            announced.clear()
            library.pipeline._retry_question_checks(
                cast(
                    "Any",
                    SimpleNamespace(
                        retry_question_checks=lambda _library, _at, *, settled, **_: (
                            settled(case, True)
                        )
                    ),
                ),
                None,
            )
            assert announced == [
                ("library", case),
                ("case", case),
                ("activity", None),
            ]
        assert root._connection.execute(
            "SELECT outcome FROM carry_outcomes WHERE review_case_id=?",
            (library.case_id(),),
        ).fetchall() == [("carried",)]
        assert_record_recomputes(root._connection)


def test_a_put_off_choice_still_reads_as_the_owners_until_it_is_written(
    tmp_path: Path,
) -> None:
    """#2264: while the check is put off over the owner's plan in flight, the
    later case shows the owner's choice as the earlier case did, with no
    withdraw of its own, rather than the field's current value. Once the old
    plan ends and the retry carries it, the carried row is the case's own,
    and once written the field says so.

    Negative control (main at 2a5b817): the later case shows no human
    decision while the check is put off."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    accepted = store.decide("accept", {"kind": "text", "value": SOURCES})
    operation = store.plan(accepted)
    later = store.publish(_publisher_changed(report)).review_case_id
    assert [(case, outcome) for case, outcome, *_ in _outcomes(store)] == [
        (later, "deferred")
    ]

    field = _field(store, "title")
    human = cast("dict[str, Any]", field["human_decision"])
    assert (human["decision_id"], human["outcome"], human["selected_value"]) == (
        accepted.decision_id,
        "accept",
        {"kind": "text", "value": SOURCES},
    )
    assert field["needs_attention"] is False
    assert field["no_change_required"] is False
    assert field["pin"] is None
    assert (
        field["owner_control"] is None
        or cast("dict[str, Any]", field["owner_control"])["withdraw"] is None
    )

    ended = store.service.apply(operation.plan.plan_id)
    assert (ended.state, ended.failure) == ("stale", "authority")
    store.repository.retry_question_checks(None, store.clock(), provisional_only=True)
    ((_, outcome, _, carried_id),) = _outcomes(store)
    assert outcome == "carried"
    field = _field(store, "title")
    human = cast("dict[str, Any]", field["human_decision"])
    assert (human["decision_id"], human["review_case_id"]) == (carried_id, later)
    assert cast("dict[str, Any]", field["owner_control"])["withdraw"] == "available"

    store.write(_carried(store, str(carried_id)))
    field = _field(store, "title")
    assert cast("dict[str, Any]", field["human_decision"])["decision_id"] == (
        carried_id
    )
    assert cast("dict[str, Any]", field["owner_control"])["withdraw"] == "written"
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_a_put_off_choice_is_not_pinned_until_it_is_carried(tmp_path: Path) -> None:
    """The later case shows the owner's choice while its write is in flight. A
    pin pressed there kept the library's value and ended that write, so the
    choice was gone. It is not offered and is refused, and the carried choice
    can be pinned (#3048)."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    accepted = store.decide("accept", {"kind": "text", "value": SOURCES})
    operation = store.plan(accepted)
    later = store.publish(_publisher_changed(report)).review_case_id
    context = review_web_context(lambda *_: cast("Any", store.repository))
    web = next(context)
    login = web.login()
    keys = iter(f"put-off-pin-request-{index}" for index in range(9))

    def pin() -> Any:
        field = _field(store, "title")
        human = cast("dict[str, Any]", field["human_decision"])
        return web.client.post(
            f"/api/v1/review-cases/{later}/decisions",
            headers={
                **web.origin,
                "x-csrf-token": str(login["csrf_token"]),
                "Idempotency-Key": next(keys),
            },
            json={
                "proposal_id": field["proposal_id"],
                "destination": "title",
                "outcome": "pin",
                "selected_value": None,
                "target_fingerprint": field["target_fingerprint"],
                "offered_alternatives_digest": field["offer_digest"],
                "expected_decision_id": human["decision_id"],
            },
        )

    try:
        waiting = {"pin": "change_waiting", "unpin": False}
        assert _field(store, "title")["pin_control"] == waiting
        # Its write is still to come, which is what the page says it waits for.
        assert _field(store, "title")["change_written"] is False
        refused = pin()
        assert (refused.status_code, refused.json()["error"]["code"]) == (
            409,
            "pin_change_waiting",
        )
        human = cast("dict[str, Any]", _field(store, "title")["human_decision"])
        assert human["decision_id"] == accepted.decision_id
        assert _field(store, "title")["pin"] is None

        store.service.apply(operation.plan.plan_id)
        store.repository.retry_question_checks(
            None, store.clock(), provisional_only=True
        )
        assert _field(store, "title")["pin_control"] == {
            "pin": "available",
            "unpin": False,
        }
        recorded = pin()
        assert recorded.status_code == 200, recorded.text
        field = _field(store, "title")
        assert cast("dict[str, Any]", field["human_decision"])["selected_value"] == {
            "kind": "text",
            "value": SOURCES,
        }
        assert cast("dict[str, Any]", field["pin"])["state"] == "waiting"
        assert_record_recomputes(store.repository._connection)
    finally:
        next(context, None)
        store.close()


def test_a_put_off_choice_reads_as_the_owners_on_its_own_field_alone(
    tmp_path: Path,
) -> None:
    """A put-off title is shown as the owner's choice on the title only. The
    ISBN, which the record also holds here (so Automatic does not settle it)
    with no row of the case's own, shows no owner choice (#2874)."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    accepted = store.decide("accept", {"kind": "text", "value": SOURCES})
    store.plan(accepted)
    store.publish(_publisher_changed(report))
    read = store.repository.read_current_review_case

    def held(case_id: str, limit: int | None) -> Any:
        snapshot = read(case_id, limit)
        return replace(
            snapshot, held_destinations=(*snapshot.held_destinations, "isbn")
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store.repository, "read_current_review_case", held)
        title = cast("dict[str, Any]", _field(store, "title")["human_decision"])
        assert title["decision_id"] == accepted.decision_id
        assert _field(store, "isbn")["human_decision"] is None
    store.close()


def test_a_put_off_choice_is_not_shown_while_automatic_settles_its_field(
    tmp_path: Path,
) -> None:
    """Where Automatic settles the field, as with a Resume open over the
    put-off title, the later case does not show the put-off choice as the
    owner's (#2874)."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    accepted = store.decide("accept", {"kind": "text", "value": SOURCES})
    store.plan(accepted)
    store.publish(_publisher_changed(report))
    assert cast("dict[str, Any]", _field(store, "title")["human_decision"])[
        "decision_id"
    ] == (accepted.decision_id)
    # Resume is refused while the plan is in flight, so the open Resume the
    # record would show is put on the case's read directly.
    read = store.repository.read_current_review_case

    def resumed(case_id: str, limit: int | None) -> Any:
        snapshot = read(case_id, limit)
        return replace(
            snapshot,
            return_requested_destinations=(
                *snapshot.return_requested_destinations,
                "title",
            ),
        )

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store.repository, "read_current_review_case", resumed)
        assert _field(store, "title")["human_decision"] is None
    store.close()


def test_a_put_off_choice_already_written_is_not_shown_as_waiting(
    tmp_path: Path,
) -> None:
    """#2264 guard: an answer whose plan lands while the work is read again
    is written, so the later case does not show it as a choice waiting to be
    written, though the check put it off."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    accepted = store.decide("accept", {"kind": "text", "value": SOURCES})
    operation = store.plan(accepted)
    published: list[str] = []
    store.target.before_apply = lambda _: published.append(
        store.publish(_publisher_changed(report)).review_case_id
    )
    written = store.service.apply(operation.plan.plan_id)
    assert (written.state, written.failure) == ("verified", None)
    assert [(case, outcome) for case, outcome, *_ in _outcomes(store)] == [
        (published[0], "deferred")
    ]

    field = _field(store, "title")
    assert field["human_decision"] is None
    assert field["owner_control"] is None or (
        cast("dict[str, Any]", field["owner_control"])["withdraw"] is None
    )
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_a_reading_published_while_its_write_is_sent_asks_nothing(
    tmp_path: Path,
) -> None:
    """#2695: a reading published while the owner's write is being sent (here
    between its claim and its PATCH, by `before_apply`) saw
    the value the write replaces. Once that write is verified, the check put
    off there carries the choice as written instead of asking it again as a
    changed value.

    Negative control (main at 1cc238b): the retry records `target_changed`
    and the title is asked again."""
    store, report, _ = _store(tmp_path, posture="preview")
    store.publish(report)
    accepted = store.decide("accept", {"kind": "text", "value": SOURCES})
    operation = store.plan(accepted)
    published: list[str] = []
    store.target.before_apply = lambda _: published.append(
        store.publish(_publisher_changed(report)).review_case_id
    )
    written = store.service.apply(operation.plan.plan_id)
    assert (written.state, written.failure) == ("verified", None)
    store.repository.retry_question_checks(None, store.clock(), provisional_only=True)
    ((case, outcome, _, carried_id),) = _outcomes(store)
    assert (case, outcome) == (published[0], "carried")
    field = _field(store, "title")
    assert field["needs_attention"] is False
    assert field["asked_again"] is None
    assert cast("dict[str, Any]", field["human_decision"])["decision_id"] == carried_id
    assert_record_recomputes(store.repository._connection)
    store.close()
