"""The cover check run over the store (ADR-0108 amendment, decision 7; #2154).

A cover the owner chose and has not had written is kept across a new reading
of its work, as across a regeneration, whose run keeps its pointer: each new
case of the work checks it at its first complete comparison (#2240), as does
the case it was chosen on once that comparison is replaced, after a reviewer
change for one (#2289).
`check_cover_answer` runs inside the comparison's own transaction, before
Automatic's admission, and writes the answer's `carry_outcomes` row: `carried`
where the comparison offers the same picture, by its transport digest, over
the cover the owner chose it over (by the bytes Audiobookshelf served, as
the reading they chose on recorded them, or by its file once that reading is
gone), and the carried decision, formed by the decision store's recorder, moves the
pointer to its own owner selection; otherwise the cover is asked again on the
case, with the pointer kept and settling nothing there. While a write of the
answer is under way or a Resume over it is open, or after a published case's
check was refused for a reason that may pass, the row is provisional and the
schedule's retry runs the check again (`retry_cases`). A case is skipped once
it has a final outcome row for the answer, so a later comparison of the same
case is not checked again for it, while a later new case of the work is; a
carried answer is the record's answer then, and is checked in its turn.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from typing import Final, cast

from mechanical_librarian.adapters.persistence.level_reconciliation import (
    case_level_unreconciled,
    current_level_offer,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    answer_written_sql,
    case_episode,
    close_resume_over_answer,
    resume_state,
)
from mechanical_librarian.adapters.persistence.owner_links import owner_link_bound
from mechanical_librarian.adapters.persistence.question_check import (
    record_carry_outcome,
)
from mechanical_librarian.adapters.persistence.question_check_runner import (
    _chain_plan,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.cover_evidence import CoverSourceKind
from mechanical_librarian.domain.human_decision import HumanDecisionError
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.owner_field_answer import ItemKey
from mechanical_librarian.domain.question_check import (
    PROVISIONAL_CARRY_OUTCOMES,
    CarryOutcome,
    CheckedCover,
    carry_refusal_outcome,
    check_cover_question,
    offered_cover,
)
from mechanical_librarian.domain.review_case import (
    ReviewCase,
    ReviewCaseValueError,
    current_offer,
)

# The decision store's recorder of a carried cover, as
# `SQLiteDecisionRepository.record_carried_cover` forms it inside the check's
# savepoint: the case, its current offer, the record's answer, the
# comparison, the offered picture (artifact id and transport digest), the
# confirmation, whether the root selection took the cover over, the episode
# and the time. Returns the carried decision's id.
CoverCarrier = Callable[
    [
        ReviewCase,
        tuple[dict[str, object], ...],
        str,
        str,
        tuple[str, str],
        dict[str, object],
        bool,
        int,
        int,
    ],
    str,
]

# The answer `record` has a final outcome on the case and episode.
_SETTLED_SQL = (
    "EXISTS (SELECT 1 FROM carry_outcomes outcome "
    "WHERE outcome.answer_id=record.answer_id AND outcome.review_case_id=:case "
    "AND outcome.episode=:episode AND outcome.outcome NOT IN ("
    + ",".join(f"'{value}'" for value in sorted(PROVISIONAL_CARRY_OUTCOMES))
    + "))"
)
# The answer `record` was given on the case and episode, on the comparison
# still current there: the check has nothing to carry it to. One given there
# on a comparison since replaced, by a reviewer change for one, is owed as an
# answer from another case is (#2289). Its reads are keyed.
_ANSWERED_HERE_SQL = (
    "(record.review_case_id=:case AND record.episode=:episode "
    "AND selection.consideration_id IS (SELECT current.consideration_id "
    "FROM current_cover_considerations current "
    "WHERE current.review_case_id=:case))"
)
# The work's record cover answer that the check still owes the case: an
# accept not yet written, not answered here (`_ANSWERED_HERE_SQL`), with no
# final outcome on the case and episode; with the case's document, its chosen
# picture's digest, whether it took the cover over, whether its owner
# confirmed an unverified match, its provisional outcome there, the
# comparison it was chosen on and the work as read then. Bound by the
# comparison's case and that case's episode.
_OWED_SQL = (
    "SELECT record.answer_id,record.connection_name,record.library_name,"
    "record.item_id,record.carry_eligible,review.document,"
    "selection.transport_sha256,selection.cover_took_over,"
    "json_extract(selection.document,'$.confirmation.confirm_unverified_match') "
    "IS 1,(SELECT waiting.outcome FROM carry_outcomes waiting "
    "WHERE waiting.answer_id=record.answer_id AND waiting.review_case_id=:case "
    "AND waiting.episode=:episode),selection.consideration_id,"
    "json_extract(selection.document,'$.target') "
    "FROM current_review_case_lineages lineage "
    "JOIN review_cases review ON review.review_case_id=lineage.review_case_id "
    "JOIN owner_field_answers record ON record.connection_name=lineage.connection_name "
    "AND record.library_name=lineage.library_name "
    "AND record.item_id=lineage.item_id AND record.destination='cover' "
    "JOIN owner_cover_selections selection "
    "ON selection.selection_id=record.cover_selection_id "
    "WHERE lineage.review_case_id=:case AND record.outcome='accept' "
    "AND NOT " + _ANSWERED_HERE_SQL + " "
    "AND NOT " + answer_written_sql("record.answer_id") + " AND NOT " + _SETTLED_SQL
)
# Whether the case may owe the check a cover answer: `_OWED_SQL`'s terms
# that are keyed reads (the case's lineage, the work's record cover row by
# its key and the outcome by its key), without the written test, whose carry
# chains read every human decision.
# Every row `_OWED_SQL` returns satisfies it, so a case it finds nothing for
# owes nothing (#2154).
_MAY_OWE_SQL = (
    "SELECT 1 FROM current_review_case_lineages lineage "
    "JOIN owner_field_answers record ON record.connection_name=lineage.connection_name "
    "AND record.library_name=lineage.library_name "
    "AND record.item_id=lineage.item_id AND record.destination='cover' "
    "JOIN owner_cover_selections selection "
    "ON selection.selection_id=record.cover_selection_id "
    "WHERE lineage.review_case_id=:case AND record.outcome='accept' "
    "AND NOT " + _ANSWERED_HERE_SQL + " AND NOT " + _SETTLED_SQL
)
# Whether the case is its work's published one, as `retry_cases` reads it.
_PUBLISHED_SQL = (
    "SELECT EXISTS (SELECT 1 FROM current_review_packages WHERE review_case_id=?)"
)
# The work's current cover selection, the owner's or Automatic's, as the
# carried choice's confirmation expects it.
_CURRENT_SELECTION_SQL = " UNION ALL ".join(
    f"SELECT current.selection_id FROM {kind}_cover_pointers current "
    "WHERE current.connection_name=? AND current.library_name=? AND current.item_id=?"
    for kind in ("owner", "automatic")
)


def check_cover_answer(
    connection: sqlite3.Connection,
    consideration: Mapping[str, object],
    carry: CoverCarrier,
    at: int,
) -> None:
    """Check the record's cover answer against ``consideration``, a
    comparison just recorded or admitted again, inside the caller's
    transaction (ADR-0108 amendment, decision 7).

    Only the case's current comparison made with no provider fetching is
    complete enough to read, and only on its work's current case. The check
    has its own savepoint: a store refusal, or a refusal of the carried row
    a later check may not meet, undoes it and puts the check off
    (`put_off_refused_check`); any other refusal is `invalid`.
    """
    case_id = consideration.get("review_case_id")
    if consideration.get("provider_fetching") is not False or type(case_id) is not str:
        return
    if connection.execute(
        "SELECT 1 FROM current_cover_considerations "
        "WHERE review_case_id=? AND consideration_id=?",
        (case_id, consideration.get("consideration_id")),
    ).fetchone() is None or not owner_link_bound(connection, case_id):
        return
    episode = case_episode(connection, case_id)
    # Keyed reads first: a case that owes nothing, its final outcome already
    # recorded included, never reaches the written test's decision history.
    if not _may_owe(connection, case_id, episode):
        return
    row = connection.execute(
        _OWED_SQL, {"case": case_id, "episode": episode}
    ).fetchone()
    if row is None or case_level_unreconciled(connection, case_id):
        return
    answer_id = str(row[0])
    key: ItemKey = (str(row[1]), str(row[2]), str(row[3]), "cover")
    connection.execute("SAVEPOINT cover_question_check")
    try:
        plan, _written = _chain_plan(connection, answer_id, "cover")
        case = ReviewCase.from_json(str(row[5]))
        answer = CheckedCover(
            resume=resume_state(connection, key),
            carry_eligible=bool(row[4]),
            plan=plan,
            transport_sha256=cast("str | None", row[6]),
            confirmed_unverified=bool(row[8]),
            chosen_over=_served_cover(connection, str(row[10])),
            cover_file_same=_cover_file(json.loads(str(row[11])))
            == _cover_file(case.target),
        )
        candidates = cast(
            "list[Mapping[str, object]]", consideration.get("candidates") or []
        )
        served = _served_cover(connection, str(consideration["consideration_id"]))
        if served is None:
            raise MetadataReportError("cover comparison report is unavailable")
        step = check_cover_question(answer, candidates, served[0])
        outcome: CarryOutcome | None = step.outcome
        if outcome is None or outcome == row[9]:
            connection.execute("RELEASE cover_question_check")
            return
        if step.close_resume:
            close_resume_over_answer(connection, key, at)
        carried: str | None = None
        if outcome == "carried":
            outcome, carried = _carry(
                connection,
                case,
                consideration,
                (answer_id, key),
                (answer, bool(row[7])),
                carry,
                (episode, at),
            )
        record_carry_outcome(
            connection,
            key,
            answer_id=answer_id,
            review_case_id=case_id,
            episode=episode,
            outcome=outcome,
            carried_decision_id=carried,
            checked_at=at,
        )
        connection.execute("RELEASE cover_question_check")
    except CHECK_REFUSALS:
        connection.execute("ROLLBACK TO cover_question_check")
        connection.execute("RELEASE cover_question_check")
        put_off_refused_check(connection, case_id, at)


def _served_cover(
    connection: sqlite3.Connection, consideration_id: str
) -> tuple[str | None] | None:
    """What Audiobookshelf served as the work's cover for the reading that
    comparison ``consideration_id`` compared: ``(digest,)``, the SHA-256 of
    the bytes, decoded or refused, as a cover write binds them
    (`cover_pre_value`), None in it where none were served; None where the
    comparison is no longer stored, as after `regenerate-derived`, which
    keeps an owner's choice and not the comparison it was made on."""
    row = connection.execute(
        "SELECT report.document FROM cover_considerations consideration "
        "JOIN metadata_reports report ON report.report_id=consideration.report_id "
        "WHERE consideration.consideration_id=?",
        (consideration_id,),
    ).fetchone()
    if row is None:
        return None
    report = MetadataReport.from_json(str(row[0]))
    return (
        next(
            (
                source.bytes_digest
                for source in report.cover_sources
                if source.kind is CoverSourceKind.ABS
            ),
            None,
        ),
    )


