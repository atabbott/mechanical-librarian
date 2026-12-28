"""A library's genre list changes, through the real store (#1347, ADR-0118).

A change restarts exactly the works whose current report offers a value it
reads otherwise; held values and works it does not move keep their finished
preparation. Until the proposal stage runs again the old case opens, Activity
and the policy preview read it, admission calls its set stale and a genres
answer on it is refused; other fields still answer. Re-prepared, the question
offers the new reading, an identical set keeps its case and answers, and the
store reopens throughout. Nothing the owner holds moves, and no change makes a
proposal that empties genres.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence import review_cases
from mechanical_librarian.adapters.persistence.genre_lists import current_genre_list
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.genre_lists import (
    GenreListChangeRequest,
    GenreListRefused,
    GenreLists,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_cases import ReviewAdmissionStaleError
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.field_effect import (
    FieldEffectError,
    validate_effect_value,
)
from mechanical_librarian.domain.genre_list import (
    MOST_OWNER_ROWS,
    genre_id_for_owner,
    genre_id_for_starter,
)
from mechanical_librarian.domain.human_decision import (
    HumanDecision,
    HumanDecisionError,
    decision_actions,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalSet,
    evaluate_report,
    source_named_genre_result,
)
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.genre_list_store import (
    LIBRARY,
    genre_store,
    local_genre_report,
)
from tests.support.genre_reports import genre_report, publish_genre_case

HORROR = genre_id_for_starter("Horror")
FANTASY = genre_id_for_starter("Fantasy")
STORE = "application.sqlite3"


def _change(
    repository: SQLiteMetadataReportRepository,
    revision: int,
    change: str,
    key: str,
    **fields: object,
) -> int:
    """Record one change; return how many works it restarted."""
    return repository.record_genre_list_change(
        GenreListChangeRequest(LIBRARY, revision, change, **fields),  # type: ignore[arg-type]
        hashlib.sha256(key.encode()).hexdigest(),
        100 + revision,
    ).restarted


def _stages(repository: SQLiteMetadataReportRepository) -> dict[str, str]:
    return dict(
        repository._connection.execute(
            "SELECT item_id,stage FROM review_preparation_work ORDER BY item_id"
        ).fetchall()
    )


def _case(repository: SQLiteMetadataReportRepository, case_id: str) -> ReviewCase:
    return ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )


def _proposal(case: ReviewCase, destination: str) -> dict[str, object]:
    return next(
        value for value in case.proposals if value["destination"] == destination
    )


def _answer(
    case: ReviewCase,
    destination: str,
    outcome: str,
    key: str,
    selected: dict[str, object] | None = None,
) -> HumanDecision:
    proposal = _proposal(case, destination)
    assert outcome in decision_actions(proposal)
    return HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination=destination,
        actor="owner",
        outcome=outcome,
        selected_value=selected,
        idempotency_key=f"genre-list-integration-{key}",
        occurred_at=1_000,
    )


def _prepare_again(
    repository: SQLiteMetadataReportRepository, report: object
) -> tuple[ProposalSet, dict[str, object]]:
    """Run the proposal stage's reading and admission for one stored report."""
    _, reader = repository.current_genre_list(LIBRARY)
    proposal = evaluate_report(report, genre_list=reader)  # type: ignore[arg-type]
    repository.publish_proposal(proposal)
    return proposal, json.loads(repository.admit_review_case(proposal))


def _genre_values(proposal: ProposalSet) -> list[dict[str, object]]:
    (result,) = (
        result for result in proposal.results if result.destination.value == "genres"
    )
    return [alternative.value.to_data() for alternative in result.alternatives]


# --- B7: what restarts ---------------------------------------------------------


