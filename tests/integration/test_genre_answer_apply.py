"""Apply one genre name's answer to the works that hold it, through the real
store (#1347 PR C, ADR-0118 decisions 7 and 8).

Each work is an ordinary owner decision recorded in its own transaction under
every guard a decision has; the holds a press skips are read again inside that
transaction, so each has a negative control that adds the hold after the
press read the work. The value outside the subset union is admitted only
beside its binding row, and the same key resumes a press without deciding a
work twice.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.application.genre_answers import (
    GenreAnswerRefused,
    GenreAnswerRequest,
    GenreAnswers,
    genre_answer_offer,
)
from mechanical_librarian.application.genre_lists import (
    REVIEW_GENRE_WORKS_SCHEMA,
    GenreListChangeRequest,
    GenreLists,
)
from mechanical_librarian.application.review_web import (
    BrowseReviewLibrary,
    InspectCurrentReviewCase,
    RecordHumanDecision,
    ReviewWebError,
)
from mechanical_librarian.domain.activity_records import readable_activity_event
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from mechanical_librarian.domain.metadata_report import FileFacts, MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.search_fold import search_fold
from tests.support.genre_answer_writes import GenreLibrary, genre_writer
from tests.support.genre_list_store import (
    LIBRARY,
    genre_store,
    genre_work_report,
    name_token,
    prepare_again,
    save_genres_policy,
)

NAME = "Weird West"
LABELS = {("primary", LIBRARY): "Ebooks"}


def _clock() -> int:
    return 2_000


def _store(
    tmp_path: Path, works: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]
) -> tuple[SQLiteMetadataReportRepository, list[str]]:
    repository, published = genre_store(tmp_path / "store", works)
    repository.record_genre_list_change(
        GenreListChangeRequest(
            LIBRARY,
            0,
            "map_name",
            name=NAME,
            genres=(genre_id_for_starter("Horror"),),
        ),
        "a" * 64,
        10,
    )
    return repository, [str(case_id) for _, case_id in published]


def _offer(repository: SQLiteMetadataReportRepository) -> dict[str, Any]:
    works = GenreLists(repository, _clock).works(LABELS, LIBRARY, name_token(NAME))
    assert works["schema_version"] == REVIEW_GENRE_WORKS_SCHEMA
    return works["apply"]  # type: ignore[return-value]


def _request(offer: dict[str, Any]) -> GenreAnswerRequest:
    return GenreAnswerRequest(
        LIBRARY,
        offer["revision"],
        name_token(NAME),
        offer["group_digest"],
        tuple(
            (work["connection"], work["item_id"], work["review_case_id"])
            for work in offer["works"]
        ),
    )


def _answers(
    repository: SQLiteMetadataReportRepository,
    record: Callable[..., dict[str, object]] | None = None,
    consented: bool = True,
) -> GenreAnswers:
    return GenreAnswers(
        repository,
        record or RecordHumanDecision(repository, _clock).run,
        lambda connection, library: consented,
        _clock,
    )


def _consented(connection: str, library: str) -> bool:
    return True


def _section(call: Callable[[], Any]) -> Any:
    return call()


def _case(repository: SQLiteMetadataReportRepository, case_id: str) -> ReviewCase:
    return ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )


def _owner(
    repository: SQLiteMetadataReportRepository,
    case_id: str,
    outcome: str,
    selected: dict[str, object] | None = None,
) -> None:
    case = _case(repository, case_id)
    proposal = next(
        value for value in case.proposals if value["destination"] == "genres"
    )
    RecordHumanDecision(repository, _clock).run(
        case_id,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="genres",
        actor="owner",
        outcome=outcome,
        selected_value=selected,
        idempotency_key=f"genre-answer-test-{outcome}-{case_id[-12:]}",
    )


def _library_edit(
    repository: SQLiteMetadataReportRepository, item: str, ordinal: int
) -> None:
    """The genres of `item` changed in Audiobookshelf since last left."""
    (case_id,) = repository._connection.execute(
        "SELECT review_case_id FROM current_review_packages WHERE item_id=?", (item,)
    ).fetchone()
    with repository._connection:
        repository._connection.execute(
            "INSERT INTO owner_library_edits(edit_id,connection_name,library_name,"
            "item_id,destination,ordinal,basis_kind,basis_id,basis_version,"
            "observed_version,observed_value_document,review_case_id,recorded_at) "
            "VALUES(?,'primary',?,?,'genres',?,'write','plan',?,?,'[]',?,1)",
            (
                "library_edit_" + hashlib.sha256(item.encode()).hexdigest(),
                LIBRARY,
                item,
                ordinal,
                "1" * 64,
                "2" * 64,
                case_id,
            ),
        )


def _decisions(repository: SQLiteMetadataReportRepository) -> list[tuple[Any, ...]]:
    return repository._connection.execute(
        "SELECT review_case_id,destination,outcome,document FROM human_decisions "
        "WHERE destination='genres' ORDER BY rowid"
    ).fetchall()


def _value(document: str) -> list[str]:
    selected = json.loads(document)["selected_value"]
    return [entry for entry in selected["value"]]


def test_each_work_is_its_own_owner_choice_named_in_place(tmp_path: Path) -> None:
    """The name is replaced where it stood, every other genre kept in order,
    also on a work whose only genre is the name; Horror is outside each
    work's offered union yet admitted beside its binding row;
    Automatic decides nothing; Activity shows one row with the counts."""
    repository, cases = _store(
        tmp_path,
        (
            (("Fantasy",), ("Drama", NAME, "Romance")),
            (("Fantasy",), (NAME,)),
        ),
    )
    automatic = repository._connection.execute(
        "SELECT count(*) FROM automatic_decisions"
    ).fetchone()
    offer = _offer(repository)
    assert offer["listing_total"] == 2
    outcome = _answers(repository).apply(
        LABELS, _request(offer), "genre-apply-key-000001", _section
    )
    response = outcome.response
    assert (response["listed"], response["chosen"], response["replayed"]) == (
        2,
        2,
        False,
    )
    assert set(outcome.chosen_cases) == set(cases)
    decided = {row[0]: row for row in _decisions(repository)}
    assert _value(decided[cases[0]][3]) == ["Drama", "Horror", "Romance"]
    assert _value(decided[cases[1]][3]) == ["Horror"]
    assert {row[2] for row in decided.values()} == {"owner_entered"}
    bound = repository._connection.execute(
        "SELECT work.decision_id,decision.decision_id FROM "
        "genre_answer_application_works work JOIN human_decisions decision "
        "ON decision.decision_id=work.decision_id WHERE work.outcome='chosen'"
    ).fetchall()
    assert len(bound) == 2
    assert (
        repository._connection.execute(
            "SELECT count(*) FROM automatic_decisions"
        ).fetchone()
        == automatic
    )
    # The works are reached: nothing more holds the name to offer.
    assert _offer(repository)["listing_total"] == 0
    events = cast(
        "list[dict[str, Any]]",
        repository.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=100
        )["events"],
    )
    (row,) = (
        dict(event)
        for event in events
        if event["record"]["source_kind"] == "genre_answer_application"
    )
    assert (row["connection"], row["report_id"]) == (None, None)
    readable_activity_event(row, None)
    assert row["category"] == "owner"
    assert row["change"] == f"Chose Horror for {NAME} on 2 works"
    assert {fact["label"]: fact["value"] for fact in row["evidence"]} == {
        "Works": "2",
        "Chosen": "2",
        "Chosen by": "You",
        "What happens next": "Each work's genres are written as its own change.",
    }
    # Each work keeps its own decision row beside the press's row.
    assert (
        sum(
            1
            for event in events
            if event["record"]["source_kind"] == "human_decision"
            and event["destination"] == "genres"
        )
        == 2
    )


def test_the_same_value_without_its_binding_row_is_refused(tmp_path: Path) -> None:
    """DP3's negative control: the value a press admitted, sent as an
    ordinary owner choice with no binding row, is outside the union."""
    repository, cases = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))
    with pytest.raises(ReviewWebError) as refused:
        _owner(
            repository,
            cases[0],
            "owner_entered",
            {"value": ["Drama", "Horror"]},
        )
    assert refused.value.code == "owner_value_invalid"
    assert _decisions(repository) == []


@pytest.mark.parametrize("hold", ("pinned", "owner_answer", "library_edit"))
def test_a_hold_is_skipped_and_one_added_after_the_read_is_skipped_too(
    tmp_path: Path, hold: str
) -> None:
    """Each hold skips its work; the negative control adds the hold after the
    press listed and read the work, just before its transaction, and the
    transaction's own read still skips it."""
    repository, cases = _store(
        tmp_path,
        (
            (("Fantasy",), ("Drama", NAME)),
            (("Fantasy",), ("Drama", NAME)),
        ),
    )

    def add_hold(case_id: str) -> None:
        if hold == "pinned":
            _owner(repository, case_id, "pin")
        elif hold == "owner_answer":
            _owner(repository, case_id, "keep_current")
        else:
            item = repository._connection.execute(
                "SELECT item_id FROM current_review_packages WHERE review_case_id=?",
                (case_id,),
            ).fetchone()[0]
            _library_edit(repository, item, cases.index(case_id) + 1)

    add_hold(cases[0])
    offer = _offer(repository)
    assert offer["listing_total"] == 2
    real = RecordHumanDecision(repository, _clock).run

    def late_hold(review_case_id: str, **fields: Any) -> dict[str, object]:
        if review_case_id == cases[1]:
            add_hold(review_case_id)
        return real(review_case_id, **fields)

    response = (
        _answers(repository, late_hold)
        .apply(LABELS, _request(offer), "genre-apply-key-000002", _section)
        .response
    )
    assert response["chosen"] == 0
    wire = {"pinned": "pinned"}.get(hold, "yours")
    assert response["skipped"][wire] == 2
    assert repository._connection.execute(
        "SELECT outcome,count(*) FROM genre_answer_application_works GROUP BY outcome"
    ).fetchall() == [(hold, 2)]
    assert [row[2] for row in _decisions(repository)] == (
        ["pin", "pin"]
        if hold == "pinned"
        else ["keep_current", "keep_current"]
        if hold == "owner_answer"
        else []
    )