def _cover_file(target: object) -> object:
    """The cover field of ``target``, a work as read: the cover file
    Audiobookshelf names, by its path's digest, and its state; None where
    ``target`` names none."""
    fields = target.get("fields") if isinstance(target, Mapping) else None
    if not isinstance(fields, list):
        return None
    return next(
        (
            field
            for field in fields
            if isinstance(field, Mapping) and field.get("destination") == "cover"
        ),
        None,
    )


def put_off_refused_check(
    connection: sqlite3.Connection, case_id: str, at: int
) -> None:
    """Leave the cover answer a refused check still owes the case `deferred`,
    so the schedule's retry checks it again (`retry_cases`): the case's next
    comparison or publication may be months away (#2246).

    Only on a published case. Before that the refusal is the missing package,
    and publication checks again. A row the case already has stays as it is,
    so a refusal that repeats writes nothing. Where the row cannot be written
    the answer stays owed without one, and the caller's work goes on, unless
    the fault ended the transaction that work is in."""
    try:
        if not connection.execute(_PUBLISHED_SQL, (case_id,)).fetchone()[0]:
            return
        episode = case_episode(connection, case_id)
        row = connection.execute(
            _OWED_SQL, {"case": case_id, "episode": episode}
        ).fetchone()
        if row is None or row[9] is not None:
            return
        record_carry_outcome(
            connection,
            (str(row[1]), str(row[2]), str(row[3]), "cover"),
            answer_id=str(row[0]),
            review_case_id=case_id,
            episode=episode,
            outcome="deferred",
            carried_decision_id=None,
            checked_at=at,
        )
    except CHECK_REFUSALS:
        if not connection.in_transaction:
            raise