def test_an_unknown_name_restarts_the_works_sent_it_and_a_no_case_work(
    tmp_path: Path,
) -> None:
    """An unknown name on four works: two sources send it, one work only holds
    it, and one work with no case names it in its own file. The held-only
    work keeps its finished preparation; the no-case work is restarted, and
    prepared again it now has something to ask."""
    no_case = local_genre_report(9, ("Werewolves",))
    repository, published = genre_store(
        tmp_path / "store",
        (
            (("Werewolves", "Fantasy"), None),
            (("Werewolves",), None),
            (("Fantasy",), ("Werewolves",)),
        ),
        (no_case,),
    )
    try:
        assert published[3][1] is None
        restarted = _change(
            repository, 0, "map_name", "a", name="Werewolves", genres=(HORROR,)
        )
        assert restarted == 3
        assert _stages(repository) == {
            "item-0": "proposal",
            "item-1": "proposal",
            "item-2": "complete",
            "item-9": "proposal",
        }
        proposal, admitted = _prepare_again(repository, no_case)
        assert admitted["status"] == "admitted"
        assert _genre_values(proposal) == [{"kind": "list", "value": ["Horror"]}]
    finally:
        repository.close()


def test_a_rename_restarts_the_works_sent_that_genre(tmp_path: Path) -> None:
    repository, _ = genre_store(
        tmp_path / "store",
        (
            (("Horror",), None),
            (("Ghost Stories",), None),
            (("Fantasy",), None),
        ),
    )
    try:
        restarted = _change(
            repository, 0, "rename_genre", "b", genre_id=HORROR, name="Scary"
        )
        # Ghost Stories reads as Horror, so its text moves too.
        assert restarted == 2
        assert _stages(repository) == {
            "item-0": "proposal",
            "item-1": "proposal",
            "item-2": "complete",
        }
    finally:
        repository.close()


# --- B8 and B9: the gap and re-preparation --------------------------------------


def test_in_the_gap_the_old_case_reads_and_a_genres_answer_waits(
    tmp_path: Path,
) -> None:
    repository, published = genre_store(
        tmp_path / "store", ((("Werewolves", "Fantasy"), None),)
    )
    try:
        report, case_id = published[0]
        assert case_id is not None
        old = evaluate_report(report)
        case = _case(repository, case_id)
        kept = _answer(
            case, "genres", "accept", "accepted-before", _genre_values(old)[0]
        )
        repository.record_human_decision(kept)
        _change(repository, 0, "map_name", "c", name="Werewolves", genres=(HORROR,))
        # #4: the old case opens and is still the work's current one.
        envelope = json.loads(repository.get_review_case(case_id))
        assert envelope["current"] is True
        assert _proposal(_case(repository, case_id), "genres") == _proposal(
            case, "genres"
        )
        # Activity reads the case its answer was given on.
        PersistedFieldEffectAuthority(repository).resolve(kept)
        # #6, #9: the policy preview runs over the current case.
        repository.enter_shadow_preview(1, ())
        captured = repository.capture_policy_preview((LIBRARY,), 5)
        (library,) = captured.libraries
        assert library.genre_list is not None
        assert library.genre_list.read("Werewolves") == ("Horror",)
        assert [proposal.proposal_set_id for _, proposal in library.pairs] == [
            old.proposal_set_id
        ]
        # #3: admitting the old set again is stale, never incompatible.
        with pytest.raises(ReviewAdmissionStaleError):
            repository.admit_review_case(old)
        # #10: a genres answer waits; another field still answers.
        with pytest.raises(HumanDecisionError) as refused:
            repository.record_human_decision(
                _answer(
                    case, "genres", "accept", "genres-in-gap", _genre_values(old)[0]
                )
            )
        assert refused.value.code == "genre_list_changed"
        other = next(
            value["destination"]
            for value in case.proposals
            if value["destination"] != "genres"
            and "keep_current" in decision_actions(value)
        )
        repository.record_human_decision(
            _answer(case, str(other), "keep_current", "other-in-gap")
        )
        # B8: prepared again, the question offers the new reading.
        new, admitted = _prepare_again(repository, report)
        assert admitted["status"] == "superseded"
        assert {"kind": "list", "value": ["Fantasy", "Horror"]} in _genre_values(new)
        assert json.loads(repository.get_review_case(case_id))["current"] is False
    finally:
        repository.close()


def test_a_set_published_after_the_change_from_an_older_reading_is_refused(
    tmp_path: Path,
) -> None:
    """#2: publication checks the set against the list in its transaction."""
    repository, published = genre_store(tmp_path / "store", ((("Fantasy",), None),))
    try:
        report = local_genre_report(7, ("Werewolves",))
        repository.publish(report, lambda: True)
        before = evaluate_report(report)
        _change(repository, 0, "map_name", "d", name="Werewolves", genres=(HORROR,))
        with pytest.raises(MetadataReportError):
            repository.publish_proposal(before)
        assert published
    finally:
        repository.close()


