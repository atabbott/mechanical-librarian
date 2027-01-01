"""The question check run over the store (ADR-0108, "The question check").

`check_case_answers` runs steps 0 to 5 for a case inside the projection's
transaction, or the retry's, and writes each answer's `carry_outcomes` row;
the carried row itself is formed by the decision store's recorder, which the
caller passes. `retry_cases` lists the published cases a retry still owes.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Literal, Protocol, cast

from mechanical_librarian.adapters.persistence.description_advice import (
    chosen_description_value,
)
from mechanical_librarian.adapters.persistence.level_reconciliation import (
    case_level_unreconciled,
    current_level_offer,
    reconciled_level,
    stored_level_offer_documents,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    ANSWER_OWNERS_SQL,
    answer_written_sql,
    case_episode,
    close_resume_over_answer,
    resume_state,
)
from mechanical_librarian.adapters.persistence.owner_links import owner_link_bound
from mechanical_librarian.adapters.persistence.question_check import (
    record_carry_outcome,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    handed_back_sql,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.decision_question import (
    DecisionQuestion,
    asked_offer_part,
    target_part,
    value_target_part,
)
from mechanical_librarian.domain.field_effect import (
    FieldEffectError,
    project_decision_value,
    series_landed,
)
from mechanical_librarian.domain.human_decision import (
    HumanDecision,
    HumanDecisionError,
    case_question,
    case_target_part,
    offer_digest,
    offers_choice,
    policy_ignored_proposal,
)
from mechanical_librarian.domain.owner_field_answer import ItemKey
from mechanical_librarian.domain.question_check import (
    PROVISIONAL_CARRY_OUTCOMES,
    CheckedAnswer,
    carry_refusal_outcome,
    check_question,
)
from mechanical_librarian.domain.review_case import (
    LEVEL_COMBINATION_DESTINATIONS,
    ReviewCase,
    ReviewCaseValueError,
    current_offer,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

# A carried row's recording, as `SQLiteDecisionRepository` forms it inside the
# check's savepoint: the case, its current offer, the answer, the question it
# was given against, whether it is written, the episode and the time. Returns
# the carried decision's id.
CarryRecorder = Callable[
    [ReviewCase, tuple[dict[str, object], ...], str, DecisionQuestion, bool, int, int],
    str,
]


class AuthoredCarry(Protocol):
    """The description advice store's side of the check for an owner's
    chosen description (ADR-0108, step 5), as
    `SQLiteDescriptionAdviceRepository` provides it."""

    def carry_question(
        self, case: ReviewCase, held: str | None
    ) -> tuple[DecisionQuestion | None, bool]:
        """The question a chosen description is given against on ``case``,
        naming its offer as ``held`` where only a release's wording differs,
        and whether the field offers a choice with advice."""
        ...

    def record_carried_description(
        self,
        case: ReviewCase,
        answer_id: str,
        expected: DecisionQuestion,
        episode: int,
        occurred_at: int,
    ) -> str:
        """Form the carried row inside the check's savepoint."""
        ...

    def chosen_description_writes(self, answer_id: str) -> bool:
        """Whether the owner's chosen description may still write its text
        on the case it was chosen on or carried to."""
        ...


