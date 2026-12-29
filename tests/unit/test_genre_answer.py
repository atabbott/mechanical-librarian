"""An answer for a genre name applied to one work's genres (#1347, ADR-0118
decisions 7 and 8, ADR-0085 Amendment 10).

The value is the work's present genres with every value the name covers
replaced, where the first stood, by the answer's genres, or removed. It is
admitted outside the union only beside the answer it was formed from.
"""

from __future__ import annotations

import pytest

from mechanical_librarian.adapters.persistence.genre_answers import write_state
from mechanical_librarian.application.genre_answers import (
    GenreAnswerApplicationRow,
    activity_address,
)
from mechanical_librarian.domain.activity_records import genre_answer_change
from mechanical_librarian.domain.decision_question import DecisionQuestion
from mechanical_librarian.domain.genre_list import (
    MOST_HELD_GENRES,
    GenreAnswer,
    GenreAnswerSkipped,
    apply_genre_answer,
    genre_name_key,
)
from mechanical_librarian.domain.human_decision import (
    OWNER_SUBSET_MAXIMUM,
    HumanDecision,
    HumanDecisionError,
    case_question,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.question_check import carry_refusal_outcome
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.search_fold import search_fold
from tests.support.genre_reports import genre_report


def _answer(name: str, *genres: str) -> GenreAnswer:
    return GenreAnswer(genre_name_key(name), genres)


@pytest.mark.parametrize(
    ("current", "answer", "expected"),
    (
        # Replaced where it stood; nothing else moves.
        (
            ["Drama", "Weird West", "Romance"],
            ("Western",),
            ["Drama", "Western", "Romance"],
        ),
        # Two genres, in the answer's order.
        (
            ["Drama", "Weird West"],
            ("Western", "Horror"),
            ["Drama", "Western", "Horror"],
        ),
        # Several spellings collapse into one insertion at the first.
        (
            ["weird-west", "Drama", "Weird West"],
            ("Western",),
            ["Western", "Drama"],
        ),
        # A genre the work holds in another spelling keeps that spelling.
        (["western", "Weird West"], ("Western",), ["western"]),
        (
            ["Weird West", "horror"],
            ("Western", "Horror"),
            ["Western", "horror"],
        ),
        # Left out: removed.
        (["Drama", "Weird West"], (), ["Drama"]),
    ),
)
def test_the_answer_replaces_the_name_in_place(
    current: list[str], answer: tuple[str, ...], expected: list[str]
) -> None:
    assert list(apply_genre_answer(current, _answer("Weird West", *answer))) == expected


@pytest.mark.parametrize(
    ("current", "answer", "outcome"),
    (
        (["Drama"], ("Western",), "changed"),
        (None, ("Western",), "changed"),
        (["Weird West"], (), "no_other_genre"),
        (["weird west", "Weird-West"], (), "no_other_genre"),
        (
            ["Weird West", *(f"Genre {index}" for index in range(31))],
            ("Western", "Horror"),
            "full",
        ),
    ),
)
def test_a_work_the_answer_cannot_change_is_skipped(
    current: list[str] | None, answer: tuple[str, ...], outcome: str
) -> None:
    with pytest.raises(GenreAnswerSkipped) as skipped:
        apply_genre_answer(current, _answer("Weird West", *answer))
    assert skipped.value.outcome == outcome


def test_thirty_two_genres_still_fit_and_the_bound_is_the_owners() -> None:
    current = ["Weird West", *(f"Genre {index}" for index in range(31))]
    assert len(apply_genre_answer(current, _answer("Weird West", "Western"))) == 32
    assert MOST_HELD_GENRES == OWNER_SUBSET_MAXIMUM == 32


def test_an_uncovered_value_is_never_reordered() -> None:
    """Negative control: a result that moves an uncovered value is not what
    the rule gives, so a value formed that way is refused below."""
    result = apply_genre_answer(
        ["Drama", "Weird West", "Romance"], _answer("Weird West", "Western")
    )
    assert result != ("Western", "Drama", "Romance")
    assert result.index("Drama") < result.index("Romance")


# Sources offer Fantasy and Mystery; the work holds Drama and a name no
# source sends, so "Western" is in no union.
_HELD = ("Drama", "Weird West")


@pytest.fixture
def case() -> ReviewCase:
    report = genre_report(genres=("Fantasy", "Mystery"), current=_HELD)
    return ReviewCase.create(evaluate_report(report), report)


def _proposal_id(case: ReviewCase) -> str:
    return str(
        next(
            value["proposal_id"]
            for value in case.proposals
            if value["destination"] == "genres"
        )
    )


def _decision(
    case: ReviewCase, value: list[str], answer: GenreAnswer | None
) -> HumanDecision:
    return HumanDecision.create(
        case,
        proposal_id=_proposal_id(case),
        target_fingerprint=case.target_fingerprint,
        destination="genres",
        actor="owner",
        outcome="owner_entered",
        selected_value={"kind": "list", "value": value},
        idempotency_key="genre-apply.domain-0001",
        occurred_at=1_000,
        answer=answer,
    )


WESTERN = _answer("Weird West", "Western")


def test_the_union_widens_only_beside_the_answer(case: ReviewCase) -> None:
    decision = _decision(case, ["Drama", "Western"], WESTERN)
    assert decision.selected_value == {"kind": "list", "value": ["Drama", "Western"]}
    decision.validate_new_for(case, answer=WESTERN)
    # The same value with no answer is outside the union.
    with pytest.raises(HumanDecisionError) as unbound:
        _decision(case, ["Drama", "Western"], None)
    assert unbound.value.code == "owner_value_invalid"
    with pytest.raises(HumanDecisionError) as unbound_new:
        decision.validate_new_for(case)
    assert unbound_new.value.code == "owner_value_invalid"
    # The answer with any other value is refused, the reordered one included.
    for value in (["Western", "Drama"], ["Drama", "Western", "Fantasy"], ["Drama"]):
        with pytest.raises(HumanDecisionError) as other:
            _decision(case, value, WESTERN)
        assert other.value.code == "owner_value_invalid"
    # An answer the work's genres do not hold never admits a value.
    with pytest.raises(HumanDecisionError) as uncovered:
        _decision(case, ["Drama", "Western"], _answer("Space Opera", "Western"))
    assert uncovered.value.code == "owner_value_invalid"


def test_an_answer_rides_on_no_other_outcome(case: ReviewCase) -> None:
    with pytest.raises(HumanDecisionError) as refused:
        HumanDecision.create(
            case,
            proposal_id=_proposal_id(case),
            target_fingerprint=case.target_fingerprint,
            destination="genres",
            actor="owner",
            outcome="keep_current",
            selected_value=None,
            idempotency_key="genre-apply.domain-0002",
            occurred_at=1_000,
            answer=WESTERN,
        )
    assert refused.value.code == "invalid"


def test_the_answer_is_not_part_of_the_request(case: ReviewCase) -> None:
    """A decision id keeps its rule: the same request with or without the
    binding forms the same digest, so stored decisions read as before."""
    decision = _decision(case, ["Drama", "Western"], WESTERN)
    stored = HumanDecision.from_json(decision.to_json())
    assert stored == decision
    assert "Weird West" not in decision.to_json()
    stored.validate_for(case)


def _carry(
    case: ReviewCase, original: HumanDecision, answer: GenreAnswer | None
) -> HumanDecision:
    question = case_question(case, case.proposals, "genres")
    assert isinstance(question, DecisionQuestion)
    return HumanDecision.carried(
        case,
        original,
        offer=case.proposals,
        expected=question,
        written=False,
        episode=1,
        occurred_at=2_000,
        answer=answer,
    )


def test_an_unwritten_applied_answer_carries_only_with_its_binding(
    case: ReviewCase,
) -> None:
    """DP1: the question check validates an unwritten owner value again on
    the later case; without the binding the widened value is refused and the
    carry is `invalid`, so the owner's answer would be lost."""
    original = _decision(case, ["Drama", "Western"], WESTERN)
    with pytest.raises(HumanDecisionError) as refused:
        _carry(case, original, None)
    assert refused.value.code == "owner_value_invalid"
    assert carry_refusal_outcome(refused.value.code) == "invalid"
    carried = _carry(case, original, WESTERN)
    assert carried.selected_value == original.selected_value
    assert carried.carried_from == original.decision_id


@pytest.mark.parametrize(
    ("state", "failure", "counted"),
    (
        ("retryable", "connection", "stopped_connection"),
        ("retryable", "circuit_open", "stopped_connection"),
        ("stale", "connection", "stopped_connection"),
        ("retryable", "connection_exhausted", "not_changed"),
        ("stale", "connection_exhausted", "not_changed"),
        ("abandoned", "connection_exhausted", "not_changed"),
        (None, None, "unplanned"),
    ),
)
def test_a_write_counts_as_stopped_only_where_try_again_moves_it(
    state: str | None, failure: str | None, counted: str
) -> None:
    """S-6: a connection whose retries are used up is not stopped, since
    Try again cannot move it; a write not planned yet is left to consent."""
    assert write_state(state, failure, False, True) == counted


def _press(
    name: str, genres: tuple[str, ...] | None, created_at: int
) -> GenreAnswerApplicationRow:
    return GenreAnswerApplicationRow(
        "a" * 64,
        "Books",
        1,
        name,
        name,
        genres,
        "b" * 64,
        3,
        "c" * 64,
        "d" * 64,
        created_at,
    )


@pytest.mark.parametrize(
    ("name", "genres", "expected"),
    (
        ("Weird West", ("Horror",), "Chose Horror for Weird West on"),
        ("Weird West", None, "Chose to remove Weird West from"),
    ),
)
def test_the_activity_search_is_the_press_rows_own_words(
    name: str, genres: tuple[str, ...] | None, expected: str
) -> None:
    """S-8: the words start the change the press's Activity row reads, and
    leave out its count, which moves while the press still runs."""

    address = activity_address(_press(name, genres, 0), 0)
    assert address == {"q": expected, "range_days": 30}
    for chosen, works in ((0, "0 works"), (1, "1 work"), (200, "200 works")):
        change = genre_answer_change(name, genres, chosen)
        assert change.compact == f"{expected} {works}"


@pytest.mark.parametrize("genres", (("G" * 512, "H" * 512), ("G" * 512,), None))
def test_a_change_with_long_names_fits_an_activity_row(
    genres: tuple[str, ...] | None,
) -> None:
    """An Activity change holds 512 characters: long names are cut, and the
    count and the search still read."""
    change = genre_answer_change("N" * 512, genres, 200)
    assert len(change.compact) <= 512 and len(change.sentence) <= 512
    assert change.compact.endswith(" 200 works") and "N…" in change.compact
    q = str(activity_address(_press("N" * 512, genres, 0), 0)["q"])
    assert change.compact.startswith(q)


def test_a_long_name_is_cut_to_what_activity_search_takes() -> None:
    """A name of 500 characters, accented so it folds: the search is a start
    of the row's words that Activity's route takes as typed and folded."""

    name = "Ŀ" * 500
    q = str(activity_address(_press(name, ("Horror",), 0), 0)["q"])
    assert 1 <= len(q) <= 128 and len(search_fold(q)) <= 128
    words = genre_answer_change(name, ("Horror",), 1).compact
    assert words.startswith(q) and search_fold(q) in search_fold(words)


@pytest.mark.parametrize(
    ("age", "days"), ((0, 30), (29 * 86_400 - 1, 30), (29 * 86_400, 90))
)
def test_the_activity_days_reach_back_to_the_press_with_a_day_to_spare(
    age: int, days: int
) -> None:

    now = 100 * 86_400
    address = activity_address(_press("Weird West", ("Horror",), now - age), now)
    assert address["range_days"] == days