def test_a_library_without_write_permission_is_skipped(tmp_path: Path) -> None:
    repository, _ = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))
    response = (
        _answers(repository, consented=False)
        .apply(LABELS, _request(_offer(repository)), "genre-apply-key-000003", _section)
        .response
    )
    assert response["skipped"]["no_permission"] == 1
    assert _decisions(repository) == []


def test_a_list_change_during_the_press_stops_it_unreached(tmp_path: Path) -> None:
    """A list change committed between two works stops the press inside the
    next work's transaction: that work and the rest are not reached."""
    repository, cases = _store(
        tmp_path,
        tuple((("Fantasy",), ("Drama", NAME)) for _ in range(3)),
    )
    offer = _offer(repository)
    real = RecordHumanDecision(repository, _clock).run

    def change_list(review_case_id: str, **fields: Any) -> dict[str, object]:
        if review_case_id == offer["works"][1]["review_case_id"]:
            repository.record_genre_list_change(
                GenreListChangeRequest(LIBRARY, 1, "leave_out", name="Drama"),
                "b" * 64,
                20,
            )
        return real(review_case_id, **fields)

    response = (
        _answers(repository, change_list)
        .apply(LABELS, _request(offer), "genre-apply-key-000004", _section)
        .response
    )
    assert response["chosen"] == 1
    assert response["stopped"] == "genre_list_changed"
    assert len(_decisions(repository)) == 1
    with pytest.raises(GenreAnswerRefused) as refused:
        _answers(repository).apply(
            LABELS, _request(offer), "genre-apply-key-000005", _section
        )
    assert refused.value.code == "genre_list_changed"