# An owner's chosen description given on the case and episode, which is its
# work's current case, and not yet written: the check holds it to whether it
# may still write there (ADR-0108, chosen-description amendment, #2175).
_OWN_DESCRIPTION_SQL = (
    "(record.source='authored_description' AND NOT "
    + answer_written_sql("record.answer_id")
    + " AND EXISTS (SELECT 1 FROM current_review_case_lineages own_case "
    "WHERE own_case.review_case_id=:case))"
)
# The record's answers of the case's book the check has not settled on the
# case and episode: every field but the cover, other than one answered there
# but an owner's chosen description (`_OWN_DESCRIPTION_SQL`), and whether it
# was answered there. `{settled}` says which existing outcome rows settle it.
_UNCHECKED_SQL = (
    "SELECT record.destination,record.source,record.answer_id,record.outcome,"
    "record.pin_fingerprint IS NOT NULL,record.carry_eligible,record.offer_digest,"
    "record.seen_target_digest,(SELECT json_extract(decision.document,'$.follows') "
    "IS NOT NULL FROM human_decisions decision "
    "WHERE decision.decision_id=record.answer_id),"
    "(SELECT outcome.outcome FROM carry_outcomes outcome "
    "WHERE outcome.answer_id=record.answer_id AND outcome.review_case_id=:case "
    "AND outcome.episode=:episode),"
    "record.review_case_id=:case AND record.episode=:episode,"
    "record.value_document,record.carry_eligible=0 AND "
    + handed_back_sql("record")
    + " FROM owner_field_answers record WHERE record.connection_name=:connection "
    "AND record.library_name=:library AND record.item_id=:item "
    "AND record.destination<>'cover' "
    "AND NOT (record.review_case_id=:case AND record.episode=:episode AND NOT "
    + _OWN_DESCRIPTION_SQL
    + ") "
    "AND NOT EXISTS (SELECT 1 FROM carry_outcomes outcome "
    "WHERE outcome.answer_id=record.answer_id AND outcome.review_case_id=:case "
    "AND outcome.episode=:episode AND {settled}) ORDER BY record.destination"
)
# The carry chain of answer `?`: its root and every row carried from it, an
# authored description's through its question rows (as in
# `answer_written_sql`).
_OWNERS_SQL = ANSWER_OWNERS_SQL
_CHAIN_SQL = (
    f"SELECT chain.decision_id FROM {_OWNERS_SQL} answer JOIN {_OWNERS_SQL} "
    "chain ON chain.decision_id=COALESCE(answer.carried_from,answer.decision_id) "
    "OR chain.carried_from=COALESCE(answer.carried_from,answer.decision_id) "
    "WHERE answer.decision_id=?"
)
# The target an owner description's no-change row found holding its text,
# where no verified plan of the chain wrote it (#2153).
_UNCHANGED_TARGET_SQL = (
    "SELECT question.seen_target_digest FROM field_effect_no_changes no_change "
    "JOIN owner_authored_description_questions question "
    "ON question.decision_id=no_change.decision_id WHERE no_change.decision_id IN ("
    + _CHAIN_SQL
    + ") AND NOT EXISTS (SELECT 1 FROM field_effects WHERE state='verified' "
    "AND decision_id IN (" + _CHAIN_SQL + ")) LIMIT 1"
)
# A verified title plan that wrote the chain's subtitle as its companion.
_COMPANION_SQL = (
    "SELECT document FROM field_effects WHERE state='verified' AND "
    "CAST(json_extract(document,'$.plan.subtitle_companion.authority.decision_id') "
    "AS TEXT) IN (" + _CHAIN_SQL + ") ORDER BY rowid DESC LIMIT 1"
)
# Every title plan that writes the chain's subtitle as its companion.
_COMPANION_PLANS_SQL = (
    "SELECT state,document FROM field_effects WHERE "
    "CAST(json_extract(document,'$.plan.subtitle_companion.authority.decision_id') "
    "AS TEXT) IN (" + _CHAIN_SQL + ")"
)
_IN_FLIGHT = frozenset({"planned", "claimed", "applying", "reconciling", "retryable"})
# A plan stopped on one of these waits for the owner (ADR-0108, step 3).
_STOPPED_FOR_OWNER = frozenset(
    {"third_value", "target_changed", "readback", "restore_unavailable"}
)


def _in_flight(state: str, failure: object) -> bool:
    """A plan still writing, or stale for its connection (ADR-0039)."""
    return state in _IN_FLIGHT or (state == "stale" and failure == "connection")


