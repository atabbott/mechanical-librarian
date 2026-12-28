"""The genre list store: its reads, the change transaction and the gap (#1347).

A change is checked, appended and followed, in one transaction, by sending
back to the proposal stage each finished work whose current report offers a
value the change reads otherwise. Until the proposal stage runs again the old
case opens, admission calls its set stale and a genres answer on it is refused
as stale; a set that reads alike under the new list stays current and is
replayed with its case (DP5).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import metadata_reports
from mechanical_librarian.adapters.persistence.activity_documents import (
    ActivityDocuments,
)
from mechanical_librarian.adapters.persistence.genre_lists import (
    current_genre_list,
    proposal_genre_list,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.genre_lists import (
    GenreListChangeRequest,
    GenreListRefused,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_cases import ReviewAdmissionStaleError
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    ReviewPipelineError,
)
from mechanical_librarian.domain.genre_list import (
    genre_id_for_owner,
    genre_id_for_starter,
    starter_effective_list,
)
from mechanical_librarian.domain.human_decision import (
    HumanDecision,
    HumanDecisionError,
    decision_actions,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.genre_list_store import (
    LIBRARY,
    genre_store,
    genre_work_report,
    name_token,
)

HORROR = genre_id_for_starter("Horror")
FANTASY = genre_id_for_starter("Fantasy")


def _change(revision: int, change: str, **fields: object) -> GenreListChangeRequest:
    return GenreListChangeRequest(LIBRARY, revision, change, **fields)  # type: ignore[arg-type]


def _work_stages(repository: SQLiteMetadataReportRepository) -> list[tuple[str, str]]:
    return repository._connection.execute(
        "SELECT stage,state FROM review_preparation_work ORDER BY ordinal"
    ).fetchall()


def _rows(repository: SQLiteMetadataReportRepository) -> list[tuple[object, ...]]:
    return repository._connection.execute(
        "SELECT revision,change,name,name_key,genre_id,genres "
        "FROM genre_list_changes ORDER BY revision"
    ).fetchall()


def test_the_store_reads_a_library_list_and_its_names(tmp_path: Path) -> None:
    repository, _ = genre_store(
        tmp_path / "store",
        ((("Werewolves", "Fantasy"), ("Werewolves",)), (("Werewolves",), None)),
    )
    try:
        assert repository.read_genre_list(LIBRARY) == (0, starter_effective_list())
        uses = repository.read_genre_name_uses(LIBRARY)
        assert {(use.work, use.origin, use.name) for use in uses} == {
            ("primary\0item-0", "held", "Werewolves"),
            ("primary\0item-0", "offered", "Werewolves"),
            ("primary\0item-0", "offered", "Fantasy"),
            ("primary\0item-1", "offered", "Werewolves"),
        }
        assert repository.read_genre_name_uses("another") == ()
        total, works = repository.read_genre_works(LIBRARY, name_token("werewolves"), 4)
        # Only a work that holds the name is listed.
        assert total == 1
        assert [(work.connection, work.item_id) for work in works] == [
            ("primary", "item-0")
        ]
        assert repository.read_genre_works(LIBRARY, name_token("Fantasy"), 4) == (0, ())
    finally:
        repository.close()


def test_a_change_appends_a_row_and_restarts_the_works_it_moves(
    tmp_path: Path,
) -> None:
    repository, published = genre_store(
        tmp_path / "store",
        (
            (("Werewolves", "Fantasy"), None),
            (("Werewolves",), None),
            (("Fantasy",), None),
        ),
    )
    try:
        outcome = repository.record_genre_list_change(
            _change(
                0,
                "map_name",
                name_token=name_token("Werewolves"),
                genres=(HORROR,),
                replace=False,
            ),
            "a" * 64,
            10,
        )
        assert (outcome.revision, outcome.replayed, outcome.restarted) == (1, False, 2)
        assert _rows(repository) == [
            (1, "map_name", "Werewolves", "werewolves", None, json.dumps([HORROR]))
        ]
        # The two works sent Werewolves go back to the proposal stage; the
        # third reads alike and keeps its finished work.
        assert _work_stages(repository) == [
            ("proposal", "queued"),
            ("proposal", "queued"),
            ("complete", "complete"),
        ]
        revision, effective = current_genre_list(repository._connection, LIBRARY)
        assert revision == 1
        assert effective.reader.read("Werewolves") == ("Horror",)
        # The same key and body replays; another body conflicts; nothing is
        # written by either.
        replayed = repository.record_genre_list_change(
            _change(
                0,
                "map_name",
                name_token=name_token("Werewolves"),
                genres=(HORROR,),
                replace=False,
            ),
            "a" * 64,
            11,
        )
        assert (replayed.revision, replayed.replayed, replayed.restarted) == (
            1,
            True,
            0,
        )
        with pytest.raises(GenreListRefused) as conflict:
            repository.record_genre_list_change(
                _change(1, "leave_out", name="Werewolves"), "a" * 64, 12
            )
        assert conflict.value.code == "idempotency_conflict"
        assert len(_rows(repository)) == 1
        assert published
    finally:
        repository.close()


@pytest.mark.parametrize(
    ("request_", "code"),
    [
        (_change(1, "leave_out", name="Werewolves"), "genre_list_changed"),
        (
            _change(0, "map_name", name="Horror", genres=(FANTASY,), replace=True),
            "genre_exists",
        ),
        (
            _change(0, "map_name", name="Romantasy", genres=(HORROR,), replace=False),
            "name_has_meaning",
        ),
        (_change(0, "leave_out", name_token="0" * 64), "invalid"),
        (_change(0, "remove_genre", genre_id="0" * 64), "invalid"),
        (_change(0, "undo_name", name="Werewolves"), "invalid"),
        (_change(0, "undo_genre", genre_id=HORROR), "invalid"),
        (_change(0, "rename_genre", genre_id=HORROR, name="Fantasy"), "genre_exists"),
    ],
)
def test_a_refused_change_writes_nothing(
    tmp_path: Path, request_: GenreListChangeRequest, code: str
) -> None:
    repository, _ = genre_store(tmp_path / "store", ((("Werewolves",), None),))
    try:
        with pytest.raises(GenreListRefused) as refused:
            repository.record_genre_list_change(request_, "b" * 64, 10)
        assert refused.value.code == code
        assert _rows(repository) == []
        assert _work_stages(repository) == [("complete", "complete")]
    finally:
        repository.close()


def test_a_work_whose_current_report_it_never_recorded_is_read_again(
    tmp_path: Path,
) -> None:
    """A report published outside the scan, as a one-off report command does,
    is Library's current reading while the work still names its own: no scan
    is certain to prepare it again, so a change that moves its names sends the
    work back to read the item afresh, as a reading it never recorded."""
    repository, published = genre_store(
        tmp_path / "store", ((("Fantasy",), None), (("Fantasy",), None))
    )
    try:
        report, _ = published[0]
        outside = genre_work_report(0, ("Werewolves",), None)
        assert outside.report_id != report.report_id
        repository.publish(outside, lambda: True, report.report_id)
        work_reports = repository._connection.execute(
            "SELECT report_id FROM review_preparation_work ORDER BY ordinal"
        ).fetchall()
        assert work_reports[0] == (report.report_id,)
        outcome = repository.record_genre_list_change(
            _change(0, "map_name", name="Werewolves", genres=(HORROR,)), "a" * 64, 10
        )
        assert outcome.restarted == 1
        assert _work_stages(repository) == [
            ("extraction", "queued"),
            ("complete", "complete"),
        ]
        assert repository._connection.execute(
            "SELECT report_id FROM review_preparation_work ORDER BY ordinal"
        ).fetchall()[0] == (None,)
    finally:
        repository.close()


def test_a_full_change_log_refuses_the_next_change(tmp_path: Path) -> None:
    repository, _ = genre_store(tmp_path / "store", ((("Werewolves",), None),))
    try:
        connection = repository._connection
        # Alternate two meanings so every row is a change the fold keeps.
        connection.executemany(
            "INSERT INTO genre_list_changes(library_name,revision,change,name,"
            "name_key,genre_id,genres,idempotency_digest,request_digest,created_at) "
            "VALUES(?,?,?,?,?,NULL,NULL,?,?,0)",
            [
                (
                    LIBRARY,
                    revision,
                    "leave_out" if revision % 2 else "make_unknown",
                    "Zzqx",
                    "zzqx",
                    f"{revision:064x}",
                    "f" * 64,
                )
                for revision in range(1, 20_001)
            ],
        )
        connection.commit()
        with pytest.raises(GenreListRefused) as refused:
            repository.record_genre_list_change(
                _change(20_000, "leave_out", name="Werewolves"), "c" * 64, 10
            )
        assert refused.value.code == "changes_full"
    finally:
        repository.close()


def test_an_added_genre_takes_the_id_of_its_revision(tmp_path: Path) -> None:
    repository, _ = genre_store(tmp_path / "store", ((("Werewolves",), None),))
    try:
        outcome = repository.record_genre_list_change(
            _change(0, "add_genre", name_token=name_token("Werewolves")), "d" * 64, 10
        )
        assert outcome.revision == 1
        assert outcome.restarted == 1
        added = genre_id_for_owner(LIBRARY, 1)
        assert _rows(repository) == [
            (1, "add_genre", "Werewolves", "werewolves", added, None)
        ]
        _, effective = current_genre_list(repository._connection, LIBRARY)
        assert effective.reader.read("Werewolves") == ("Werewolves",)
        # Leaving an unknown name out moves no reading, so nothing restarts.
        left_out = repository.record_genre_list_change(
            _change(1, "leave_out", name="Zzqx Unlisted"), "e" * 64, 11
        )
        assert (left_out.revision, left_out.restarted) == (2, 0)
    finally:
        repository.close()


def test_the_old_case_opens_stale_until_prepared_again(tmp_path: Path) -> None:
    repository, published = genre_store(
        tmp_path / "store", ((("Werewolves", "Fantasy"), None),)
    )
    try:
        report, case_id = published[0]
        assert case_id is not None
        old = evaluate_report(report)
        repository.record_genre_list_change(
            _change(0, "map_name", name="Werewolves", genres=(HORROR,)), "a" * 64, 10
        )
        # The old case still opens, and is still the work's current one.
        assert json.loads(repository.get_review_case(case_id))["current"] is True
        # Admitting the old set again is stale, never incompatible.
        with pytest.raises(ReviewAdmissionStaleError):
            repository.admit_review_case(old)
        # The proposal stage reads under the current list and its side row
        # names the revision.
        _, reader = repository.current_genre_list(LIBRARY)
        new = evaluate_report(report, genre_list=reader)
        assert new.to_json() != old.to_json()
        repository.publish_proposal(new)
        assert (
            proposal_genre_list(repository._connection, new.proposal_set_id, LIBRARY)[0]
            == 1
        )
        admitted = json.loads(repository.admit_review_case(new))
        assert admitted["status"] == "superseded"
        assert admitted["review_case_id"] != case_id
        assert json.loads(repository.get_review_case(case_id))["current"] is False
        # The superseded case still opens, under the list it was read with.
        repository.get_review_case(case_id)
    finally:
        repository.close()


def _case(repository: SQLiteMetadataReportRepository, case_id: str) -> ReviewCase:
    return ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )


def _keep_genres(case: ReviewCase, key: str) -> HumanDecision:
    """The owner keeping the work's genres as they are."""
    proposal = next(
        value for value in case.proposals if value["destination"] == "genres"
    )
    assert "keep_current" in decision_actions(proposal)
    return HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="genres",
        actor="owner",
        outcome="keep_current",
        selected_value=None,
        idempotency_key=key,
        occurred_at=1_000,
    )