class _Interrupted(Exception):
    pass


def test_the_same_key_resumes_and_never_decides_a_work_twice(tmp_path: Path) -> None:
    """A press interrupted after its first work resumes under the same key
    with the works it had not reached; a finished press replays."""
    repository, _ = _store(
        tmp_path, tuple((("Fantasy",), ("Drama", NAME)) for _ in range(3))
    )
    offer = _offer(repository)
    request = _request(offer)
    real = RecordHumanDecision(repository, _clock).run
    calls: list[str] = []

    def interrupt(review_case_id: str, **fields: Any) -> dict[str, object]:
        if calls:
            raise _Interrupted
        calls.append(review_case_id)
        return real(review_case_id, **fields)

    with pytest.raises(_Interrupted):
        _answers(repository, interrupt).apply(
            LABELS, request, "genre-apply-key-000006", _section
        )
    assert len(_decisions(repository)) == 1
    seen: list[str] = []

    def counted(review_case_id: str, **fields: Any) -> dict[str, object]:
        seen.append(review_case_id)
        return real(review_case_id, **fields)

    resumed = (
        _answers(repository, counted)
        .apply(LABELS, request, "genre-apply-key-000006", _section)
        .response
    )
    assert calls[0] not in seen and len(seen) == 2
    assert (resumed["chosen"], resumed["replayed"]) == (3, True)
    assert len(_decisions(repository)) == 3
    again = (
        _answers(repository, counted)
        .apply(LABELS, request, "genre-apply-key-000006", _section)
        .response
    )
    assert len(seen) == 2 and again["chosen"] == 3
    assert len(_decisions(repository)) == 3


def test_the_same_key_for_another_request_is_a_conflict(tmp_path: Path) -> None:
    repository, _ = _store(
        tmp_path, tuple((("Fantasy",), ("Drama", NAME)) for _ in range(2))
    )
    offer = _offer(repository)
    request = _request(offer)
    _answers(repository).apply(LABELS, request, "genre-apply-key-000007", _section)
    other = GenreAnswerRequest(
        request.library,
        request.revision,
        request.name_token,
        request.group_digest,
        request.works[:1],
    )
    with pytest.raises(GenreAnswerRefused) as refused:
        _answers(repository).apply(LABELS, other, "genre-apply-key-000007", _section)
    assert refused.value.code == "idempotency_conflict"


def test_a_work_changed_since_it_was_shown_is_skipped(tmp_path: Path) -> None:
    """A work listed with a case that is no longer its current one is not
    decided: its listed case id is what the press compares."""
    repository, cases = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))
    offer = _offer(repository)
    request = _request(offer)
    stale = GenreAnswerRequest(
        request.library,
        request.revision,
        request.name_token,
        request.group_digest,
        (("primary", request.works[0][1], "review_case_" + "f" * 64),),
    )
    response = (
        _answers(repository)
        .apply(LABELS, stale, "genre-apply-key-000008", _section)
        .response
    )
    assert response["skipped"]["changed"] == 1
    assert _decisions(repository) == []