def _chain_plan(
    connection: sqlite3.Connection, answer_id: str, destination: str
) -> tuple[Literal["none", "in_flight", "stopped"], tuple[object] | None]:
    """The carry chain's plan state and the value it wrote: a verified
    plan's desired value, else the subtitle a verified title plan wrote as
    its companion, else the projected value of a chain decision with nothing
    to write, else None (ADR-0108, steps 2 and 3). Whether anything is
    written at all is `answer_written_sql`'s answer.

    A write of the answer is still under way while its own plan, or a title
    plan writing it as its subtitle companion, is in flight: the companion
    arm mirrors `answer_written_sql`'s (root ruling on #2040, h2b item 6)."""
    plan: Literal["none", "in_flight", "stopped"] = "none"
    written: tuple[object] | None = None
    stopped = False
    for state, document in connection.execute(
        "SELECT state,document FROM field_effects WHERE decision_id IN ("
        + _CHAIN_SQL
        + ") ORDER BY rowid",
        (answer_id,),
    ):
        failure = json.loads(document).get("failure")
        if _in_flight(state, failure):
            plan = "in_flight"
        elif state == "verified":
            written = (json.loads(document)["plan"]["desired_value"],)
        elif failure in _STOPPED_FOR_OWNER:
            stopped = True
    for state, document in connection.execute(_COMPANION_PLANS_SQL, (answer_id,)):
        if _in_flight(state, json.loads(document).get("failure")):
            plan = "in_flight"
    # Whether the chain is written at all is the ledger's own predicate; the
    # value it wrote is read only then.
    is_written = bool(
        connection.execute(
            "SELECT " + answer_written_sql("?"), (answer_id,)
        ).fetchone()[0]
    )
    if is_written and written is None:
        companion = connection.execute(_COMPANION_SQL, (answer_id,)).fetchone()
        if companion is not None:
            written = (
                json.loads(companion[0])["plan"]["subtitle_companion"]["desired_value"],
            )
    if is_written and written is None:
        unchanged = connection.execute(
            "SELECT decision.selected_value_document FROM field_effect_no_changes "
            "no_change JOIN human_decisions decision "
            "ON decision.decision_id=no_change.decision_id WHERE no_change.decision_id IN ("
            + _CHAIN_SQL
            + ") ORDER BY decision.ordinal DESC LIMIT 1",
            (answer_id,),
        ).fetchone()
        if unchanged is not None:
            try:
                written = (
                    project_decision_value(destination, json.loads(unchanged[0])),
                )
            except FieldEffectError:
                written = None
    if is_written and written is None:
        # An owner's chosen description has no `human_decisions` row: the
        # value its no-change row kept is its chosen text (#2153).
        chosen = connection.execute(
            "SELECT chosen.candidate_document FROM field_effect_no_changes "
            "no_change JOIN owner_authored_descriptions chosen "
            "ON chosen.decision_id=no_change.decision_id WHERE no_change.decision_id IN ("
            + _CHAIN_SQL
            + ") ORDER BY chosen.ordinal DESC LIMIT 1",
            (answer_id,),
        ).fetchone()
        if chosen is not None:
            value = chosen_description_value(chosen[0])
            written = None if value is None else (value,)
    if plan == "none" and stopped and not is_written:
        plan = "stopped"
    return plan, written


def check_case_answers(
    connection: sqlite3.Connection,
    case: ReviewCase,
    at: int,
    carry: CarryRecorder,
    authored: AuthoredCarry,
    *,
    retry: bool = False,
) -> None:
    """Run the question check on ``case`` for each record answer of its book
    given on another case or episode, inside the caller's transaction
    (ADR-0108, "The question check").

    The projection runs it once per answer, case and episode: any outcome
    row settles the field. The retry (``retry``) also replaces a provisional
    row, and leaves one whose outcome stands unchanged as it is. Each field
    has its own savepoint, so a store refusal undoes only that field and
    writes no row, and the retry takes it. A case whose Book matching check
    is still owed, or whose report no longer binds the book's link, writes
    nothing: its offer is not yet the one the owner would answer. An owner's
    chosen description is checked against ``authored``'s question and
    carried by its recorder; one not yet written is also checked on its own
    case and episode, where it stands while it may write and is otherwise
    asked again (ADR-0108, chosen-description amendment, #2175).
    """
    target = case.target
    item = (str(target["connection"]), str(target["library"]), str(target["item"]))
    if not owner_link_bound(connection, case.review_case_id) or (
        case_level_unreconciled(connection, case.review_case_id)
    ):
        return
    try:
        offer = current_offer(
            case, current_level_offer(connection, case.review_case_id)
        )
    except ReviewCaseValueError:
        return
    episode = case_episode(connection, case.review_case_id)
    rows = connection.execute(
        _UNCHECKED_SQL.format(
            settled=(
                "outcome.outcome NOT IN ("
                + ",".join(f"'{value}'" for value in sorted(PROVISIONAL_CARRY_OUTCOMES))
                + ")"
            )
            if retry
            else "1"
        ),
        {
            "case": case.review_case_id,
            "episode": episode,
            "connection": item[0],
            "library": item[1],
            "item": item[2],
        },
    ).fetchall()
    for row in rows:
        _check_answer(
            connection, case, offer, item, episode, at, (carry, authored), row
        )