def _decisions(repository: SQLiteMetadataReportRepository, case_id: str) -> int:
    return repository._connection.execute(
        "SELECT count(*) FROM human_decisions WHERE review_case_id=?", (case_id,)
    ).fetchone()[0]


def test_a_genres_answer_on_a_stale_question_is_refused(tmp_path: Path) -> None:
    """Q-8: the existing stale refusal; other fields still answer."""
    repository, published = genre_store(
        tmp_path / "store", ((("Werewolves", "Fantasy"), None),)
    )
    try:
        _, case_id = published[0]
        assert case_id is not None
        case = _case(repository, case_id)
        repository.record_genre_list_change(
            _change(0, "map_name", name="Werewolves", genres=(HORROR,)), "a" * 64, 10
        )
        with pytest.raises(HumanDecisionError) as refused:
            repository.record_human_decision(
                _keep_genres(case, "genres-stale-answer-01")
            )
        assert refused.value.code == "genre_list_changed"
        assert _decisions(repository, case_id) == 0
    finally:
        repository.close()


def test_a_restarted_work_read_alike_replays_its_case_and_answers(
    tmp_path: Path,
) -> None:
    """DP5: a work sent back to the proposal stage whose set the list now
    reads identically is admitted again as the same case, with the owner's
    answers on it; a set that differs supersedes it."""
    repository, published = genre_store(
        tmp_path / "store", ((("Werewolves", "Fantasy"), None),)
    )
    try:
        report, case_id = published[0]
        assert case_id is not None
        old = evaluate_report(report)
        repository.record_human_decision(
            _keep_genres(_case(repository, case_id), "genres-kept-answer-01")
        )
        assert _decisions(repository, case_id) == 1
        first = repository.record_genre_list_change(
            _change(0, "map_name", name="Werewolves", genres=(HORROR,)), "a" * 64, 10
        )
        # The owner takes it back before the work is prepared again: the
        # work was restarted, and the list reads as it first did.
        undone = repository.record_genre_list_change(
            _change(1, "undo_name", name="Werewolves"), "b" * 64, 11
        )
        # Each change moves the work's reading, so each restarts it; the
        # second only sends the queued work back to where it already waits.
        assert (first.restarted, undone.restarted) == (1, 1)
        assert _work_stages(repository) == [("proposal", "queued")]
        _, reader = repository.current_genre_list(LIBRARY)
        again = evaluate_report(report, genre_list=reader)
        assert again.to_json() == old.to_json()
        repository.publish_proposal(again)
        admitted = json.loads(repository.admit_review_case(again))
        assert admitted["status"] == "replayed"
        assert admitted["review_case_id"] == case_id
        assert json.loads(repository.get_review_case(case_id))["current"] is True
        assert _decisions(repository, case_id) == 1
    finally:
        repository.close()