def test_the_ledger_rows_are_append_only(tmp_path: Path) -> None:
    repository, _ = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))
    _answers(repository).apply(
        LABELS, _request(_offer(repository)), "genre-apply-key-000009", _section
    )
    for statement in (
        "UPDATE genre_answer_applications SET listed=1",
        "DELETE FROM genre_answer_applications",
        "UPDATE genre_answer_application_works SET position=0",
        "DELETE FROM genre_answer_application_works",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            repository._connection.execute(statement)


@pytest.mark.parametrize("bound", (True, False), ids=("bound", "unbound"))
def test_the_question_check_carries_an_applied_choice_only_beside_its_row(
    tmp_path: Path, bound: bool
) -> None:
    """C6/DP1 through the real store: a later case of the work asking the
    same question takes the applied choice, value and all, because its
    binding row still admits the value; with the row gone (the negative
    control) the same value is outside the union and nothing is carried."""
    repository, _ = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))
    _answers(repository).apply(
        LABELS, _request(_offer(repository)), "genre-apply-key-000010", _section
    )
    connection = repository._connection
    if not bound:
        with connection:
            connection.execute("DROP TRIGGER genre_answer_application_works_no_delete")
            connection.execute("DELETE FROM genre_answer_application_works")
    base = genre_work_report(0, ("Fantasy",), ("Drama", NAME))
    # Prepared again three times: each later case carries the choice on from
    # the case before it, not only the first from the press's own.
    for content, identity in (("9", "8"), ("7", "6"), ("5", "4")):
        later = MetadataReport.create(
            target=base.target,
            file=FileFacts(0, content * 64, identity * 64),
            local_claims=base.local_claims,
            local_reasons=base.local_reasons,
            providers=base.providers,
        )
        repository.publish(later, lambda: True)
        _, reader = repository.current_genre_list(LIBRARY)
        proposal = evaluate_report(later, genre_list=reader)
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        (document,) = connection.execute(
            "SELECT document FROM review_cases WHERE review_case_id=?", (case_id,)
        ).fetchone()
        with connection:
            repository._check_record_answers(ReviewCase.from_json(document), 3_000)
        carried = connection.execute(
            "SELECT document FROM human_decisions WHERE review_case_id=? "
            "AND carried_from IS NOT NULL",
            (case_id,),
        ).fetchall()
        assert [_value(row[0]) for row in carried] == (
            [["Drama", "Horror"]] if bound else []
        )


def test_a_left_out_name_is_removed_and_a_work_with_no_other_keeps_it(
    tmp_path: Path,
) -> None:
    """Left out, the name is removed; a work whose only genre it is would
    hold none, so it is skipped and keeps it."""
    repository, published = genre_store(
        tmp_path / "store",
        ((("Fantasy",), ("Drama", NAME)), (("Fantasy",), (NAME,))),
    )
    repository.record_genre_list_change(
        GenreListChangeRequest(LIBRARY, 0, "leave_out", name=NAME), "c" * 64, 10
    )
    response = (
        _answers(repository)
        .apply(LABELS, _request(_offer(repository)), "genre-apply-key-000011", _section)
        .response
    )
    assert response["chosen"] == 1
    assert response["skipped"]["no_other_genre"] == 1
    ((case_id, _, _, document),) = _decisions(repository)
    assert case_id == published[0][1] and _value(document) == ["Drama"]


def test_a_work_in_the_gap_is_not_offered_and_is_skipped_until_ready(
    tmp_path: Path,
) -> None:
    """DP2 and S-7: a work whose genres question was read before the latest
    list change is not offered until it is prepared again; sent anyway it is
    skipped as being prepared, and once ready it is offered again."""
    repository, published = genre_store(
        tmp_path / "store", ((("Cowpunk",), ("Drama", NAME)),)
    )
    repository.record_genre_list_change(
        GenreListChangeRequest(
            LIBRARY, 0, "map_name", name=NAME, genres=(genre_id_for_starter("Horror"),)
        ),
        "a" * 64,
        10,
    )
    listed = _offer(repository)["works"]
    assert len(listed) == 1
    restarted = repository.record_genre_list_change(
        GenreListChangeRequest(
            LIBRARY,
            1,
            "map_name",
            name="Cowpunk",
            genres=(genre_id_for_starter("Horror"),),
        ),
        "d" * 64,
        11,
    ).restarted
    assert restarted == 1
    gap = _offer(repository)
    assert (gap["listing_total"], gap["works"]) == (0, [])
    response = (
        _answers(repository)
        .apply(
            LABELS,
            _request({**gap, "works": listed}),
            "genre-apply-key-000012",
            _section,
        )
        .response
    )
    assert response["skipped"]["preparing"] == 1
    assert _decisions(repository) == []
    # Prepared again: the work has its new case under the current list.
    (case_id,) = prepare_again(repository, ("item-0",))
    ready = _offer(repository)
    assert ready["listing_total"] == 1
    assert ready["works"][0]["review_case_id"] == case_id
    # Its new case supersedes the one read before the change, and a press
    # on it is chosen: a superseding case is the work's current case.
    assert repository._connection.execute(
        "SELECT outcome FROM current_review_packages WHERE item_id='item-0'"
    ).fetchone() == ("superseded",)
    chosen = (
        _answers(repository)
        .apply(LABELS, _request(ready), "genre-apply-key-000013", _section)
        .response
    )
    assert chosen["chosen"] == 1, chosen["skipped"]