def test_checking_a_case_under_the_current_list_would_fail_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B9's negative control: a case checked under the library's current list,
    not its set's own, disagrees with its source once the list moved."""
    repository, published = genre_store(
        tmp_path / "store", ((("Werewolves", "Fantasy"), None),)
    )
    try:
        _, case_id = published[0]
        _change(repository, 0, "map_name", "e", name="Werewolves", genres=(HORROR,))
        repository.get_review_case(str(case_id))

        def current_instead(connection, _proposal_set_id, library, documents=None):
            revision, effective = current_genre_list(connection, library, documents)
            return revision, effective.reader

        monkeypatch.setattr(review_cases, "proposal_genre_list", current_instead)
        with pytest.raises(MetadataReportError) as failed:
            repository._review_cases.checked_review_case(str(case_id))
        assert str(failed.value) == "review case source disagrees"
    finally:
        repository.close()


def test_an_identical_set_keeps_its_case_and_its_answer_settles(
    tmp_path: Path,
) -> None:
    """DP5: a work restarted at the proposal stage whose set the list now
    reads identically is admitted again as the same case, and the answer
    given on it still resolves, unchanged, the authority its write or its
    no-change row is made from."""
    repository, published = genre_store(
        tmp_path / "store", ((("Werewolves", "Fantasy"), None),)
    )
    try:
        report, case_id = published[0]
        kept = _answer(
            _case(repository, str(case_id)),
            "genres",
            "accept",
            "kept",
            _genre_values(evaluate_report(report))[0],
        )
        repository.record_human_decision(kept)
        before = PersistedFieldEffectAuthority(repository).resolve(kept)
        assert (
            _change(repository, 0, "map_name", "f", name="Werewolves", genres=(HORROR,))
            == 1
        )
        assert _change(repository, 1, "undo_name", "g", name="Werewolves") == 1
        _, admitted = _prepare_again(repository, report)
        assert (admitted["status"], admitted["review_case_id"]) == (
            "replayed",
            case_id,
        )
        after = PersistedFieldEffectAuthority(repository).resolve(kept)
        assert after == before
    finally:
        repository.close()


# --- B10: reopening --------------------------------------------------------------


def test_the_store_reopens_with_stale_cases_and_after_preparing_again(
    tmp_path: Path,
) -> None:
    repository, published = genre_store(
        tmp_path / "store", ((("Werewolves", "Fantasy"), None),)
    )
    report, case_id = published[0]
    with closing(repository):
        _change(repository, 0, "map_name", "h", name="Werewolves", genres=(HORROR,))
    with closing(open_repository(tmp_path / "store" / STORE, create=False)) as reopened:
        assert json.loads(reopened.get_review_case(str(case_id)))["current"] is True
        _prepare_again(reopened, report)
    with closing(open_repository(tmp_path / "store" / STORE, create=False)) as reopened:
        assert json.loads(reopened.get_review_case(str(case_id)))["current"] is False
        assert reopened.read_genre_list(LIBRARY)[0] == 1


# --- B11: what the owner holds ----------------------------------------------------

_OWNER_TABLES = (
    "owner_field_answers",
    "owner_field_events",
    "human_decisions",
    "owner_library_edits",
)


def _owner_rows(repository: SQLiteMetadataReportRepository) -> dict[str, list[object]]:
    return {
        table: repository._connection.execute(
            f'SELECT * FROM "{table}" ORDER BY 1,2,3,4'
        ).fetchall()
        for table in _OWNER_TABLES
    }


