"""The question check end to end (ADR-0108, "The question check"; #2040 packet 7).

Each proof prepares one work through the real pipeline and store, records
the owner's answer through the real command, and reads the work again: within
a release, through a later scan, or after an upgrade, by stopping the store,
running the real `regenerate-derived` over it and starting it again
(`regenerate`). Writes go through the real scheduler and the guarded writer
to the fake library. Every proof ends by recomputing the record from the
ledger (`assert_record_recomputes`), and the autouse `record_recomputes`
checks every store the test left, the restore point included.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Literal

import pytest

from mechanical_librarian.adapters.persistence import decisions
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    answer_written_sql,
)
from mechanical_librarian.adapters.persistence.question_check_runner import (
    waiting_choice_keeps_case,
)
from mechanical_librarian.domain.human_decision import HumanDecision, decision_actions
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import TargetDestination
from tests.support.author_evidence import author_report
from tests.support.automatic_title import activate_policy as _activate
from tests.support.automatic_title import title_profile as _profile
from tests.support.decorated_titles import _DECORATED, _title_report
from tests.support.owner_field_record import (
    assert_record_recomputes,
    record_recomputes,  # noqa: F401
    request_resume,
    resume,
)
from tests.support.owner_field_writes import (
    _authors,
    _fields,
    _write_all,
    _writes,
)
from tests.support.owner_values import OwnerStore, rewritten
from tests.support.prepared_library import (
    PRODUCER,
    Library,
    accept,
    applier,
    decided_after_the_run,
    planned,
    prepared,
    regenerate,
)
from tests.support.question_outcomes import regenerate_store as _regenerate_store


def _outcomes(library: Library) -> list[tuple[str, str, str | None]]:
    """Every check outcome: the answer, the outcome and the carried row."""
    return [
        (str(answer), str(outcome), carried)
        for answer, outcome, carried in library.root._connection.execute(
            "SELECT answer_id,outcome,carried_decision_id FROM carry_outcomes "
            "ORDER BY checked_at,review_case_id"
        )
    ]


def _record(library: Library) -> tuple[object, ...]:
    """The record's authors row: its answer, carry eligibility and open
    Resume request."""
    row = library.root._connection.execute(
        "SELECT answer_id,carry_eligible,open_resume_id FROM owner_field_answers "
        "WHERE destination='authors'"
    ).fetchone()
    assert row is not None
    return tuple(row)


def _decision(connection: sqlite3.Connection, decision_id: str) -> HumanDecision:
    (document,) = connection.execute(
        "SELECT document FROM human_decisions WHERE decision_id=?", (decision_id,)
    ).fetchone()
    return HumanDecision.from_json(document)


def _carried_rows(library: Library) -> int:
    (count,) = library.root._connection.execute(
        "SELECT count(*) FROM human_decisions WHERE carried_from IS NOT NULL"
    ).fetchone()
    return int(count)


def _reread(library: Library, at: int) -> None:
    """A later scan within the release that reads the work with an unrelated
    field changed elsewhere, so the work has a new case that asks the
    authors question it asked before, unless the test changed it."""
    held = library.held
    assert held is not None
    held.write(TargetDestination.PUBLISHER, f"Publisher read at {at}")
    held.revision = at
    library.root.request_review_scan("primary", "ebooks", "lib-1", PRODUCER, at)
    library.now[0] = at + 1
    library.drain()


def _read_again(library: Library, across: str, at: int) -> None:
    if across == "regeneration":
        regenerate(library, at)
    else:
        _reread(library, at)


def _schedule_with_consent(
    library: Library,
    tmp_path: Path,
    at: int,
    writes: list[str],
    destination: str = "authors",
) -> None:
    """Consent to writes of the field and let a scheduler that starts then plan
    and write whatever is pending, recording each write in `writes`."""
    library.root.grant_field_effect_consents("primary", ("ebooks",), (destination,), at)
    scheduler, service, target = applier(library, tmp_path)
    _writes(target, writes)
    _write_all(library, scheduler, service, target, at + 1)


_ENTERED = ("Owner Named Author",)


def _enter(library: Library, key: str, at: int) -> HumanDecision:
    """The owner enters authors of their own on the current case."""
    case = library.case()
    proposal = next(
        value for value in case.proposals if value["destination"] == "authors"
    )
    return HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="authors",
        actor="owner",
        outcome="owner_entered",
        selected_value={"kind": "list", "value": list(_ENTERED)},
        idempotency_key=key,
        occurred_at=at,
    )


def _automatic_waits(library: Library) -> None:
    """Automatic decided the field again on the current case, and the record
    keeps it from planning (ADR-0108, Readers)."""
    current = [
        decision_id
        for decision_id in _authors(library)
        if library.root._connection.execute(
            "SELECT 1 FROM automatic_decisions WHERE decision_id=? "
            "AND review_case_id=?",
            (decision_id, library.case_id()),
        ).fetchone()
    ]
    assert current, "Automatic decided nothing on the current case"
    assert not set(current) & set(library.pending()), "Automatic's decision plans"


# --- Carry once after consent --------------------------------------------------


def test_an_unwritten_answer_is_carried_and_written_once_after_consent(
    tmp_path: Path,
) -> None:
    """An unwritten owner-entered value is carried to the case the upgrade
    makes with its own application: it plans nothing until consent, and is then written
    once, as the carried row, never as its original. After the next upgrade
    the written answer is carried `settled`: the case asks nothing and
    nothing is written again. The expected target there is the value
    written, not the one seen (negative control: expected target = seen
    target)."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        owner = _enter(library, "owner-enters-authors", 11)
        library.root.record_human_decision(owner)
        first = library.case_id()

        regenerate(library, 20)

        second = library.case_id()
        assert second != first
        ((answer, outcome, carried_id),) = _outcomes(library)
        assert (answer, outcome) == (owner.decision_id, "carried")
        assert carried_id is not None
        carried = _decision(library.root._connection, carried_id)
        assert (
            carried.carried_from,
            carried.review_case_id,
            carried.outcome,
            carried.application,
        ) == (owner.decision_id, second, "owner_entered", "apply")
        assert _record(library) == (carried_id, 1, None)
        field = _fields(library)["authors"]
        assert (field["classification_cause"], field["needs_attention"]) == (
            "human_decided",
            False,
        )
        assert library.pending() == [carried_id]
        writes: list[str] = []
        scheduler, service, target = applier(library, tmp_path)
        _writes(target, writes)
        _write_all(library, scheduler, service, target, 30)
        assert writes == []

        _schedule_with_consent(library, tmp_path, 31, writes)

        assert writes == [carried_id]
        assert all(decided_after_the_run(library, written) for written in writes)
        assert owner.decision_id not in planned(library)
        assert_record_recomputes(library.root._connection)
        # The library now holds the value written.
        assert library.held is not None
        library.held.write(TargetDestination.AUTHORS, _ENTERED)

        regenerate(library, 40)

        assert library.case_id() not in {first, second}
        assert [outcome for _, outcome, _ in _outcomes(library)] == [
            "carried",
            "carried",
        ]
        (_, _, settled_id) = _outcomes(library)[-1]
        assert settled_id is not None
        settled = _decision(library.root._connection, settled_id)
        assert (settled.carried_from, settled.application) == (
            owner.decision_id,
            "settled",
        )
        assert _fields(library)["authors"]["needs_attention"] is False
        assert library.pending() == []
        _schedule_with_consent(library, tmp_path, 41, writes)
        assert writes == [carried_id]
        assert_record_recomputes(library.root._connection)