def _offers_decision(
    connection: sqlite3.Connection, case: ReviewCase, destination: str
) -> bool:
    """Whether ``case`` offers the owner a decision on the field."""
    return bool(
        connection.execute(
            "SELECT has_owner_decision_actions FROM review_case_field_facts "
            "WHERE review_case_id=? AND destination=?",
            (case.review_case_id, destination),
        ).fetchone()
        == (1,)
    )


_GIVEN_ON_SQL = (
    "SELECT decision.document,given.document FROM human_decisions decision "
    "JOIN review_cases given USING(review_case_id) WHERE decision.decision_id="
)


def _asked_offer_part(
    connection: sqlite3.Connection,
    case: ReviewCase,
    offer: tuple[dict[str, object], ...],
    destination: str,
    stored: str | None,
    answer_id: str,
    *,
    offered: bool,
) -> str | None:
    """The offer half the answer keeps, as ``case``'s question for the field is
    compared with it (`asked_offer_part`). A field that offers no choice has
    nothing to compare, so Book matching asks nothing there."""
    if stored is None or destination not in LEVEL_COMBINATION_DESTINATIONS:
        return stored
    given = _given_offer(connection, answer_id, destination) if offered else None
    if given is None:
        return asked_offer_part(stored, offer, destination, None, level_changed=False)
    asked, level = given
    return asked_offer_part(
        stored,
        offer,
        destination,
        asked,
        level_changed=level is not reconciled_level(connection, case.review_case_id),
    )


def _given_offer(
    connection: sqlite3.Connection, answer_id: str, destination: str
) -> tuple[tuple[dict[str, object], ...], WorkIdentityLevel | None] | None:
    """The offer an owner's answer was given in and its Book matching level,
    None where Book matching has changed that offer on its own case since.
    None as a whole where the case is no longer stored.

    A case keeps the offer of every level it was read at, and the answer the
    digest of the one it answered. An answer carried onto a field that offered
    no choice was offered nothing there, so the first case still stored that
    holds the same answer, its root's or a carried one, is read instead."""
    row = connection.execute(_GIVEN_ON_SQL + "?", (answer_id,)).fetchone()
    if row is None:
        return None
    decision = HumanDecision.from_json(row[0])
    given = _offer_answered(connection, decision, ReviewCase.from_json(row[1]))
    if decision.carried_from is not None and not offers_choice(given[0], destination):
        row = connection.execute(
            _GIVEN_ON_SQL + "?1 OR decision.carried_from=?1 "
            "ORDER BY decision.ordinal LIMIT 1",
            (decision.carried_from,),
        ).fetchone()
        given = _offer_answered(
            connection, HumanDecision.from_json(row[0]), ReviewCase.from_json(row[1])
        )
    return given


def _offer_answered(
    connection: sqlite3.Connection, decision: HumanDecision, case: ReviewCase
) -> tuple[tuple[dict[str, object], ...], WorkIdentityLevel | None]:
    """The offer of ``case`` that ``decision`` answered, with the level it is
    current at, None where another offer is current there now."""
    current = current_offer(case, current_level_offer(connection, case.review_case_id))
    answered = decision.offered_alternatives_digest
    if answered == offer_digest(current, decision.destination):
        return current, reconciled_level(connection, case.review_case_id)
    earlier = (
        case.proposals,
        *(
            current_offer(case, document)
            for document in stored_level_offer_documents(
                connection, case.review_case_id
            )
        ),
    )
    return next(
        (
            value
            for value in earlier
            if answered == offer_digest(value, decision.destination)
        ),
        current,
    ), None