def test_a_tidy_library_offers_the_works_holding_the_name_once_ready(
    tmp_path: Path,
) -> None:
    """Where Automatic tidies genres, a mapping prepares again the works that
    only hold the name (#1347 S8), so Apply offers them once they are ready:
    its count rises from none as preparation reaches them."""
    repository, _ = genre_store(
        tmp_path / "store",
        ((("Fantasy",), ("Drama", NAME)), (("Fantasy",), (NAME,))),
    )
    items = ("item-0", "item-1")
    resolved = save_genres_policy(repository, "add")
    prepare_again(repository, items, resolved)
    restarted = repository.record_genre_list_change(
        GenreListChangeRequest(
            LIBRARY, 0, "map_name", name=NAME, genres=(genre_id_for_starter("Horror"),)
        ),
        "a" * 64,
        10,
    ).restarted
    assert restarted == 2
    gap = _offer(repository)
    assert (gap["listing_total"], gap["works"]) == (0, [])
    (first,) = prepare_again(repository, items[:1], resolved)
    assert [work["review_case_id"] for work in _offer(repository)["works"]] == [first]
    second = prepare_again(repository, items[1:], resolved)
    ready = _offer(repository)
    assert [work["review_case_id"] for work in ready["works"]] == [first, *second]
    chosen = (
        _answers(repository)
        .apply(LABELS, _request(ready), "genre-apply-key-000014", _section)
        .response
    )
    assert chosen["chosen"] == 2, chosen["skipped"]


@pytest.mark.parametrize(
    ("ignored", "paused", "code"),
    (
        (True, False, "genres_ignored"),
        (False, True, "writes_paused"),
        (True, True, "genres_ignored"),
    ),
)
def test_ignored_genres_and_paused_writes_refuse_the_press_unrecorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ignored: bool,
    paused: bool,
    code: str,
) -> None:
    """Genres on Ignore, then paused writes, refuse the whole press before
    anything is recorded; without either the same press is kept."""
    repository, _ = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))
    request = _request(_offer(repository))
    monkeypatch.setattr(repository, "genres_ignored", lambda library: ignored)
    monkeypatch.setattr(repository, "field_effect_paused", lambda: paused)
    with pytest.raises(GenreAnswerRefused) as refused:
        _answers(repository).apply(LABELS, request, "genre-apply-key-000013", _section)
    assert refused.value.code == code
    assert (
        repository._connection.execute(
            "SELECT count(*) FROM genre_answer_applications"
        ).fetchone()[0]
        == 0
    )
    monkeypatch.undo()
    kept = _answers(repository).apply(
        LABELS, request, "genre-apply-key-000013", _section
    )
    assert kept.response["chosen"] == 1


def test_a_press_still_reports_once_no_work_holds_the_name(tmp_path: Path) -> None:
    """With no work left holding the name, Apply is offered only to report
    the latest press: nothing to list, its result still read."""
    repository, _ = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))
    token = name_token(NAME)
    assert (
        genre_answer_offer(repository, LIBRARY, token, 0, _consented, _clock()) is None
    )
    pressed = _answers(repository).apply(
        LABELS, _request(_offer(repository)), "genre-apply-key-000014", _section
    )
    offer = genre_answer_offer(repository, LIBRARY, token, 0, _consented, _clock())
    assert offer is not None
    assert (offer["listing_total"], offer["works"]) == (0, [])
    latest = offer["latest"]
    assert isinstance(latest, dict)
    assert latest["application_id"] == pressed.response["application_id"]


def test_the_case_page_and_attention_read_an_applied_choice(tmp_path: Path) -> None:
    """DP3 for the readers: a work the press reached shows the applied value
    on its case page as the owner's own choice, and Attention no longer lists
    the field as still waiting, where before the press it did."""
    repository, (case_id,) = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))

    def genres() -> dict[str, Any]:
        fields = InspectCurrentReviewCase(repository).run(case_id)["fields"]
        return next(field for field in fields if field["destination"] == "genres")

    def waiting() -> list[tuple[str, str]]:
        page = BrowseReviewLibrary(repository).attention(
            search=None, limit=50, cursor=None
        )
        return [(item["review_case_id"], item["destination"]) for item in page["items"]]

    assert genres()["needs_attention"] is True
    assert waiting() == [(case_id, "genres")]

    _answers(repository).apply(
        LABELS, _request(_offer(repository)), "genre-apply-key-000001", _section
    )

    field = genres()
    decision = field["human_decision"]
    assert (decision["actor"], decision["outcome"]) == ("owner", "owner_entered")
    assert decision["selected_value"] == {"kind": "list", "value": ["Drama", "Horror"]}
    assert (field["classification"], field["classification_cause"]) == (
        "human_recorded",
        "human_decided",
    )
    assert field["needs_attention"] is False
    assert waiting() == []


def test_a_work_no_source_offers_genres_is_answered_too(tmp_path: Path) -> None:
    """The work holds the name and no source states any genre for it: its row
    takes no typed genres, but the owner's answer for the name reaches it."""
    repository, (case_id,) = _store(tmp_path, (((), ("Drama", NAME)),))

    def genres() -> dict[str, Any]:
        fields = InspectCurrentReviewCase(repository).run(case_id)["fields"]
        return next(field for field in fields if field["destination"] == "genres")

    assert genres()["inventory_role"] == "contextual"
    typed: dict[str, object] = {"kind": "list", "value": ["Drama", "Horror"]}
    with pytest.raises(ReviewWebError) as refused:
        _owner(repository, case_id, "owner_entered", typed)
    assert refused.value.code == "unsupported"

    response = (
        _answers(repository)
        .apply(LABELS, _request(_offer(repository)), "genre-apply-key-000054", _section)
        .response
    )

    assert response["chosen"] == 1, response["skipped"]
    assert genres()["human_decision"]["selected_value"] == typed