def test_nothing_the_owner_holds_moves_with_any_change(tmp_path: Path) -> None:
    repository, published = genre_store(
        tmp_path / "store",
        ((("Werewolves", "Fantasy"), ("Werewolves",)), (("Horror",), None)),
    )
    try:
        for index, (_, case_id) in enumerate(published):
            repository.record_human_decision(
                _answer(
                    _case(repository, str(case_id)),
                    "genres",
                    "keep_current",
                    f"hold-{index}",
                )
            )
        held = _owner_rows(repository)
        assert held["owner_field_answers"]
        # Automatic writes genres as the sources name them, through no list.
        automatic = [
            source_named_genre_result(report).to_data() for report, _ in published
        ]
        added = genre_id_for_owner(LIBRARY, 3)
        changes: tuple[tuple[str, dict[str, object]], ...] = (
            ("map_name", {"name": "Werewolves", "genres": (HORROR,)}),
            ("leave_out", {"name": "Romantasy"}),
            ("add_genre", {"name": "Shifters"}),
            ("rename_genre", {"genre_id": added, "name": "Shapeshifters"}),
            ("remove_genre", {"genre_id": HORROR}),
            ("undo_genre", {"genre_id": HORROR}),
            ("make_unknown", {"name": "Werewolves"}),
            ("undo_name", {"name": "Werewolves"}),
        )
        for revision, (change, fields) in enumerate(changes):
            _change(repository, revision, change, f"{revision}", **fields)
            assert _owner_rows(repository) == held, change
            assert [
                source_named_genre_result(report).to_data() for report, _ in published
            ] == automatic
    finally:
        repository.close()


# --- B12: never an empty genres proposal -------------------------------------------


def test_no_change_proposes_emptying_genres(tmp_path: Path) -> None:
    """Every name the works hold or are sent made unknown, and the genres
    they read removed: no proposal writes an empty list."""
    repository, published = genre_store(
        tmp_path / "store",
        (
            (("Werewolves", "Romantasy"), ("Werewolves",)),
            (("Ghost Stories",), ("Romantasy",)),
        ),
    )
    try:
        revision = 0
        for change, fields in (
            ("make_unknown", {"name": "Romantasy"}),
            ("make_unknown", {"name": "Ghost Stories"}),
            ("remove_genre", {"genre_id": HORROR}),
            ("remove_genre", {"genre_id": FANTASY}),
        ):
            _change(repository, revision, change, f"e{revision}", **fields)
            revision += 1
        _, reader = repository.current_genre_list(LIBRARY)
        for report, _ in published:
            for result in evaluate_report(report, genre_list=reader).results:
                if result.destination.value != "genres":
                    continue
                assert all(
                    alternative.value.to_data() != {"kind": "list", "value": []}
                    for alternative in result.alternatives
                )
                if result.outcome is ProposalOutcome.PROPOSE_CHANGE:
                    assert result.alternatives
    finally:
        repository.close()


# --- B13: an owner's genre name, from the list to a write -----------------------------


def test_an_owner_genre_name_reaches_the_write_and_passes_its_validator(
    tmp_path: Path,
) -> None:
    """A 512-code-point owner genre name with `&`, quotes and non-Latin text
    is offered, chosen by the owner, resolved as the decision's authority and
    accepted as the write's value; 513 is refused before any row."""
    name = ('Ghosts & "Spirits" 幽霊 Призраки é' * 20)[:512]
    assert len(name) == 512
    repository, published = genre_store(tmp_path / "store", ((("Werewolves",), None),))
    try:
        with pytest.raises(GenreListRefused) as refused:
            GenreLists(repository, lambda: 10.0).change(
                {("primary", LIBRARY): "Ebooks"},
                GenreListChangeRequest(LIBRARY, 0, "add_genre", name=name + "x"),
                "owner-genre-too-long",
            )
        assert refused.value.code == "name_too_long"
        assert repository.read_genre_list(LIBRARY)[0] == 0
        _change(repository, 0, "add_genre", "i", name=name)
        added = genre_id_for_owner(LIBRARY, 1)
        _change(repository, 1, "map_name", "j", name="Werewolves", genres=(added,))
        report, _ = published[0]
        proposal, admitted = _prepare_again(repository, report)
        chosen: dict[str, object] = {"kind": "list", "value": [name]}
        assert chosen in _genre_values(proposal)
        case = _case(repository, str(admitted["review_case_id"]))
        decision = _answer(case, "genres", "accept", "owner-genre", chosen)
        repository.record_human_decision(decision)
        snapshot = PersistedFieldEffectAuthority(repository).resolve(decision)
        assert snapshot.decision_value == chosen
        assert validate_effect_value("genres", [name]) == [name]
    finally:
        repository.close()