def _chosen_target(destination: str, document: object) -> str | None:
    """The target half the library shows once it holds the chosen value of
    ``document``, or None where the answer chose none or none can be written."""
    if type(document) is not str:
        return None
    try:
        chosen = project_decision_value(destination, json.loads(document))
    except (FieldEffectError, ValueError):
        return None
    return value_target_part(destination, (chosen,))


def _landed_series_target(
    case: ReviewCase, written: tuple[object] | None
) -> str | None:
    """The target half of the series ``case`` read, where they are the ones
    the answer wrote in Audiobookshelf's own order and capitals (#3074)."""
    fields = case.target.get("fields")
    field = next(
        (
            value
            for value in (fields if type(fields) is list else ())
            if type(value) is dict and value.get("destination") == "series"
        ),
        None,
    )
    if (
        written is None
        or field is None
        or field.get("state") != "value"
        or not series_landed(written[0], field.get("value"))
    ):
        return None
    return target_part("series", field)


def _check_answer(
    connection: sqlite3.Connection,
    case: ReviewCase,
    offer: tuple[dict[str, object], ...],
    item: tuple[str, str, str],
    episode: int,
    at: int,
    recorders: tuple[CarryRecorder, AuthoredCarry],
    row: tuple[object, ...],
) -> None:
    """One field's check in its own savepoint (ADR-0108, steps 0 to 5)."""
    destination, answer_id, existing = str(row[0]), str(row[2]), row[9]
    key: ItemKey = (*item, destination)
    human = row[1] == "human"
    offered = not human or _offers_decision(connection, case, destination)
    connection.execute("SAVEPOINT question_check")
    try:
        plan, written = _chain_plan(connection, answer_id, destination)
        unchanged = connection.execute(
            _UNCHANGED_TARGET_SQL, (answer_id, answer_id)
        ).fetchone()
        answer = CheckedAnswer(
            destination=destination,
            source=cast("Literal['human', 'authored_description']", row[1]),
            outcome=str(row[3]),
            pinned=bool(row[4]),
            carry_eligible=bool(row[5]),
            resume=resume_state(connection, key),
            plan=plan,
            written=written,
            corrective=bool(row[8]),
            offer_digest=_asked_offer_part(
                connection,
                case,
                offer,
                destination,
                cast("str | None", row[6]),
                answer_id,
                offered=offered,
            ),
            seen_target_digest=cast("str | None", row[7]),
            unchanged_target=(
                _landed_series_target(case, written)
                if destination == "series"
                else None
                if unchanged is None
                else unchanged[0]
            ),
            read_during_write=existing == "deferred",
            chosen_target_digest=(
                None if offered else _chosen_target(destination, row[11])
            ),
            handed_back=bool(row[12]),
        )
        carry, authored = recorders
        question: DecisionQuestion | None = None
        if row[10]:
            # Its own case: it stands while it may write, and is otherwise
            # no longer the case's question, after steps 0 to 2 (#2175).
            if authored.chosen_description_writes(answer_id):
                connection.execute("RELEASE question_check")
                return
            step = check_question(answer, None, False)
        else:
            question, actionable = (
                (case_question(case, offer, destination), offered)
                if human
                # Given against the advice request, and offered wherever
                # advice can be chosen (`_description_choosable`), a field
                # every source repeats included.
                else authored.carry_question(case, answer.offer_digest)
            )
            step = check_question(answer, question, actionable)
        outcome = step.outcome
        if outcome is None or outcome == existing:
            connection.execute("RELEASE question_check")
            return
        carried: str | None = None
        if step.close_resume:
            close_resume_over_answer(connection, key, at)
        if outcome == "carried":
            # A carried step has the question and the halves it compared.
            if question is None or answer.offer_digest is None:
                raise _Transient
            expected = DecisionQuestion(answer.offer_digest, question.target_part)
            connection.execute("SAVEPOINT question_carry")
            try:
                carried = (
                    authored.record_carried_description(
                        case, answer_id, expected, episode, at
                    )
                    if answer.source == "authored_description"
                    else carry(
                        case, offer, answer_id, expected, step.written, episode, at
                    )
                )
            except HumanDecisionError as error:
                connection.execute("ROLLBACK TO question_carry")
                connection.execute("RELEASE question_carry")
                refused = carry_refusal_outcome(str(error))
                if refused is None:
                    raise _Transient from error
                outcome = refused
            else:
                connection.execute("RELEASE question_carry")
        record_carry_outcome(
            connection,
            key,
            answer_id=answer_id,
            review_case_id=case.review_case_id,
            episode=episode,
            outcome=outcome,
            carried_decision_id=carried,
            checked_at=at,
        )
        connection.execute("RELEASE question_check")
    except (
        _Transient,
        sqlite3.Error,
        MetadataReportError,
        ValueError,
        TypeError,
        KeyError,
    ):
        # A store refusal or a transient refusal of the carried row: no row,
        # nothing of this field kept; the retry checks it again (contract T6).
        connection.execute("ROLLBACK TO question_check")
        connection.execute("RELEASE question_check")


