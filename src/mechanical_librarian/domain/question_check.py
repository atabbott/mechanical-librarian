"""The question check's steps for one record answer (ADR-0108, "The question check").

At the first projection of a book's case or episode that is not the record
answer's, each text field and the description with a record row is checked
once: carried when the new case asks the same question, otherwise asked again
or left for a retry. `check_question` is steps 0 to 5 over plain values the
store reads from the ledger and the staged case; it writes nothing. Pinned and
pin-only answers and covers are skipped with no outcome (contract T6).

A cover the owner chose and that is not yet written is checked instead when
the first complete comparison of each new case is recorded
(`check_cover_question`, #2154, #2240): it stands only where that comparison
offers the same picture, by its transport digest, over the cover the owner
chose it over, and is asked again otherwise.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from mechanical_librarian.domain.decision_question import (
    DecisionQuestion,
    value_target_part,
)
from mechanical_librarian.domain.human_decision import (
    VALUE_OUTCOMES,
    manual_cover_eligible,
)

# `resume_pending` and `deferred` are provisional, replaced by the retry's
# outcome; every other outcome is final.
CARRY_OUTCOMES: Final = (
    "carried",
    "resume_pending",
    "deferred",
    "asked_again",
    "question_changed",
    "target_changed",
    "invalid",
)
PROVISIONAL_CARRY_OUTCOMES: Final = frozenset({"resume_pending", "deferred"})
# Refusals of the carried row that a retry of the same check may not see
# again: the case moved, a decision landed, the link or the offer changed,
# or the comparison's evidence could not be read just then (`unavailable`:
# a provider-fetching probe or artifact read failed, or the store has no
# cover validation bound). Any other refusal of the constructor is final
# (contract T6, Q11).
_TRANSIENT_REFUSALS: Final = frozenset(
    {"stale", "already_decided", "link_changed", "offer_changed", "unavailable"}
)

CarryOutcome = Literal[
    "carried",
    "resume_pending",
    "deferred",
    "asked_again",
    "question_changed",
    "target_changed",
    "invalid",
]


@dataclass(frozen=True, slots=True)
class CheckedAnswer:
    """The record answer as the check reads it.

    ``resume`` is the field's open request: none, open, or open with a
    failure as its latest event. ``plan`` is the carry chain's plan state
    that matters: one in flight (planned, claimed, applying, reconciling,
    retryable, or stale for its connection), one stopped for the owner, or
    neither. ``written`` holds the projected value a verified plan or a
    no-change row of the chain put in the field (None inside for a clear).
    ``corrective`` marks a keep that goes back on an earlier write.
    ``unchanged_target`` is the target an owner description's no-change row
    found already holding its text, where that is how its chain is written:
    the description comparison ignores spacing and case, so it is expected
    too (#2153). For a series it is the reading that holds the written list in
    the library's own order and capitals (#3074). ``read_during_write`` marks a check put off on this case
    because a write of the chain was under way when the case was read: that
    reading may still show the value the write replaced (#2695).
    ``chosen_target_digest`` is the target the library shows once it holds
    the chosen value itself, and ``handed_back`` marks an answer the owner
    withdrew or gave up with a Resume that did not finish (#3013).
    """

    destination: str
    source: Literal["human", "authored_description"]
    outcome: str
    pinned: bool
    carry_eligible: bool
    resume: Literal["none", "open", "failed"]
    plan: Literal["none", "in_flight", "stopped"]
    written: tuple[object] | None
    corrective: bool
    offer_digest: str | None
    seen_target_digest: str | None
    unchanged_target: str | None = None
    read_during_write: bool = False
    chosen_target_digest: str | None = None
    handed_back: bool = False

    @property
    def write_owed(self) -> bool:
        """Whether the owner's answer still has a value to write: a choice,
        or a keep that goes back on an earlier write, not yet written and
        not handed back."""
        return (
            self.written is None
            and not self.handed_back
            and self.resume != "failed"
            and (self.outcome in VALUE_OUTCOMES or self.corrective)
        )


@dataclass(frozen=True, slots=True)
class QuestionStep:
    """What the check does for one answer.

    ``outcome`` None skips the answer with no row. ``close_resume`` closes a
    failed Resume as superseded and clears carry eligibility, in the same
    transaction (step 0). A ``carried`` step forms the carried row, `settled`
    when ``written``.
    """

    outcome: CarryOutcome | None
    close_resume: bool = False
    written: bool = False


def check_question(
    answer: CheckedAnswer,
    question: DecisionQuestion | None,
    actionable: bool,
) -> QuestionStep:
    """Steps 0 to 5 for ``answer`` against the new case's ``question`` of the
    field (None where the case offers no such field) and whether the case
    offers the owner a decision there.

    Where it offers none, `question_changed` says the owner's answer settles
    the field, and any other outcome that does not carry it says its write
    was lost, so the field asks again all the same (#3013)."""
    if answer.destination == "cover" or answer.pinned or answer.outcome == "pin":
        return QuestionStep(None)
    unoffered = answer.source == "human" and (question is None or not actionable)
    asks: CarryOutcome = (
        "question_changed" if unoffered and not answer.write_owed else "asked_again"
    )
    # 0. An open Resume holds the field; a failed one hands it back.
    if answer.resume == "open":
        return QuestionStep("resume_pending")
    if answer.resume == "failed":
        return QuestionStep(asks, close_resume=True)
    # 1. Withdrawn, retired, superseded by Book matching, or handed back.
    if not answer.carry_eligible:
        return QuestionStep(asks)
    # 2. A write of the answer is still under way.
    if answer.plan == "in_flight":
        return QuestionStep("deferred")
    # 5. An authored description chosen before its question was kept has
    # no question to compare (ledger format 3, #2153).
    if answer.source == "authored_description" and answer.offer_digest is None:
        return QuestionStep("asked_again")
    if unoffered:
        return _check_unoffered(answer, question)
    # 3. Same question: the offer part, then the expected target.
    if (
        question is None
        or not actionable
        or answer.offer_digest is None
        or question.offer_part != answer.offer_digest
    ):
        return QuestionStep("question_changed")
    if answer.plan == "stopped":
        return QuestionStep("asked_again")
    expected = (
        answer.seen_target_digest
        if answer.written is None
        else value_target_part(answer.destination, answer.written)
    )
    # A case read while the chain's write was under way may hold the value
    # that write replaced: once it is written, that is expected too (#2695).
    before_write = (
        answer.seen_target_digest
        if answer.read_during_write and answer.written is not None
        else None
    )
    if question.target_part not in {expected, answer.unchanged_target, before_write}:
        return QuestionStep("target_changed")
    # 5. A keep that goes back on a write it never made writes again only
    # where the owner says so.
    if (
        answer.outcome == "keep_current"
        and answer.corrective
        and answer.written is None
    ):
        return QuestionStep("asked_again")
    # 4. Carry.
    return QuestionStep("carried", written=answer.written is not None)


def _check_unoffered(
    answer: CheckedAnswer, question: DecisionQuestion | None
) -> QuestionStep:
    """Steps 3 to 5 where the new case offers nothing to choose, as with a
    field on Ignore (#2721) or one every source agrees on (#3013).

    A choice not yet written is written all the same: there is no offer to
    compare, so only the value in the library must still be the one the
    owner saw. An answer with nothing left to write settles the field: also
    one whose value the library already holds, since a carried row would wait
    for a write that never comes."""
    if question is None or not answer.write_owed:
        return QuestionStep("question_changed")
    if (
        answer.plan == "stopped"
        or answer.outcome not in VALUE_OUTCOMES
        or answer.offer_digest is None
    ):
        return QuestionStep("asked_again")
    if question.target_part == answer.chosen_target_digest:
        return QuestionStep("question_changed")
    if question.target_part == answer.seen_target_digest:
        return QuestionStep("carried")
    return QuestionStep("target_changed")


@dataclass(frozen=True, slots=True)
class CheckedCover:
    """The record's cover answer as the cover check reads it.

    ``resume``, ``carry_eligible`` and ``plan`` are as `CheckedAnswer` holds
    them. ``transport_sha256`` is the chosen picture's digest, copied onto
    its selection when the owner chose it, and None for a Put back or a
    larger copy of the current cover. ``confirmed_unverified`` is whether the
    owner confirmed an unverified match when choosing.

    ``chosen_over`` is what Audiobookshelf served as the cover when the owner
    chose, as the reading they chose on recorded it: ``(digest,)``, the
    SHA-256 of the bytes it served, decoded or refused, or None in it where it
    served none; None where that reading is no longer stored (after
    `regenerate-derived`). ``cover_file_same`` is whether Audiobookshelf names
    the same cover file as when the owner chose, the only fact the record
    itself keeps of that cover.
    """

    resume: Literal["none", "open", "failed"]
    carry_eligible: bool
    plan: Literal["none", "in_flight", "stopped"]
    transport_sha256: str | None
    confirmed_unverified: bool
    chosen_over: tuple[str | None] | None
    cover_file_same: bool


def offered_cover(
    candidates: Sequence[Mapping[str, object]], transport_sha256: str
) -> Mapping[str, object] | None:
    """The comparison's candidate with the same picture: the first offered
    cover with that transport digest, never a retained original."""
    return next(
        (
            candidate
            for candidate in candidates
            if candidate.get("candidate_kind") == "candidate"
            and candidate.get("transport_sha256") == transport_sha256
        ),
        None,
    )


def check_cover_question(
    answer: CheckedCover,
    candidates: Sequence[Mapping[str, object]],
    served: str | None,
) -> QuestionStep:
    """The cover check for ``answer`` against the new case's first complete
    comparison, whose ``candidates`` it reads, and the digest of the cover
    bytes Audiobookshelf ``served`` for that reading, or None where it served
    none (ADR-0108 amendment, decision 7). Only the same picture over the same current cover stands; anything
    else asks again, once no Resume is open and no write of it is under way."""
    # 0 to 2, as `check_question`.
    if answer.resume == "open":
        return QuestionStep("resume_pending")
    if answer.resume == "failed":
        return QuestionStep("asked_again", close_resume=True)
    if not answer.carry_eligible:
        return QuestionStep("asked_again")
    if answer.plan == "in_flight":
        return QuestionStep("deferred")
    # A Put back or a larger copy names no picture to offer again.
    if answer.plan == "stopped" or answer.transport_sha256 is None:
        return QuestionStep("asked_again")
    match = offered_cover(candidates, answer.transport_sha256)
    if match is None:
        return QuestionStep("question_changed")
    # Audiobookshelf already shows the picture: nothing to write, and the
    # owner is asked rather than settled (contract Q4).
    if match.get("incumbent") is True:
        return QuestionStep("target_changed")
    if not manual_cover_eligible(match) or (
        match.get("match_state") == "match_not_confirmed"
        and not answer.confirmed_unverified
    ):
        return QuestionStep("question_changed")
    # The cover Audiobookshelf holds is no longer the one the owner chose
    # over, as `check_question` compares the target the owner saw: by the
    # bytes it served, decoded or not, where the reading chosen on is stored,
    # and by its file too where neither reading was served any or that
    # reading is gone (#2332).
    if answer.chosen_over is not None and (served,) != answer.chosen_over:
        return QuestionStep("target_changed")
    if answer.chosen_over in {None, (None,)} and not answer.cover_file_same:
        return QuestionStep("target_changed")
    return QuestionStep("carried")


def carry_refusal_outcome(code: str) -> CarryOutcome | None:
    """The outcome of a carried row the constructor refused with ``code``:
    None for a refusal a retry may not meet again (no row; the retry checks
    again), otherwise `invalid`."""
    return None if code in _TRANSIENT_REFUSALS else "invalid"