# --- B3 at the store: bounds and the append-only table -------------------------------


def test_the_two_thousand_and_first_owner_row_is_refused(tmp_path: Path) -> None:
    repository, _ = genre_store(tmp_path / "store", ((("Werewolves",), None),))
    try:
        repository._connection.executemany(
            "INSERT INTO genre_list_changes(library_name,revision,change,name,"
            "name_key,genre_id,genres,idempotency_digest,request_digest,created_at) "
            "VALUES(?,?,'leave_out',?,?,NULL,NULL,?,?,0)",
            [
                (
                    LIBRARY,
                    index,
                    f"Name {index}",
                    f"name {index}",
                    f"{index:064x}",
                    "f" * 64,
                )
                for index in range(1, MOST_OWNER_ROWS + 1)
            ],
        )
        repository._connection.commit()
        with pytest.raises(GenreListRefused) as refused:
            _change(repository, MOST_OWNER_ROWS, "leave_out", "k", name="One more")
        assert refused.value.code == "owner_rows_full"
        # Taking one back is not another owner row.
        assert (
            _change(repository, MOST_OWNER_ROWS, "undo_name", "l", name="Name 7") == 0
        )
    finally:
        repository.close()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE genre_list_changes SET name='Changed'",
        "DELETE FROM genre_list_changes",
    ],
)
def test_genre_list_changes_are_append_only_at_the_store(
    tmp_path: Path, statement: str
) -> None:
    repository, _ = genre_store(tmp_path / "store", ((("Werewolves",), None),))
    try:
        _change(repository, 0, "leave_out", "m", name="Werewolves")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            repository._connection.execute(statement)
        assert repository.read_genre_list(LIBRARY)[0] == 1
    finally:
        repository.close()


# --- ADR-0118 decision 11: what a change leaves standing ----------------------------


def test_an_owners_accept_from_before_a_change_writes_what_was_chosen(
    tmp_path: Path,
) -> None:
    """The owner's recorded choice names the exact values picked: after a
    change reads the work's names differently, its authority still carries
    those values, never a reading of them through the changed list."""
    repository, published = genre_store(
        tmp_path / "store", ((("Werewolves", "Fantasy"), None),)
    )
    try:
        report, case_id = published[0]
        assert case_id is not None
        chosen = _genre_values(evaluate_report(report))[0]
        assert chosen == {"kind": "list", "value": ["Fantasy"]}
        kept = _answer(
            _case(repository, case_id), "genres", "accept", "chosen-01", chosen
        )
        repository.record_human_decision(kept)
        _change(repository, 0, "map_name", "c", name="Werewolves", genres=(HORROR,))
        _, reader = repository.current_genre_list(LIBRARY)
        assert chosen not in _genre_values(evaluate_report(report, genre_list=reader))
        assert not repository._review_cases.review_case_genre_list_current(case_id)
        snapshot = PersistedFieldEffectAuthority(repository).resolve(kept)
        assert snapshot.decision_value == kept.selected_value == chosen
    finally:
        repository.close()


def _genres_plan(
    repository: SQLiteMetadataReportRepository, tmp_path: Path, report: MetadataReport
) -> tuple[AutomaticDecision, Any, Any, Any, Any]:
    """Automatic's genres decision on a published case, with consent granted
    and a plan made and seeded under it, not yet applied."""
    from tests.support.description_advice import _guarded_application
    from tests.support.field_effects import CAPABILITY

    case_id, _ = publish_genre_case(repository, report)
    (decision,) = (
        AutomaticDecision.from_json(raw)
        for raw in repository.get_review_case_decisions(case_id)
        if json.loads(raw)["destination"] == "genres"
    )
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(decision)
    service, target = _guarded_application(repository, tmp_path, authority)
    repository.grant_field_effect_consents(
        "primary", (report.target.library,), ("genres",), 12
    )
    operation = service.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination=snapshot.destination,
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    target.seed(operation.plan)
    return decision, snapshot, service, target, operation