# The book's record answers with a value still to write, for the work `?`,
# `?`, `?`: an owner's choice, or a keep that goes back on an earlier write,
# unpinned, not yet written and not handed back, as (field, answer, whether
# it carries, seen target, chosen value, whether it is a keep).
_WAITING_CHOICES_SQL = (
    "SELECT record.destination,record.answer_id,record.carry_eligible,"
    "record.seen_target_digest,record.value_document,"
    "record.outcome='keep_current' FROM owner_field_answers record "
    "JOIN human_decisions decision ON decision.decision_id=record.answer_id "
    "WHERE record.connection_name=? AND record.library_name=? "
    "AND record.item_id=? AND record.source='human' "
    "AND record.pin_fingerprint IS NULL AND record.destination<>'cover' "
    "AND (record.outcome IN ('accept','owner_entered') "
    "OR (record.outcome='keep_current' "
    "AND json_extract(decision.document,'$.follows') IS NOT NULL)) "
    "AND (record.carry_eligible=1 OR NOT "
    + handed_back_sql("record")
    + f") AND NOT {answer_written_sql('record.answer_id')}"
)


def waiting_choice_keeps_case(
    connection: sqlite3.Connection, case: ReviewCase, item: tuple[str, str, str]
) -> bool:
    """Whether an owner's choice still to be written needs ``case``, which
    offers nothing to decide: its question check carries the choice, so it is
    written once writing is allowed, or asks the field again (#3013). A field
    on Ignore is never asked, so there only a choice the check will write
    counts (#2721): its write is not stopped for the owner, its value can be
    written, and the library still holds the value the owner saw."""
    for destination, answer, carries, seen, value, keeps in connection.execute(
        _WAITING_CHOICES_SQL, item
    ).fetchall():
        field = str(destination)
        proposal = next(
            (value for value in case.proposals if value["destination"] == field), None
        )
        if proposal is None:
            continue
        chosen = _chosen_target(field, value)
        target = case_target_part(case, field)
        # The library already holds it: nothing to write and nothing to ask.
        if chosen == target:
            continue
        if not policy_ignored_proposal(proposal) or (
            carries
            and not keeps
            and chosen is not None
            and seen == target
            and _chain_plan(connection, answer, field)[0] != "stopped"
        ):
            return True
    return False


class _Transient(Exception):
    """The carried row was refused for a reason a retry may not meet again."""