def test_a_damaged_change_log_makes_the_list_unavailable(tmp_path: Path) -> None:
    repository, _ = genre_store(tmp_path / "store", ((("Werewolves",), None),))
    try:
        repository._connection.execute(
            "INSERT INTO genre_list_changes(library_name,revision,change,name,"
            "name_key,genre_id,genres,idempotency_digest,request_digest,created_at) "
            "VALUES(?,2,'leave_out','Zzqx','zzqx',NULL,NULL,?,?,0)",
            (LIBRARY, "1" * 64, "f" * 64),
        )
        repository._connection.commit()
        with pytest.raises(sqlite3.DatabaseError):
            current_genre_list(repository._connection, LIBRARY)
        # A change on it answers unavailable and writes nothing.
        with pytest.raises(MetadataReportError):
            repository.record_genre_list_change(
                _change(2, "leave_out", name="Werewolves"), "2" * 64, 10
            )
        assert len(_rows(repository)) == 1
    finally:
        repository.close()


def test_a_shared_memo_never_serves_a_list_folded_from_other_rows(
    tmp_path: Path,
) -> None:
    """A store put back from a restore point and changed again, or any other
    store, may reach the same revision through other rows, even ending in a
    row with the same idempotency digest: the memo is bound to every row's
    content, so each store reads its own list."""
    documents = ActivityDocuments()
    lists = []
    for name, first in (("restored", "leave_out"), ("original", "make_unknown")):
        root = tmp_path / name
        root.mkdir(mode=0o700)
        repository = open_repository(root / "application.sqlite3")
        try:
            repository._connection.executemany(
                "INSERT INTO genre_list_changes(library_name,revision,change,name,"
                "name_key,genre_id,genres,idempotency_digest,request_digest,"
                "created_at) VALUES(?,?,?,?,?,NULL,NULL,?,?,0)",
                [
                    (
                        LIBRARY,
                        1,
                        first,
                        "England",
                        "england",
                        "1" * 64 if first == "leave_out" else "2" * 64,
                        "f" * 64,
                    ),
                    (LIBRARY, 2, "leave_out", "Zzqx", "zzqx", "3" * 64, "f" * 64),
                ],
            )
            repository._connection.commit()
            lists.append(
                current_genre_list(repository._connection, LIBRARY, documents)[1]
            )
        finally:
            repository.close()
    restored, original = lists
    assert restored.names["england"].meaning.reason == "yours"
    assert original.names["england"].meaning.kind == "unknown"