@pytest.mark.parametrize("damaged", (True, False))
def test_an_unreadable_genre_list_fails_automatic_genres_closed(
    tmp_path: Path, damaged: bool
) -> None:
    """A list the store cannot fold back is no reading to stand on: Automatic's
    genres decision authorizes nothing, as its neighbours refuse an
    unreadable document, rather than escaping the authority seams untyped."""
    report = genre_report(genres=("Fantasy Fiction", "Ghost Stories"))
    with closing(open_repository(tmp_path / "damaged.sqlite")) as repository:
        decision, _, _, _, operation = _genres_plan(repository, tmp_path, report)
        authority = operation.plan.authority
        before = repository.field_effect_authority_source(decision)
        # A row naming a genre no list holds: valid to the table, unfoldable.
        genre = "genre_" + "0" * 64 if damaged else FANTASY
        with repository._connection:
            repository._connection.execute(
                "INSERT INTO genre_list_changes(library_name,revision,change,"
                "name,name_key,genre_id,genres,idempotency_digest,"
                "request_digest,created_at) "
                "VALUES(?,1,'map_name','Zzqx Unsent',?,NULL,?,?,?,1)",
                (
                    report.target.library,
                    "zzqx unsent",
                    json.dumps([genre]),
                    "a" * 64,
                    "b" * 64,
                ),
            )
        if damaged:
            with pytest.raises(FieldEffectError, match="authority_binding"):
                repository.field_effect_authority_source(decision)
            assert not repository.field_effect_authority_is_current(authority)
        else:
            assert repository.field_effect_authority_source(decision) == before
            assert repository.field_effect_authority_is_current(authority)


@pytest.mark.parametrize("moved", (True, False))
def test_a_genres_plan_made_before_a_change_ends_stale_unwritten(
    tmp_path: Path, moved: bool
) -> None:
    """The write-time stop: a plan made under Automatic's genres decision is
    rechecked when it is applied, so a change that reads the work's names
    differently in between ends it stale with nothing written. A change that
    reads them alike lets it land."""
    from mechanical_librarian.application.field_effects import (
        GuardedApplicationError,
    )

    report = genre_report(genres=("Fantasy Fiction", "Ghost Stories"))
    with closing(open_repository(tmp_path / "plan.sqlite")) as repository:
        _, snapshot, service, target, operation = _genres_plan(
            repository, tmp_path, report
        )
        before = target.read(operation.plan).value
        repository.record_genre_list_change(
            GenreListChangeRequest(
                report.target.library,
                0,
                "map_name",
                name="Ghost Stories" if moved else "Zzqx Unsent",
                genres=(FANTASY,),
                replace=True,
            ),
            "a" * 64,
            100,
        )
        assert (
            repository.field_effect_authority_is_current(operation.plan.authority)
            is not moved
        )
        try:
            state = service.apply(operation.plan.plan_id).state
        except GuardedApplicationError as error:
            state = f"refused:{error.code}"
        if moved:
            assert state == "stale"
            assert target.read(operation.plan).value == before
        else:
            assert state == "verified"
            assert target.read(operation.plan).value == list(
                snapshot.decision_value["value"]
            )


@pytest.mark.parametrize("moved", (True, False))
def test_an_automatic_genres_decision_from_before_a_change_is_never_written(
    tmp_path: Path, moved: bool
) -> None:
    """A change that reads the work's names differently makes Automatic's
    genres decision stale: it authorizes nothing until the work is prepared
    again. A change that reads them alike leaves it standing."""
    report = genre_report(genres=("Fantasy Fiction", "Ghost Stories"))
    with closing(open_repository(tmp_path / "automatic.sqlite")) as repository:
        case_id, _ = publish_genre_case(repository, report)
        (decision,) = (
            AutomaticDecision.from_json(raw)
            for raw in repository.get_review_case_decisions(case_id)
            if json.loads(raw)["destination"] == "genres"
        )
        before = repository.field_effect_authority_source(decision)
        repository.record_genre_list_change(
            GenreListChangeRequest(
                report.target.library,
                0,
                "map_name",
                name="Ghost Stories" if moved else "Zzqx Unsent",
                genres=(FANTASY,),
                replace=True,
            ),
            "a" * 64,
            100,
        )
        if moved:
            with pytest.raises(FieldEffectError, match="authority_binding"):
                repository.field_effect_authority_source(decision)
        else:
            assert repository.field_effect_authority_source(decision) == before