def test_two_overlapping_sends_of_one_key_decide_each_work_once(
    tmp_path: Path,
) -> None:
    """S-1: a second send of the same key arrives between the first's
    sections and decides the works the first had not reached; the first then
    finds them reached and goes on, with no conflict and no work decided
    twice."""
    repository, _ = _store(
        tmp_path, tuple((("Fantasy",), ("Drama", NAME)) for _ in range(3))
    )
    request = _request(_offer(repository))
    sections = [0]
    second: list[dict[str, object]] = []

    def first_section(call: Callable[[], Any]) -> Any:
        result = call()
        sections[0] += 1
        if sections[0] == 3:
            # After the press row, the reached read and the first work.
            second.append(
                _answers(repository)
                .apply(LABELS, request, "genre-apply-key-000015", _section)
                .response
            )
        return result

    first = _answers(repository).apply(
        LABELS, request, "genre-apply-key-000015", first_section
    )
    assert second[0]["chosen"] == 3 and second[0]["replayed"] is True
    assert first.response["chosen"] == 3
    assert len(first.chosen_cases) == 1
    assert len(_decisions(repository)) == 3


@pytest.mark.parametrize("behind", ("gap", "no_other_genre"))
def test_a_hold_counts_before_the_gap_and_the_value(
    tmp_path: Path, behind: str
) -> None:
    """S-2: a pinned work is counted as pinned even when it is also in the
    gap after a list change, or its value would leave it no genre."""
    listed: list[dict[str, object]] | None = None
    if behind == "gap":
        repository, cases = _store(tmp_path, ((("Cowpunk",), ("Drama", NAME)),))
        _owner(repository, cases[0], "pin")
        listed = _offer(repository)["works"]
        repository.record_genre_list_change(
            GenreListChangeRequest(
                LIBRARY,
                1,
                "map_name",
                name="Cowpunk",
                genres=(genre_id_for_starter("Horror"),),
            ),
            "e" * 64,
            12,
        )
    else:
        repository, published = genre_store(
            tmp_path / "store", ((("Fantasy",), (NAME,)),)
        )
        cases = [str(published[0][1])]
        _owner(repository, cases[0], "pin")
        repository.record_genre_list_change(
            GenreListChangeRequest(LIBRARY, 0, "leave_out", name=NAME), "f" * 64, 10
        )
    offer = _offer(repository)
    response = (
        _answers(repository)
        .apply(
            LABELS,
            _request(offer if listed is None else {**offer, "works": listed}),
            "genre-apply-key-000016",
            _section,
        )
        .response
    )
    assert response["skipped"]["pinned"] == 1
    assert sum(response["skipped"].values()) == 1


@pytest.mark.parametrize(
    ("consent", "counted"), ((True, "writing"), (False, "not_changed"))
)
def test_a_chosen_work_with_no_plan_is_writing_only_with_consent(
    tmp_path: Path, consent: bool, counted: str
) -> None:
    """S-3: no write is planned yet; it counts as writing while the library
    has genres consent, and as not changed once it has none."""
    repository, _ = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))
    pressed = _answers(repository).apply(
        LABELS, _request(_offer(repository)), "genre-apply-key-000017", _section
    )
    assert pressed.response["writing"] == 1
    latest = GenreLists(repository, _clock, lambda connection, library: consent).works(
        LABELS, LIBRARY, name_token(NAME)
    )["apply"]["latest"]
    assert (latest["writing"], latest["not_changed"]) == (
        (1, 0) if counted == "writing" else (0, 1)
    )


def test_each_chosen_case_is_announced_when_a_later_work_fails(
    tmp_path: Path,
) -> None:
    """S-4: the first work's choice commits and is announced at once, so a
    press failing at the second work leaves no choice unannounced."""
    repository, cases = _store(
        tmp_path, tuple((("Fantasy",), ("Drama", NAME)) for _ in range(2))
    )
    real = RecordHumanDecision(repository, _clock).run
    calls: list[str] = []

    def fail_second(review_case_id: str, **fields: Any) -> dict[str, object]:
        if calls:
            raise _Interrupted
        calls.append(review_case_id)
        return real(review_case_id, **fields)

    announced: list[str | None] = []
    with pytest.raises(_Interrupted):
        _answers(repository, fail_second).apply(
            LABELS,
            _request(_offer(repository)),
            "genre-apply-key-000018",
            _section,
            announced.append,
        )
    # The press itself first, then the case it chose.
    assert announced == [None, *calls] and len(_decisions(repository)) == 1