def _carry(
    connection: sqlite3.Connection,
    case: ReviewCase,
    consideration: Mapping[str, object],
    answer: tuple[str, ItemKey],
    checked: tuple[CheckedCover, bool],
    carry: CoverCarrier,
    when: tuple[int, int],
) -> tuple[CarryOutcome, str | None]:
    """Form the carried cover in its own savepoint: `carried` and its id, or
    `invalid` where the recorder refused it for good. A refusal a later
    comparison may not meet raises `_Transient`."""
    (answer_id, key), (cover, took_over), (episode, at) = answer, checked, when
    assert cover.transport_sha256 is not None
    match = offered_cover(
        cast("list[Mapping[str, object]]", consideration["candidates"]),
        cover.transport_sha256,
    )
    assert match is not None
    current = connection.execute(_CURRENT_SELECTION_SQL, key[:3] * 2).fetchone()
    offer = current_offer(case, current_level_offer(connection, case.review_case_id))
    connection.execute("SAVEPOINT cover_carry")
    try:
        carried = carry(
            case,
            offer,
            answer_id,
            str(consideration["consideration_id"]),
            (str(match["artifact_id"]), cover.transport_sha256),
            {
                "expected_selection_id": None if current is None else current[0],
                "confirm_unverified_match": cover.confirmed_unverified,
            },
            took_over,
            episode,
            at,
        )
    except HumanDecisionError as error:
        connection.execute("ROLLBACK TO cover_carry")
        connection.execute("RELEASE cover_carry")
        refused = carry_refusal_outcome(str(error))
        if refused is None:
            raise _Transient from error
        return refused, None
    connection.execute("RELEASE cover_carry")
    return "carried", carried


class _Transient(Exception):
    """The carried cover was refused for a reason a later comparison of the
    case may not meet again."""


# What the check treats as a refusal: a carry a later check may meet, a
# store refusal, or evidence that does not read. Each writes nothing, so the
# answer stays owed; anything else is a defect and propagates.
CHECK_REFUSALS: Final = (
    _Transient,
    sqlite3.Error,
    MetadataReportError,
    ReviewCaseValueError,
    ValueError,
    TypeError,
    KeyError,
)


def cover_answer_owed(connection: sqlite3.Connection, review_case_id: str) -> bool:
    """Whether case `review_case_id` may owe the check a cover answer, by
    keyed reads alone (`_MAY_OWE_SQL`): where it owes none, the check reads
    no comparison."""
    return _may_owe(
        connection, review_case_id, case_episode(connection, review_case_id)
    )


def _may_owe(connection: sqlite3.Connection, case_id: str, episode: int) -> bool:
    return (
        connection.execute(
            _MAY_OWE_SQL, {"case": case_id, "episode": episode}
        ).fetchone()
        is not None
    )


__all__ = [
    "CHECK_REFUSALS",
    "CoverCarrier",
    "check_cover_answer",
    "cover_answer_owed",
    "put_off_refused_check",
]