# --- A waiting choice on a field set to Ignore (#2721) -----------------------------


def _authors_on(library: Library, setting: str, at: int) -> None:
    """The owner saves a policy with Contributor names set to ``setting``,
    and preparation gives the work its case under it."""
    options = dict(DEFAULT_OPTIONS)
    options["contributor_names"] = "canonical"
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    destinations["contributor_names"] = setting
    profile = MetadataPolicyProfile.create(f"Authors {setting}", options, destinations)
    (active, generation) = library.root._connection.execute(
        "SELECT active_policy_id,generation FROM metadata_policy_state"
    ).fetchone()
    resolved = resolve_policy(profile, "ebooks")
    library.root.create_metadata_policy_draft(profile.canonical_json)
    library.root.activate_metadata_policy(
        profile.policy_id,
        active,
        (("ebooks", resolved.resolved_id, resolved.canonical_json),),
        at,
        expected_active_generation=generation,
    )
    library.now[0] = at + 5
    library.drain()


def test_a_waiting_choice_is_written_after_its_field_is_set_to_ignore(
    tmp_path: Path,
) -> None:
    """Ignore offers nothing to choose, yet the owner's choice not yet
    written is carried to the case Ignore gives the work and written once
    consent is given, as under Ask me. Its question stays the one the owner
    answered, so setting the field back to Ask me carries it again rather
    than asking (negative control: before the fix the Ignore case's check
    was `question_changed` and nothing was written)."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        library.root.record_human_decision(owner)
        first = library.case_id()

        _authors_on(library, "ignore", 15)

        assert library.case_id() != first
        ((answer, outcome, carried_id),) = _outcomes(library)
        assert (answer, outcome) == (owner.decision_id, "carried")
        assert carried_id is not None
        carried = _decision(library.root._connection, carried_id)
        assert (carried.carried_from, carried.application) == (
            owner.decision_id,
            "apply",
        )
        assert _fields(library)["authors"]["needs_attention"] is False
        assert library.pending() == [carried_id]
        # What keeps a work's case while such a choice waits reads the same.
        item = ("primary", "ebooks", "item-1")
        assert waiting_choice_keeps_case(library.root._connection, library.case(), item)

        _authors_on(library, "ask", 25)

        assert [value for _, value, _ in _outcomes(library)] == ["carried", "carried"]
        assert _fields(library)["authors"]["needs_attention"] is False
        _authors_on(library, "ignore", 35)
        writes: list[str] = []
        _schedule_with_consent(library, tmp_path, 45, writes)

        ((_, _, last_id),) = _outcomes(library)[-1:]
        assert writes == [last_id]
        # Once written, nothing waits.
        assert not waiting_choice_keeps_case(
            library.root._connection, library.case(), item
        )
        assert_record_recomputes(library.root._connection)


# The title the book's file and its source both state.
_HELD_TITLE = "Fixture Registry Title"


@pytest.mark.parametrize(
    "seen", (_HELD_TITLE, "Seen Title"), ids=("same", "library_changed")
)
@pytest.mark.parametrize(
    "across", ("reread", "regeneration"), ids=("reread", "regeneration")
)
def test_a_waiting_entry_keeps_the_case_of_a_book_that_offers_nothing(
    tmp_path: Path, across: str, seen: str
) -> None:
    """A typed title waits on a book with nothing else to decide (#3013): the
    book still gets its case, which carries the entry and writes it once
    consent is given, or asks where the library now holds another title, the one every source states."""
    providers = author_report(tmp_path / "agreed", "supported").providers
    with prepared(
        tmp_path,
        automatic=False,
        library_model="publication",
        amend=lambda report: rewritten(report, title=seen),
        providers=providers,
    ) as library:
        case = library.case()
        offered = {
            str(value["destination"]): value
            for value in case.proposals
            if decision_actions(value)
        }
        proposal = next(
            value for value in case.proposals if value["destination"] == "title"
        )
        owner = HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="title",
            actor="owner",
            outcome="owner_entered",
            selected_value={"kind": "text", "value": "Typed By Owner"},
            idempotency_key="owner-types-the-title",
            occurred_at=11,
        )
        library.root.record_human_decision(owner)
        assert library.held is not None
        # The library takes every offered value, so nothing is left to choose.
        for name, value in offered.items():
            chosen = value["result"]["alternatives"][0]["value"]["value"]
            library.held.write(
                TargetDestination(name),
                tuple(chosen) if isinstance(chosen, list) else chosen,
            )
        library.held.write(TargetDestination.TITLE, _HELD_TITLE)
        _read_again(library, across, 20)

        assert not any(decision_actions(value) for value in library.case().proposals)
        moved = seen != _HELD_TITLE
        ((_, outcome, carried_id),) = _outcomes(library)
        assert outcome == ("target_changed" if moved else "carried")
        assert ((library.case_id(), "title") in library.attention()) is moved
        assert _fields(library)["title"]["needs_attention"] is moved
        writes: list[str] = []
        _schedule_with_consent(library, tmp_path, 45, writes, "title")
        assert writes == ([] if moved else [carried_id])
        assert_record_recomputes(library.root._connection)


# --- Asked again on a changed question or target --------------------------------


def _change(library: Library, tmp_path: Path, change: str) -> None:
    held = library.held
    assert held is not None
    if change == "target":
        held.write(TargetDestination.AUTHORS, ("Someone Else",))
    else:
        # The providers now name other authors: the offered choices differ.
        held.providers = author_report(tmp_path / "other", "long").providers


@pytest.mark.parametrize(
    "across", ("reread", "regeneration"), ids=("reread", "regeneration")
)
@pytest.mark.parametrize(
    ("change", "expected"),
    (("target", "target_changed"), ("question", "question_changed")),
    ids=("target", "question"),
)
def test_a_changed_question_or_target_asks_the_field_again(
    tmp_path: Path, across: str, change: str, expected: str
) -> None:
    """Steps 3 and 5: the library's value changed elsewhere, or the offered
    choices did, so the later case does not ask the question the owner
    answered: nothing is carried, the record keeps the answer, the field is
    asked (on the case page and in Attention, after an upgrade too), and
    neither the answer nor Automatic's new decision plans or writes
    (negative controls: the Attention clause; the automatic arm's record
    clause)."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        library.root.record_human_decision(owner)
        first = library.case_id()
        _change(library, tmp_path, change)

        _read_again(library, across, 20)

        assert library.case_id() != first
        assert _outcomes(library) == [(owner.decision_id, expected, None)]
        assert _carried_rows(library) == 0
        assert _record(library) == (owner.decision_id, 1, None)
        assert _fields(library)["authors"]["needs_attention"] is True
        assert (library.case_id(), "authors") in library.attention()
        assert library.library("all")
        _automatic_waits(library)
        writes: list[str] = []
        _schedule_with_consent(library, tmp_path, 30, writes)
        assert writes == []
        assert library.pending() == []
        assert_record_recomputes(library.root._connection)


# --- A waiting write across a re-read and a regeneration (#2162) ---------------------

_ACROSS = ("reread", "regeneration", "regeneration_with_flag", "regeneration_on_start")


def _across(
    library: Library, across: str, applied: tuple[Any, Any, str], at: int
) -> None:
    """Read the work again on a new case: through a later scan, after which
    the schedule runs, the writer finds the old plan, if it is still
    waiting, no longer current (`stale`, `authority`), and the question
    check is retried, as the schedule does once scan progress is composed
    (the test applier composes none); or through an upgrade, with or
    without `--retire-pending`, or when the container starts (#2155)."""
    if across == "reread":
        scheduler, service, plan_id = applied
        _reread(library, at)
        scheduler.schedule()
        if library.root.get_field_effect(plan_id).state == "planned":
            service.apply(plan_id)
        library.root.retry_question_checks(None, at + 2)
    else:
        regenerate(
            library,
            at,
            retire_pending=across == "regeneration_with_flag",
            entry="start" if across == "regeneration_on_start" else "command",
        )


def _written_as(library: Library, owner: str | None, writes: list[str]) -> list[str]:
    """Each write named by what it is: the carried row, the owner's original
    answer, or Automatic's decision on the current case."""
    connection = library.root._connection
    carried = {
        row
        for (row,) in connection.execute(
            "SELECT carried_decision_id FROM carry_outcomes "
            "WHERE carried_decision_id IS NOT NULL"
        )
    }
    named: list[str] = []
    for written in writes:
        if written in carried:
            named.append("carried")
        elif written == owner:
            named.append("original")
        elif connection.execute(
            "SELECT 1 FROM automatic_decisions WHERE decision_id=? "
            "AND review_case_id=?",
            (written, library.case_id()),
        ).fetchone():
            named.append("automatic")
        else:
            named.append(written)
    return named


def _waiting_plan(
    library: Library, tmp_path: Path, owner: HumanDecision | None
) -> tuple[str, Any, Any]:
    """Consent at 12 and a schedule at 13 plan the field's decision: the
    owner's answer, or Automatic's when there is none."""
    library.root.grant_field_effect_consents("primary", ("ebooks",), ("authors",), 12)
    scheduler, service, _ = applier(library, tmp_path)
    library.now[0] = 13
    scheduler.schedule()
    (operation,) = planned(library).values()
    if owner is not None:
        assert operation.plan.authority.decision_id == owner.decision_id
    return operation.plan.plan_id, scheduler, service


def _after_the_run(library: Library, tmp_path: Path, writes: list[str]) -> None:
    """Give consent again and let two schedules plan and write what is
    pending. The consent given before the read is still current after either
    kind of read, so every arm writes under the same consent."""
    _schedule_with_consent(library, tmp_path, 30, writes)
    _schedule_with_consent(library, tmp_path, 33, writes)


def test_a_waiting_answer_carries_alike_across_a_reread_and_a_regeneration(
    tmp_path: Path,
) -> None:
    """An owner answer whose write was planned and never sent is carried at
    the next read that asks the same question, whether that read is a later
    scan or follows an upgrade with or without `--retire-pending` (#2162):
    the old plan closes, the record names the carried row and stays
    carry-eligible with no event, and once consent is given the one write is
    the carried row's, never the original's, while Automatic's decision on
    the new case does not plan (negative control: main stops without the
    flag, and with it retires the answer, which is asked again)."""

    def arm(across: str) -> tuple[object, ...]:
        root = tmp_path / across
        root.mkdir(mode=0o700)
        with prepared(root, automatic=True, library_model="publication") as library:
            owner = accept(library.case(), "authors", "owner-answers-authors", 11)
            library.root.record_human_decision(owner)
            plan_id, scheduler, service = _waiting_plan(library, root, owner)
            first = library.case_id()

            _across(library, across, (scheduler, service, plan_id), 20)

            assert library.case_id() != first
            old = library.root.get_field_effect(plan_id)
            assert (old.state, old.failure) == (
                ("stale", "authority")
                if across == "reread"
                else ("superseded", "authority_superseded")
            )
            outcomes = _outcomes(library)
            carried = outcomes[-1][2] if outcomes else None
            answer, eligible, resume_id = _record(library)
            events = [
                kind
                for (kind,) in library.root._connection.execute(
                    "SELECT kind FROM owner_field_events ORDER BY rowid"
                )
            ]
            field = _fields(library)["authors"]
            _automatic_waits(library)
            writes: list[str] = []
            _after_the_run(library, root, writes)
            assert owner.decision_id not in writes
            if across != "reread":
                assert all(decided_after_the_run(library, w) for w in writes)
            assert_record_recomputes(library.root._connection)
            return (
                [outcome for _, outcome, _ in outcomes],
                carried is not None,
                (answer == carried, eligible, resume_id),
                events,
                (field["classification_cause"], field["needs_attention"]),
                _written_as(library, owner.decision_id, writes),
            )

    expected: tuple[object, ...] = (
        ["carried"],
        True,
        (True, 1, None),
        [],
        ("human_decided", False),
        ["carried"],
    )
    assert {across: arm(across) for across in _ACROSS} == dict.fromkeys(
        _ACROSS, expected
    )


@pytest.mark.parametrize("decided", ("owner", "automatic"), ids=("owner", "automatic"))
def test_a_stopped_write_is_decided_alike_across_a_reread_and_a_regeneration(
    tmp_path: Path, decided: str
) -> None:
    """A write stopped for the owner (the library's value changed before it
    was sent) holds only its own decision, so the next read decides the
    field again whether it is a later scan or follows an upgrade with or
    without `--retire-pending` (#2162): the owner's answer is asked again,
    still carry-eligible and with no event, and nothing is written; where
    Automatic chose it, Automatic's decision on the new case is written once.
    The stopped plan stays as it was (negative control: main stops without
    the flag)."""

    def arm(across: str) -> tuple[object, ...]:
        root = tmp_path / across
        root.mkdir(mode=0o700)
        with prepared(root, automatic=True, library_model="publication") as library:
            owner: HumanDecision | None = None
            if decided == "owner":
                owner = accept(library.case(), "authors", "owner-answers-authors", 11)
                library.root.record_human_decision(owner)
            plan_id, scheduler, service = _waiting_plan(library, root, owner)
            stopped = service.apply(plan_id)
            assert (stopped.state, stopped.failure) == ("stale", "target_changed")
            first = library.case_id()

            _across(library, across, (scheduler, service, plan_id), 20)

            assert library.case_id() != first
            old = library.root.get_field_effect(plan_id)
            assert (old.state, old.failure) == ("stale", "target_changed")
            outcomes = [outcome for _, outcome, _ in _outcomes(library)]
            record = _record(library)[1:] if owner is not None else None
            events = [
                kind
                for (kind,) in library.root._connection.execute(
                    "SELECT kind FROM owner_field_events ORDER BY rowid"
                )
            ]
            field = _fields(library)["authors"]
            if owner is not None:
                _automatic_waits(library)
            writes: list[str] = []
            _after_the_run(library, root, writes)
            assert_record_recomputes(library.root._connection)
            return (
                outcomes,
                record,
                events,
                (field["classification_cause"], field["needs_attention"]),
                _written_as(library, owner.decision_id if owner else None, writes),
            )

    expected: tuple[object, ...] = (
        (["asked_again"], (1, None), [], ("asked_again", True), [])
        if decided == "owner"
        else ([], None, [], ("automatic_decided", False), ["automatic"])
    )
    assert {across: arm(across) for across in _ACROSS} == dict.fromkeys(
        _ACROSS, expected
    )


# --- Step 0: a failed Resume, then a re-read --------------------------------------


@pytest.mark.parametrize(
    "across", ("reread", "regeneration"), ids=("reread", "regeneration")
)
def test_a_failed_resume_then_a_reread_closes_it_and_asks_the_field(
    tmp_path: Path, across: str
) -> None:
    """Step 0 (ADR-0108, the design thread's ruling of 2026-11-24): Resume,
    then a failed scan, then a same-question re-read plans nothing, shows
    the field as asked and closes the request superseded naming the answer;
    the record loses carry eligibility (negative control: without step 0)."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        library.root.record_human_decision(owner)
        request = request_resume(library.root, library.case_id(), "authors", 12)
        assert request is not None
        (scan,) = library.root._connection.execute(
            "SELECT scan_id FROM owner_field_events WHERE event_id=?", (request,)
        ).fetchone()
        # As a scan that ends with failures settles it.
        assert library.root._fail_open_resumes_for_scan(scan, 13) == 1
        library.root._connection.commit()

        _read_again(library, across, 20)

        assert _outcomes(library) == [(owner.decision_id, "asked_again", None)]
        assert library.root._connection.execute(
            "SELECT kind,answer_id FROM owner_field_events WHERE request_id=? "
            "ORDER BY rowid",
            (request,),
        ).fetchall() == [
            ("resume_failed", None),
            ("resume_superseded", owner.decision_id),
        ]
        assert _record(library) == (owner.decision_id, 0, None)
        assert _carried_rows(library) == 0
        field = _fields(library)["authors"]
        assert field["needs_attention"] is True
        # The failed request is gone, and Resume is offered again.
        assert (field["manual_return_requested"], field["manual_return_failed"]) == (
            False,
            False,
        )
        assert library.pending() == []
        writes: list[str] = []
        _schedule_with_consent(library, tmp_path, 30, writes)
        assert writes == []
        assert request_resume(library.root, library.case_id(), "authors", 32)
        assert_record_recomputes(library.root._connection)


# --- Resume over a carried answer -------------------------------------------------


def test_resume_over_a_carried_unwritten_answer_writes_only_automatics(
    tmp_path: Path,
) -> None:
    """An unwritten answer carried by the upgrade, then Resume before any
    consent: the record lets the carried row go, so neither it nor its
    original is ever planned, and Automatic's decision on the case is
    written once (negative control: the owner arm's record test)."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        library.root.record_human_decision(owner)
        regenerate(library, 20)
        ((_, _, carried_id),) = _outcomes(library)
        assert carried_id is not None

        assert resume(library.root, library.case_id(), "authors", 30)

        assert library.root._connection.execute(
            "SELECT count(*) FROM owner_field_answers WHERE destination='authors'"
        ).fetchone() == (0,)
        (automatic,) = (
            decision_id
            for decision_id in _authors(library)
            if library.root._connection.execute(
                "SELECT 1 FROM automatic_decisions WHERE decision_id=? "
                "AND review_case_id=?",
                (decision_id, library.case_id()),
            ).fetchone()
        )
        assert library.pending() == [automatic]
        writes: list[str] = []
        _schedule_with_consent(library, tmp_path, 31, writes)
        _schedule_with_consent(library, tmp_path, 33, writes)
        assert writes == [automatic]
        assert all(decided_after_the_run(library, written) for written in writes)
        assert not {carried_id, owner.decision_id} & set(planned(library))
        assert_record_recomputes(library.root._connection)


# --- Retry after a kill or a store refusal ------------------------------------------


class _Killed(BaseException):
    """The process stops in the middle of the projection's transaction."""


@pytest.mark.parametrize(
    "stop", ("kill", "store_refusal"), ids=("kill", "store_refusal")
)
def test_a_check_a_kill_or_the_store_stopped_is_retried_at_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """A check that never finished is retried at startup: a kill rolls the
    projection back, mint and carry together, and the next start's recovery
    runs the projection again; a store refusal of the carried row writes no
    row and leaves the case published, and the next start's retry carries
    it. Either way the answer is carried exactly once."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        library.root.record_human_decision(owner)

        def refused(*_arguments: Any) -> str:
            if stop == "kill":
                raise _Killed
            raise sqlite3.OperationalError("refused")

        with monkeypatch.context() as patch:
            patch.setattr(
                decisions.SQLiteDecisionRepository, "record_carried_decision", refused
            )
            if stop == "kill":
                with pytest.raises(_Killed):
                    regenerate(library, 20)
            else:
                regenerate(library, 20)
                assert _outcomes(library) == []
                assert _record(library) == (owner.decision_id, 1, None)
            assert _carried_rows(library) == 0

        library.close()
        library.reopen()
        library.pipeline.recover()
        library.drain()

        ((answer, outcome, carried_id),) = _outcomes(library)
        assert (answer, outcome) == (owner.decision_id, "carried")
        assert _carried_rows(library) == 1
        assert carried_id is not None
        carried = _decision(library.root._connection, carried_id)
        assert carried.review_case_id == library.case_id()
        assert library.pending() == [carried_id]
        assert_record_recomputes(library.root._connection)


# --- Amendment 1, R3: the decoration tidy, across upgrades ---------------------------


def test_an_answer_on_the_tidied_case_is_asked_once_across_upgrades(
    tmp_path: Path,
) -> None:
    """Amendment 1, R3, the regeneration form: the owner writes the consensus
    decoration tidy; the case that reads it back offers the decorated title
    again, an expected non-carry (T11), so the field is asked once there.
    The owner's answer on that case is carried at the next upgrade, and at
    the one after, so it is not asked at every upgrade."""
    before = _title_report(_DECORATED, _DECORATED, ("Plain Work", "Plain Work"))
    after = _title_report("Plain Work", _DECORATED, ("Plain Work", "Plain Work"))
    store = OwnerStore(tmp_path, None)
    store.repository.enter_shadow_preview(1, ())
    _activate(
        store,
        _profile("First policy", "ask"),
        MetadataPolicyProfile.builtin(),
        after.target.library,
    )
    store.publish(before)
    tidy = store.decide("accept", {"kind": "text", "value": "Plain Work"})
    store.write(tidy)
    tidied = store.publish(after).review_case_id

    def outcomes() -> list[tuple[str, str, str | None]]:
        return [
            (str(case), str(outcome), carried)
            for case, outcome, carried in store.repository._connection.execute(
                "SELECT review_case_id,outcome,carried_decision_id FROM "
                "carry_outcomes ORDER BY checked_at"
            )
        ]

    assert outcomes() == [(tidied, "question_changed", None)]
    kept = store.decide("keep_current")
    for upgrade in (1, 2):
        store = _regenerate_store(store)
        case = store.publish(after).review_case_id
        assert case != tidied
        assert len(outcomes()) == 1 + upgrade
        checked, outcome, carried_id = outcomes()[-1]
        assert (checked, outcome) == (case, "carried")
        assert carried_id is not None
        carried = _decision(store.repository._connection, carried_id)
        assert (carried.carried_from, carried.application) == (
            kept.decision_id,
            "settled",
        )
        assert_record_recomputes(store.repository._connection)
    store.close()


# --- A sent write kept for its read-back across an upgrade (#2200) ------------------


@pytest.mark.parametrize("entry", ("command", "start"))
def test_an_answer_whose_kept_write_was_not_applied_is_carried_and_written_once(
    tmp_path: Path, entry: Literal["command", "start"]
) -> None:
    """An owner answer whose write the previous build sent and did not
    confirm: the run goes ahead and keeps the write for its read-back
    (#2200). The next read waits on it instead of asking again. The new
    build's read finds the value from before, so the write is recorded as
    not applied and the answer stays unwritten: the next check carries it,
    and once consent is given the one write is the carried row's, never the
    original's, and the kept write is never sent again."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        library.root.record_human_decision(owner)
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("authors",), 12
        )
        scheduler, service, target = applier(library, tmp_path)
        library.now[0] = 13
        scheduler.schedule()
        (operation,) = planned(library).values()
        plan_id = operation.plan.plan_id
        assert operation.plan.authority.decision_id == owner.decision_id
        target.seed(operation.plan)
        target.fail_next = True
        assert service.apply(plan_id).state == "retryable"
        first = library.case_id()

        regenerate(library, 20, entry=entry)

        assert library.case_id() != first
        kept = library.root.get_field_effect(plan_id)
        assert (kept.state, kept.failure) == ("reconciling", "restart_readback")
        # The read after the run waits on the write instead of asking again.
        assert _carried_rows(library) == 0
        assert _record(library)[:2] == (owner.decision_id, 1)

        sent: list[str] = []
        _, service, target = applier(library, tmp_path)
        _writes(target, sent)
        target.seed(operation.plan)
        library.now[0] = 22
        assert service.recover_startup()[0] == 1
        read = library.root.get_field_effect(plan_id)
        assert (read.state, read.failure) == ("stale", "not_applied")
        assert sent == []
        library.root.retry_question_checks(None, 23)
        assert [outcome for _, outcome, _ in _outcomes(library)] == ["carried"]
        answer, eligible, resume_id = _record(library)
        assert (eligible, resume_id) == (1, None)

        writes: list[str] = []
        _schedule_with_consent(library, tmp_path, 30, writes)
        _schedule_with_consent(library, tmp_path, 33, writes)
        assert _written_as(library, owner.decision_id, writes) == ["carried"]
        assert answer in writes
        assert_record_recomputes(library.root._connection)


@pytest.mark.parametrize("entry", ("command", "start"))
def test_an_answer_whose_kept_write_landed_is_recorded_as_written(
    tmp_path: Path, entry: Literal["command", "start"]
) -> None:
    """An owner answer whose write the previous build sent and did not
    confirm, though it reached Audiobookshelf: the run goes ahead and keeps
    the write for its read-back (#2200), and the new build's read finds the
    change, so the write is verified and the answer is recorded as written.
    The new case, read while the write was kept, carries it settled.
    Nothing is sent again, after the read or once consent is given."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        library.root.record_human_decision(owner)
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("authors",), 12
        )
        scheduler, service, target = applier(library, tmp_path)
        library.now[0] = 13
        scheduler.schedule()
        (operation,) = planned(library).values()
        plan_id = operation.plan.plan_id
        target.seed(operation.plan)
        target.fail_next = True
        assert service.apply(plan_id).state == "retryable"

        regenerate(library, 20, entry=entry)

        kept = library.root.get_field_effect(plan_id)
        assert (kept.state, kept.failure) == ("reconciling", "restart_readback")
        written = "SELECT " + answer_written_sql("?") + " FROM (SELECT 1)"
        assert library.root._connection.execute(
            written, (owner.decision_id,)
        ).fetchone() == (0,)

        sent: list[str] = []
        _, service, target = applier(library, tmp_path)
        _writes(target, sent)
        target.seed(operation.plan)
        target._values[target._key(operation.plan)] = operation.plan.desired_value
        library.now[0] = 22
        assert service.recover_startup()[0] == 1
        read = library.root.get_field_effect(plan_id)
        assert (read.state, read.failure) == ("verified", None)
        assert sent == []
        assert library.root._connection.execute(
            written, (owner.decision_id,)
        ).fetchone() == (1,)
        # The new case read the work while the write was under way, so it
        # holds the value the write replaced: the answer carries as written,
        # settled, instead of being asked again as a changed value (#2695).
        library.root.retry_question_checks(None, 23)
        ((answer, outcome, carried_id),) = _outcomes(library)
        assert (answer, outcome) == (owner.decision_id, "carried")
        assert _carried_rows(library) == 1
        assert carried_id is not None
        assert library.pending() == []

        writes: list[str] = []
        _schedule_with_consent(library, tmp_path, 30, writes)
        _schedule_with_consent(library, tmp_path, 33, writes)
        assert writes == []
        assert_record_recomputes(library.root._connection)