def _list_reads(repository: SQLiteMetadataReportRepository) -> list[str]:
    statements: list[str] = []
    repository._connection.set_trace_callback(statements.append)
    return statements


def test_one_connection_reads_the_rows_of_a_revision_once(tmp_path: Path) -> None:
    """The rows a revision reaches never change in one database, so a
    connection that has read them reads only the revision again."""
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
    documents = ActivityDocuments()
    repository = open_repository(
        root / "application.sqlite3", activity_documents=documents
    )
    connection = repository._connection
    try:
        for revision, name in enumerate(("Zzqx", "Werewolves")):
            repository.record_genre_list_change(
                _change(revision, "leave_out", name=name), f"{revision}" * 64, 1
            )
        statements = _list_reads(repository)
        first = current_genre_list(connection, LIBRARY, documents)
        reads = [s for s in statements if "revision<=" in s]
        again = current_genre_list(connection, LIBRARY, documents)
        assert again == first and first[0] == 2
        assert len(reads) == 1
        assert [s for s in statements if "revision<=" in s] == reads
    finally:
        repository.close()


def test_publishing_sets_reads_the_rows_of_a_revision_once(tmp_path: Path) -> None:
    """Each publish rechecks a set against the current list, through the
    composing repository's store, so publishing many sets under one revision
    folds its rows once."""
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
    documents = ActivityDocuments()
    repository = open_repository(
        root / "application.sqlite3", activity_documents=documents
    )
    try:
        repository.record_genre_list_change(
            _change(0, "leave_out", name="Zzqx"), "0" * 64, 1
        )
        reports = tuple(
            genre_work_report(index, ("Werewolves", "Fantasy"), None)
            for index in range(3)
        )
        for report in reports:
            repository.publish(report, lambda: True)
        _, reader = repository.current_genre_list(LIBRARY)
        statements = _list_reads(repository)
        for report in reports:
            proposal = evaluate_report(report, genre_list=reader)
            repository.publish_proposal(proposal)
            assert (
                proposal_genre_list(
                    repository._connection,
                    proposal.proposal_set_id,
                    LIBRARY,
                    documents,
                )[0]
                == 1
            )
        # The proposal stage's own read above already folded revision 1.
        assert [s for s in statements if "revision<=" in s] == []
    finally:
        repository.close()