def test_a_press_that_fails_part_way_reports_what_it_committed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The owner event of a failed press holds the works sent and the ones
    chosen and skipped before it failed, and its retry under the same key
    counts them too."""
    repository, cases = _store(
        tmp_path, tuple((("Fantasy",), ("Drama", NAME)) for _ in range(4))
    )
    offer = _offer(repository)
    listed = [work["review_case_id"] for work in offer["works"]]
    offer["works"][1]["review_case_id"] = None
    real = RecordHumanDecision(repository, _clock).run

    def fail_third(review_case_id: str, **fields: Any) -> dict[str, object]:
        if review_case_id == listed[2]:
            raise _Interrupted
        return real(review_case_id, **fields)

    capsys.readouterr()
    for _ in range(2):
        with pytest.raises(_Interrupted):
            _answers(repository, fail_third).apply(
                LABELS, _request(offer), "genre-apply-key-000050", _section
            )
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [
        (event["outcome"], event["listed"], event["chosen"], event["skipped"])
        for event in events
        if event["event"] == "genre_answer_apply"
    ] == [("failed", 4, 1, 1)] * 2


def test_a_retry_that_fails_reports_the_press_it_retried(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, _ = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))
    applied = (
        _answers(repository)
        .apply(LABELS, _request(_offer(repository)), "genre-apply-key-000051", _section)
        .response
    )
    sections: list[None] = []

    def fail_last(call: Callable[[], Any]) -> Any:
        sections.append(None)
        if len(sections) == 4:
            raise _Interrupted
        return call()

    capsys.readouterr()
    with pytest.raises(_Interrupted):
        _answers(repository).retry(
            str(applied["application_id"]), lambda _plan: None, fail_last
        )
    (event,) = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert (event["action"], event["outcome"]) == ("retry", "failed")
    assert (event["listed"], event["chosen"], event["skipped"]) == (1, 1, 0)


def test_permission_taken_back_during_the_press_skips_the_works_after_it(
    tmp_path: Path,
) -> None:
    """Consent is read for each work, not once for the press."""
    repository, _ = _store(
        tmp_path, tuple((("Fantasy",), ("Drama", NAME)) for _ in range(3))
    )
    consent = [True]
    real = RecordHumanDecision(repository, _clock).run

    def revoke_after(review_case_id: str, **fields: Any) -> dict[str, object]:
        decided = real(review_case_id, **fields)
        consent[0] = False
        return decided

    response = (
        GenreAnswers(repository, revoke_after, lambda *_: consent[0], _clock)
        .apply(LABELS, _request(_offer(repository)), "genre-apply-key-000052", _section)
        .response
    )
    assert response["chosen"] == 1
    assert response["skipped"]["no_permission"] == 2
    assert len(_decisions(repository)) == 1


def test_a_list_change_that_prepares_the_next_work_again_stops_the_press(
    tmp_path: Path,
) -> None:
    """The next work is being prepared again because the list moved: it is left
    unreached with the rest, not counted as preparing."""
    repository, _ = genre_store(
        tmp_path / "store",
        (
            (("Fantasy",), ("Drama", NAME)),
            (("Cowpunk",), ("Drama", NAME)),
            (("Cowpunk",), ("Drama", NAME)),
        ),
    )
    horror = (genre_id_for_starter("Horror"),)
    repository.record_genre_list_change(
        GenreListChangeRequest(LIBRARY, 0, "map_name", name=NAME, genres=horror),
        "a" * 64,
        10,
    )
    real = RecordHumanDecision(repository, _clock).run

    def change_after(review_case_id: str, **fields: Any) -> dict[str, object]:
        decided = real(review_case_id, **fields)
        restarted = repository.record_genre_list_change(
            GenreListChangeRequest(
                LIBRARY, 1, "map_name", name="Cowpunk", genres=horror
            ),
            "b" * 64,
            20,
        ).restarted
        assert restarted == 2
        return decided

    response = (
        _answers(repository, change_after)
        .apply(LABELS, _request(_offer(repository)), "genre-apply-key-000053", _section)
        .response
    )
    assert (response["listed"], response["chosen"]) == (3, 1)
    assert set(response["skipped"].values()) == {0}
    assert response["stopped"] == "genre_list_changed"


def test_a_verified_write_leaves_the_name_until_a_later_reading(
    tmp_path: Path,
) -> None:
    """S-5: once its write is verified a work no longer holds the name: it
    leaves the works that hold it, their total, the offer and the list's
    count, though its stored reading still shows the name. The write makes
    no new report or case. A later reading that still holds the name brings
    the work back."""
    repository, _ = _store(
        tmp_path,
        ((("Fantasy",), ("Drama", NAME)), (("Fantasy",), ("Romance", NAME))),
    )
    token = name_token(NAME)
    lists = GenreLists(repository, _clock, _consented)

    assert lists.works(LABELS, LIBRARY, token)["total"] == 2
    writer = genre_writer(repository, tmp_path, GenreLibrary(), 2_000)
    pressed = _answers(repository).apply(
        LABELS,
        _request(_offer(repository)),
        "genre-apply-key-000019",
        _section,
        writer.case_changed,
    )
    assert pressed.response["chosen"] == 2
    before = repository._connection.execute(
        "SELECT item_id,report_id,review_case_id FROM current_review_packages "
        "ORDER BY item_id"
    ).fetchall()
    writer._run_until_idle()
    assert [
        row[0]
        for row in repository._connection.execute(
            "SELECT state FROM field_effects WHERE destination='genres'"
        )
    ] == ["verified", "verified"]
    assert (
        repository._connection.execute(
            "SELECT item_id,report_id,review_case_id FROM current_review_packages "
            "ORDER BY item_id"
        ).fetchall()
        == before
    )
    works = lists.works(LABELS, LIBRARY, token)
    assert (works["total"], works["works"]) == (0, [])
    assert works["apply"]["latest"]["changed"] == 2
    assert works["apply"]["listing_total"] == 0
    uses = [
        use for use in repository.read_genre_name_uses(LIBRARY) if use.origin == "held"
    ]
    assert NAME not in {use.name for use in uses}
    # A later reading of the first work still holds the name.
    base = genre_work_report(0, ("Fantasy",), ("Drama", NAME))
    later = MetadataReport.create(
        target=base.target,
        file=FileFacts(0, "9" * 64, "8" * 64),
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
    )
    repository.publish(later, lambda: True)
    _, reader = repository.current_genre_list(LIBRARY)
    proposal = evaluate_report(later, genre_list=reader)
    repository.publish_proposal(proposal)
    repository.admit_review_case(proposal)
    back = lists.works(LABELS, LIBRARY, token)
    assert [work["item_id"] for work in back["works"]] == ["item-0"]


def test_a_work_put_back_holds_the_name_again_until_it_is_written_away(
    tmp_path: Path,
) -> None:
    """Going back to a work's previous genres writes the name back, so the
    work holds it again before any later reading; a further choice without
    the name takes it away again."""
    repository, cases = _store(
        tmp_path,
        ((("Fantasy",), ("Drama", NAME)), (("Fantasy",), ("Romance", NAME))),
    )
    lists = GenreLists(repository, _clock, _consented)
    writer = genre_writer(repository, tmp_path, GenreLibrary(), 2_000)

    def held() -> tuple[object, int]:
        writer._run_until_idle()
        uses = repository.read_genre_name_uses(LIBRARY)
        return lists.works(LABELS, LIBRARY, name_token(NAME))["total"], sum(
            use.origin == "held" and use.name == NAME for use in uses
        )

    def choose(key: str, *genres: str) -> None:
        case = _case(repository, cases[0])
        proposal = next(
            value for value in case.proposals if value["destination"] == "genres"
        )
        RecordHumanDecision(repository, _clock).run(
            cases[0],
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="genres",
            actor="owner",
            outcome="owner_entered",
            selected_value={"kind": "list", "value": list(genres)},
            idempotency_key=f"genre-answer-put-back-{key}",
        )
        writer.case_changed(cases[0])

    _answers(repository).apply(
        LABELS,
        _request(_offer(repository)),
        "genre-apply-key-000031",
        _section,
        writer.case_changed,
    )
    assert held() == (0, 0)
    choose("0001", "Drama", NAME)
    assert held() == (1, 1)
    choose("0002", "Drama")
    assert held() == (0, 0)
    assert [
        row[0]
        for row in repository._connection.execute(
            "SELECT state FROM field_effects WHERE destination='genres'"
        )
    ] == ["verified"] * 4


def test_paused_writes_leave_a_waiting_work_writing(tmp_path: Path) -> None:
    """A pause after the press holds its writes without ending them, so the
    writer still permits genres there, though none would start now."""
    repository, _ = _store(tmp_path, ((("Fantasy",), ("Drama", NAME)),))
    writer = genre_writer(repository, tmp_path, GenreLibrary(), 2_000)
    place = ("primary", LIBRARY, ("genres",))
    assert writer.destinations_consented(*place)
    assert writer.destinations_permitted(*place)
    writer.set_paused(True)
    assert not writer.destinations_consented(*place)
    assert writer.destinations_permitted(*place)


def test_the_press_status_names_the_activity_search_for_its_own_row(
    tmp_path: Path,
) -> None:
    """S-8: the status's Activity search, folded as Activity's route folds
    it, finds the press's own row and none of its works' decision rows."""
    repository, _ = _store(
        tmp_path,
        ((("Fantasy",), ("Drama", NAME)), (("Fantasy",), (NAME,))),
    )
    response = (
        _answers(repository)
        .apply(LABELS, _request(_offer(repository)), "genre-apply-key-000041", _section)
        .response
    )
    assert response["chosen"] == 2
    assert response["activity"] == {
        "q": f"Chose Horror for {NAME} on",
        "range_days": 30,
    }
    activity = cast("dict[str, Any]", response["activity"])
    page = repository.field_effect_activity_page(
        search=search_fold(activity["q"]),
        event_type="all",
        occurred_after=0,
        page=1,
        page_size=100,
    )
    (row,) = cast("list[dict[str, Any]]", page["events"])
    assert row["event_id"] == response["application_id"]
    # Each work's decision row holds the name too, and is not found by it.
    every = repository.field_effect_activity_page(
        search=search_fold(NAME),
        event_type="all",
        occurred_after=0,
        page=1,
        page_size=100,
    )
    assert len(cast("list[object]", every["events"])) == 3