# The book's published current case, where the record's answer of a field
# was given on another case or episode, or is a cover answer, which its own
# case checks once its comparison is replaced (#2289), or is an owner's chosen
# description its own case left provisional (#2175), and the check has no
# final outcome there; `{answers}` joins the record to the case, `{scope}`
# narrows it.
_RETRY_CASES_SQL = (
    "SELECT DISTINCT lineage.review_case_id FROM {answers} "
    "ON lineage.connection_name=record.connection_name "
    "AND lineage.library_name=record.library_name AND lineage.item_id=record.item_id "
    "JOIN current_review_packages package ON package.connection_name=lineage.connection_name "
    "AND package.library_name=lineage.library_name AND package.item_id=lineage.item_id "
    "AND package.proposal_set_id=lineage.proposal_set_id "
    "AND package.report_id=lineage.report_id "
    "AND package.review_case_id=lineage.review_case_id "
    "AND package.checkpoint=lineage.checkpoint "
    "WHERE lineage.review_case_id IS NOT NULL "
    "AND record.pin_fingerprint IS NULL AND record.outcome<>'pin' "
    "AND NOT (record.destination<>'cover' "
    "AND record.review_case_id=lineage.review_case_id AND record.episode="
    "COALESCE((SELECT episode.decision_floor FROM review_case_episodes episode "
    "WHERE episode.review_case_id=lineage.review_case_id),0) "
    "AND NOT (record.source='authored_description' AND NOT "
    + answer_written_sql("record.answer_id")
    + " AND EXISTS (SELECT 1 "
    "FROM carry_outcomes own WHERE own.answer_id=record.answer_id "
    "AND own.review_case_id=record.review_case_id "
    "AND own.episode=record.episode AND own.outcome IN ({provisional})))) "
    "AND NOT EXISTS (SELECT 1 FROM carry_outcomes outcome "
    "WHERE outcome.answer_id=record.answer_id "
    "AND outcome.review_case_id=lineage.review_case_id "
    "AND outcome.episode=COALESCE((SELECT episode.decision_floor "
    "FROM review_case_episodes episode "
    "WHERE episode.review_case_id=lineage.review_case_id),0) "
    "AND outcome.outcome NOT IN ({provisional})) {scope} "
    "ORDER BY lineage.review_case_id"
)


def retry_cases(
    connection: sqlite3.Connection,
    library: tuple[str, str] | None,
    *,
    provisional_only: bool,
) -> tuple[str, ...]:
    """The published current cases the question check still owes an outcome
    on: a refused or never-run check, or, with ``provisional_only``, only a
    provisional outcome waiting for its Resume or plan (ADR-0108). A cover
    is listed only for a provisional outcome, and not once it is written:
    its comparison runs its check otherwise (#2240)."""
    provisional = ",".join(f"'{value}'" for value in sorted(PROVISIONAL_CARRY_OUTCOMES))
    answers = "owner_field_answers record JOIN current_review_case_lineages lineage"
    scope = ""
    parameters: tuple[str, ...] = ()
    if library is not None:
        scope += "AND record.connection_name=? AND record.library_name=? "
        parameters = library
    if provisional_only:
        # Each pass of the write loop asks this and mostly nothing waits, so
        # it starts from the waiting outcomes, each with its one case. SQLite
        # would walk every answer, or a library's every work, instead: CROSS
        # JOIN and INDEXED BY keep it from that (#2467).
        answers = (
            "carry_outcomes waiting CROSS JOIN current_review_case_lineages lineage "
            "INDEXED BY current_review_case_lineages_case "
            "CROSS JOIN owner_field_answers record"
        )
        scope += (
            "AND waiting.answer_id=record.answer_id "
            "AND waiting.review_case_id=lineage.review_case_id "
            f"AND waiting.outcome IN ({provisional}) "
            "AND (record.destination<>'cover' OR NOT "
            + answer_written_sql("record.answer_id")
            + ")"
        )
    else:
        scope += "AND record.destination<>'cover'"
    return tuple(
        str(row[0])
        for row in connection.execute(
            _RETRY_CASES_SQL.format(
                answers=answers, provisional=provisional, scope=scope
            ),
            parameters,
        )
    )


def final_outcomes(
    connection: sqlite3.Connection, review_case_id: str
) -> tuple[int, int]:
    """How many answers have their final outcome on the case, a cover's
    included, and how many of them ask again. A final outcome is kept, so a
    retry that settles an answer adds one."""
    provisional = ",".join(f"'{value}'" for value in sorted(PROVISIONAL_CARRY_OUTCOMES))
    final, asked_again = connection.execute(
        "SELECT count(*),count(nullif(outcome,'carried')) FROM carry_outcomes "
        f"WHERE review_case_id=? AND outcome NOT IN ({provisional})",
        (review_case_id,),
    ).fetchone()
    return int(final), int(asked_again)


__all__ = [
    "AuthoredCarry",
    "CarryRecorder",
    "check_case_answers",
    "final_outcomes",
    "retry_cases",
]