def test_a_list_read_in_a_rolled_back_change_is_never_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A change that fails after its own revision's list was read leaves no
    trace of it: the next change at that revision reads its own row."""
    root = tmp_path / "store"
    root.mkdir(mode=0o700)
    documents = ActivityDocuments()
    repository = open_repository(
        root / "application.sqlite3", activity_documents=documents
    )
    try:

        def read_then_fail(connection: sqlite3.Connection, *_: object) -> None:
            assert current_genre_list(connection, LIBRARY, documents)[0] == 1
            raise sqlite3.OperationalError("disk I/O error")

        with monkeypatch.context() as patched:
            patched.setattr(metadata_reports, "follow_requeued_works", read_then_fail)
            with pytest.raises(MetadataReportError):
                repository.record_genre_list_change(
                    _change(0, "leave_out", name="England"), "1" * 64, 1
                )
        assert _rows(repository) == []
        repository.record_genre_list_change(
            _change(0, "make_unknown", name="England"), "2" * 64, 1
        )
        revision, effective = current_genre_list(
            repository._connection, LIBRARY, documents
        )
        assert revision == 1
        assert effective.names["england"].meaning.kind == "unknown"
    finally:
        repository.close()


def _claim_at(
    repository: SQLiteMetadataReportRepository, stage: str, claimed_at: int
) -> PipelineAction:
    """Claim the first work's action at ``stage``, as a running pipeline
    holds it while the owner changes the list."""
    connection = repository._connection
    connection.execute(
        "UPDATE review_preparation_work SET stage=?,state='queued',outcome=NULL "
        "WHERE ordinal=0",
        (stage,),
    )
    connection.execute("UPDATE review_preparation_scans SET state='processing'")
    connection.commit()
    action = repository.claim_review_pipeline_action(claimed_at)
    assert action is not None and (action.stage, action.item_id) == (stage, "item-0")
    return action


def _map_werewolves(repository: SQLiteMetadataReportRepository, at: int) -> int:
    return repository.record_genre_list_change(
        _change(
            0,
            "map_name",
            name_token=name_token("Werewolves"),
            genres=(HORROR,),
            replace=False,
        ),
        "a" * 64,
        at,
    ).restarted


@pytest.mark.parametrize("stage", ("admission", "projection"))
def test_a_change_while_an_action_runs_restarts_its_work_once_as_it_settles(
    tmp_path: Path, stage: str
) -> None:
    """A running action is never reset under it, so the change keeps its work
    and the action's settling restarts it at proposal, once: an admission
    that finds its set stale, and a projection that would otherwise finish,
    whose projected rows are undone first."""
    repository, _ = genre_store(
        tmp_path / "store",
        ((("Werewolves", "Fantasy"), None), (("Fantasy",), None)),
    )
    try:
        action = _claim_at(repository, stage, 5)
        assert _map_werewolves(repository, 10) == 0
        assert _work_stages(repository) == [
            (stage, "running"),
            ("complete", "complete"),
        ]
        if stage == "projection":
            repository.begin_review_pipeline_output()
            repository._connection.execute("CREATE TABLE projected(value)")
            with pytest.raises(ReviewPipelineError) as stale:
                repository.advance_review_pipeline_action(action, None, 11)
            assert stale.value.code == "stale"
            assert not repository._connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE name='projected'"
            ).fetchall()
        repository.fail_review_pipeline_action(action, "stale", True, 11)
        assert _work_stages(repository) == [
            ("proposal", "queued"),
            ("complete", "complete"),
        ]
        # The settled action cannot settle again, so nothing restarts twice.
        with pytest.raises(MetadataReportError):
            repository.fail_review_pipeline_action(action, "stale", False, 12)
        again = repository.claim_review_pipeline_action(13)
        assert again is not None and (again.stage, again.attempt) == ("proposal", 1)
    finally:
        repository.close()


def test_a_proposal_that_fails_keeps_its_own_outcome_after_a_change(
    tmp_path: Path,
) -> None:
    """A proposal reads the list in the transaction that publishes its set, so
    a change never restarts it: one that keeps failing in the second of a
    change still uses up its attempts."""
    repository, _ = genre_store(tmp_path / "store", ((("Werewolves",), None),))
    try:
        assert _map_werewolves(repository, 10) == 1
        action: PipelineAction | None = _claim_at(repository, "proposal", 10)
        for attempt in (1, 2, 3):
            assert action is not None and action.attempt == attempt
            repository.fail_review_pipeline_action(action, "stale", True, 10)
            action = repository.claim_review_pipeline_action(10)
        assert action is None
        assert _work_stages(repository) == [("proposal", "stale")]
    finally:
        repository.close()


def test_a_policy_save_and_a_change_under_one_running_action_restart_it_once(
    tmp_path: Path,
) -> None:
    """A policy save keeps a running work as a genre list change does; the
    one settling restarts it once under both, and the save's item waits for
    the work."""
    repository, published = genre_store(
        tmp_path / "store",
        ((("Werewolves", "Fantasy"), None), (("Fantasy",), None)),
    )
    try:
        action = _claim_at(repository, "admission", 5)
        builtin = MetadataPolicyProfile.builtin()
        draft = MetadataPolicyProfile.create(
            "Genres while running",
            {**dict(builtin.options), "contributor_names": "preserve"},
            dict(builtin.destinations),
        )
        repository.create_metadata_policy_draft(draft.canonical_json)
        resolved = resolve_policy(draft, LIBRARY)
        assert repository.activate_metadata_policy(
            draft.policy_id,
            builtin.policy_id,
            ((LIBRARY, resolved.resolved_id, resolved.canonical_json),),
            8,
            expected_active_generation=1,
        )
        assert _map_werewolves(repository, 10) == 0
        assert _work_stages(repository)[0] == ("admission", "running")
        repository.fail_review_pipeline_action(action, "stale", False, 11)
        assert _work_stages(repository) == [
            ("proposal", "queued"),
            ("proposal", "queued"),
        ]
        assert repository._connection.execute(
            "SELECT item_id,state FROM metadata_policy_transition_items "
            "ORDER BY item_id"
        ).fetchall() == [("item-0", "pending"), ("item-1", "pending")]
        assert published
    finally:
        repository.close()


def test_a_change_and_a_set_read_under_it_move_the_waiting_stamp(
    tmp_path: Path,
) -> None:
    """A waiting decision's check reads its set's genre list, so a change and
    the revision a set is recorded under each move the stamp that lets an
    idle pass skip evaluating again (#2653)."""
    repository, published = genre_store(
        tmp_path / "store", ((("Werewolves",), None), (("Fantasy",), None))
    )
    try:
        before = repository.field_effect_waiting_stamp()
        assert before is not None
        assert repository.field_effect_waiting_stamp() == before
        _map_werewolves(repository, 3)
        changed = repository.field_effect_waiting_stamp()
        assert changed not in {None, before}
        # The unmoved work's set, published again under revision 1, records it.
        republished = evaluate_report(published[1][0])
        repository.publish_proposal(republished)
        assert (
            proposal_genre_list(
                repository._connection, republished.proposal_set_id, LIBRARY
            )[0]
            == 1
        )
        assert repository.field_effect_waiting_stamp() not in {None, changed}
    finally:
        repository.close()
