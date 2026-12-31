"""What an owner and the clock do to preparation never costs the store or a save.

The model in `tests/support/preparation_store_model.py` plays seeded random
steps against the real preparation pipeline and Settings store. This module
plays a few short runs, the shortest steps of each defect the model has found,
and a source added after a scan finished (#1495). `tests/slow/test_preparation_store_model.py` plays many longer ones.

To look at a failure, play its steps again: the message lists them in order,
each as the `Step` it is.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import (
    review_cases,
    review_preparation,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.persistence.owner_settings import (
    OwnerSettingsStore,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from tests.support.preparation_store_model import (
    PreparationStoreModel,
    Step,
    StoreModelFailure,
    plan,
    run,
)

_SEEDS = range(8)
_STEPS = 30


def _prepared(at: int) -> tuple[Step, ...]:
    """Enough steps to prepare every book of one library."""
    return (Step(at, "work_on"),) * 6


# Every book of the first library prepared, and then of a second one added.
_TWO_PREPARED = (*_prepared(0), Step(1, "save_library", 1), *_prepared(1))


@pytest.mark.parametrize("seed", _SEEDS)
def test_a_random_run_keeps_the_store_and_every_save(tmp_path: Path, seed: int) -> None:
    run(tmp_path / "store.sqlite3", plan(seed, _STEPS))


@pytest.mark.parametrize(
    "steps",
    (
        pytest.param((Step(0, "work", 7),), id="outage_during_a_scan"),
        pytest.param(
            (
                Step(0, "work"),
                Step(10, "work", 9),
                Step(20, "check_connection"),
                Step(30, "pause"),
            ),
            id="outage_over_and_then_paused",
        ),
        pytest.param(
            (
                Step(0, "work", 2),
                Step(0, "link_scan"),
                Step(-193, "acknowledge"),
                Step(-193, "save_library", 2),
                Step(-193, "check_connection"),
                Step(-193, "work"),
                Step(-193, "work_on", 6),
                Step(7105, "scan_now", 1),
                Step(7105, "work", 6),
                Step(7105, "work", 0, "stop"),
                Step(7105, "work"),
                Step(7105, "work", 9),
            ),
            id="outage_on_a_book_outside_the_run",
        ),
        pytest.param(
            (
                Step(1, "work"),
                Step(2, "save_library", 1),
                Step(3, "save_library"),
                Step(4, "pause"),
                Step(5, "save_library"),
            ),
            id="library_added_back_while_paused",
        ),
        pytest.param(
            (
                Step(0, "work"),
                Step(1, "work"),
                Step(2, "work_on"),
                Step(3, "save_library", 1),
                Step(4, "save_library"),
                Step(5, "save_matching", 1),
                Step(6, "pause"),
                Step(7, "save_library"),
            ),
            id="library_added_back_with_prepared_books",
        ),
        pytest.param(
            (
                Step(1, "work"),
                Step(2, "save_library", 1),
                Step(3, "save_library"),
                Step(4, "pause"),
                Step(5, "save_library"),
                Step(6, "save_library", 2),
            ),
            id="another_library_after_one_added_back",
        ),
        pytest.param(
            (
                Step(0, "work"),
                Step(10, "work"),
                Step(20, "save_sources"),
                Step(30, "work", 6),
            ),
            id="unread_library_after_a_source_change",
        ),
        pytest.param(
            (
                Step(0, "work_on"),
                Step(0, "scan_now"),
                Step(0, "work"),
                Step(0, "save_sources"),
            ),
            id="source_change_in_the_second_of_scan_now",
        ),
        pytest.param(
            (
                Step(10, "work_on"),
                Step(20, "scan_now"),
                Step(30, "work"),
                Step(-50, "save_sources"),
            ),
            id="source_change_after_a_clock_step_back",
        ),
        pytest.param(
            (
                Step(0, "work", 4),
                Step(0, "work"),
                Step(0, "work"),
                Step(0, "pause"),
                Step(0, "work_on"),
                Step(0, "work_on"),
                Step(0, "work_on"),
                Step(0, "save_description"),
                Step(0, "resume"),
                Step(0, "save_description"),
            ),
            id="description_advice_saved_twice_in_a_second",
        ),
        pytest.param(
            (
                Step(0, "link_scan"),
                Step(0, "work", 3),
                Step(0, "work_on"),
                Step(0, "work_on"),
                Step(0, "work"),
                Step(0, "work"),
                Step(0, "work_on"),
                Step(-90, "work"),
                Step(-90, "save_description"),
                Step(-90, "pause"),
            ),
            id="resume_after_a_clock_step_back",
        ),
        pytest.param(
            (*(Step(0, "work_on"),) * 6, Step(0, "save_sources")),
            id="source_added_after_a_finished_scan",
        ),
        pytest.param(
            (
                *(Step(0, "work_on"),) * 6,
                Step(0, "pause"),
                Step(0, "save_sources"),
                Step(0, "resume"),
            ),
            id="source_added_while_paused",
        ),
        pytest.param(
            (
                *_prepared(0),
                Step(1, "save_policy"),
                *_prepared(1),
                Step(2, "save_library", 1),
                *_prepared(2),
            ),
            id="library_added_after_a_policy_save",
        ),
        pytest.param(
            (
                *_TWO_PREPARED,
                Step(2, "save_library", 1),
                Step(3, "save_policy"),
                Step(4, "save_library", 1),
            ),
            id="policy_saved_without_a_removed_library",
        ),
        pytest.param(
            (
                *_TWO_PREPARED,
                Step(2, "save_policy"),
                Step(3, "save_library", 1),
                *_prepared(3),
                Step(4, "save_policy"),
            ),
            id="library_removed_during_a_policy_save",
        ),
        pytest.param(
            (
                *_TWO_PREPARED,
                Step(2, "save_library", 1),
                Step(3, "pause"),
                Step(4, "save_library", 1),
                Step(5, "hand_back", 2),
            ),
            id="field_given_back_in_a_library_waiting_for_resume",
        ),
        pytest.param(
            (
                *_TWO_PREPARED,
                Step(2, "save_library", 1),
                Step(3, "pause"),
                Step(4, "save_library", 1),
                Step(5, "save_policy"),
                Step(6, "resume"),
            ),
            id="policy_saved_with_a_library_waiting_for_resume",
        ),
        pytest.param(
            (
                *_TWO_PREPARED,
                Step(2, "save_library", 1),
                Step(3, "pause"),
                Step(4, "save_library", 1),
                Step(5, "save_policy"),
                Step(6, "save_sources"),
            ),
            id="source_ticked_with_a_library_waiting_for_resume",
        ),
        pytest.param(
            (
                *_prepared(0),
                Step(1, "save_policy"),
                Step(1, "work"),
                Step(1, "work"),
                Step(2, "save_library", 1),
                *(Step(80, "work_on", 4),) * 6,
            ),
            id="book_gone_between_a_policy_save_and_its_projection",
        ),
        pytest.param(
            (*_TWO_PREPARED, Step(2, "hand_back"), Step(3, "scan_now")),
            id="scan_now_on_a_scan_from_before_a_save",
        ),
        pytest.param(
            (*_prepared(0), Step(1, "hand_back"), Step(2, "work", 0, "save_policy")),
            id="policy_saved_while_a_cover_is_compared",
        ),
        pytest.param(
            (
                *_prepared(0),
                Step(1, "scan_now"),
                Step(1, "work", 3),
                Step(1, "work"),
                Step(2, "save_policy"),
            ),
            id="policy_saved_while_a_changed_book_is_prepared",
        ),
        pytest.param(
            (
                *(Step(0, "work"),) * 4,
                Step(1, "save_policy"),
                Step(2, "save_matching", 1),
            ),
            id="policy_and_matching_saved_before_a_first_projection",
        ),
        pytest.param(
            (*_prepared(0), Step(9, "save_policy"), *(Step(0, "work_on"),) * 6),
            id="policy_transition_after_a_clock_step_back",
        ),
    ),
)
def test_steps_that_could_cost_the_store_or_a_save(
    tmp_path: Path, steps: tuple[Step, ...]
) -> None:
    run(tmp_path / "store.sqlite3", steps)


def test_automatic_confirmed_with_a_library_waiting_for_resume(
    tmp_path: Path,
) -> None:
    """Confirming decides every current book again. A library added back during
    a pause has books too, and Resume is what enrolls it in a run (#2938)."""
    model = PreparationStoreModel(tmp_path / "store.sqlite3")
    try:
        for step in (
            *_TWO_PREPARED,
            Step(2, "save_library", 1),
            Step(3, "pause"),
            Step(4, "save_library", 1),
        ):
            model.play(step)
        assert model.root.activate_qualified_automatic(model.now) == "automatic"
        # Every step ends with a start of the store it leaves.
        model.play(Step(5, "poll"))
        model.settle()
    finally:
        model.close()


@pytest.mark.parametrize(
    "back",
    (
        pytest.param((Step(4, "save_library", 1),), id="while_running"),
        pytest.param(
            (Step(4, "pause"), Step(5, "save_library", 1), Step(6, "resume")),
            id="while_paused",
        ),
        pytest.param(
            (*_prepared(4), Step(5, "restart"), Step(6, "save_library", 1)),
            id="after_a_restart",
        ),
    ),
)
def test_a_library_added_back_is_decided_in_automatic_confirmed_without_it(
    tmp_path: Path, back: tuple[Step, ...]
) -> None:
    """Confirming projected a removed library's books too, which opened its
    closed scan again: the save that added the library back was refused. It is
    left alone, and its books are decided when it is enrolled (#2953)."""
    model = PreparationStoreModel(tmp_path / "store.sqlite3")
    books = (
        "SELECT DISTINCT stage FROM review_preparation_work WHERE library_name=?",
        ("fiction",),
    )
    try:
        for step in (
            *_TWO_PREPARED,
            Step(2, "save_library", 1),
            Step(3, "confirm_automatic"),
        ):
            model.play(step)
        assert model.root.shadow_posture() == "automatic"
        assert model.root._connection.execute(*books).fetchall() == [("complete",)]
        for step in back:
            model.play(step)
        assert model.root._connection.execute(*books).fetchall() == [("projection",)]
        # Settling requires every current case to be decided in Automatic.
        model.settle()
    finally:
        model.close()


@pytest.mark.parametrize("named", (False, True), ids=("stored", "file"))
def test_automatic_decides_the_libraries_of_the_settings_in_use(
    tmp_path: Path, named: bool
) -> None:
    """Stored settings name the libraries. Where a file does, a store beside it
    can still hold an older list, which decides nothing (#3048)."""
    model = PreparationStoreModel(tmp_path / "store.sqlite3")
    try:
        for step in (*_TWO_PREPARED, Step(2, "save_library", 1)):
            model.play(step)
        model.root.activate_qualified_automatic(
            model.now, ("fiction",) if named else None
        )
        assert model.root._connection.execute(
            "SELECT DISTINCT library_name,stage FROM review_preparation_work "
            "ORDER BY library_name"
        ).fetchall() == [
            ("ebooks", "complete" if named else "projection"),
            ("fiction", "projection" if named else "complete"),
        ]
    finally:
        model.close()


def _policies_of_books(model: PreparationStoreModel, library: str) -> set[str]:
    """The policies a library's books, none with a case, are proposed under."""
    works = model.root._connection.execute(
        "SELECT work.outcome,json_extract(proposal.document,'$.resolved_policy_id') "
        "FROM review_preparation_work work JOIN proposal_sets proposal "
        "ON proposal.proposal_set_id=work.proposal_set_id "
        "WHERE work.library_name=?",
        (library,),
    ).fetchall()
    assert {outcome for outcome, _ in works} == {"no_case"}
    return {policy for _, policy in works}


@pytest.mark.parametrize(
    "after",
    (
        pytest.param((), id="scanned_at_once"),
        # The save stores a resolution for the library before its scan.
        pytest.param((Step(6, "save_policy"),), id="another_policy_saved_first"),
    ),
)
def test_a_library_added_back_proposes_a_book_with_nothing_to_review_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: tuple[Step, ...]
) -> None:
    """A policy saved while its library was removed can ask about a book that
    had nothing to review. No case says so, so only the discovery after the
    library is added back can propose the book again (#2942)."""
    for module in (review_cases, review_preparation):
        monkeypatch.setattr(module, "is_actionable", lambda _proposal: False)
    model = PreparationStoreModel(tmp_path / "store.sqlite3")
    try:
        for step in (
            *_TWO_PREPARED,
            Step(2, "save_library", 1),
            Step(3, "save_policy"),
            Step(4, "pause"),
            Step(5, "save_library", 1),
            *after,
        ):
            model.play(step)
        model.settle()
        assert _policies_of_books(model, "fiction") == {
            model.root.current_resolved_policy_id("fiction")
        }
    finally:
        model.close()


def test_leaving_automatic_first_still_proposes_a_library_added_back_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preview resolves every configured library when each one the last policy
    save stored a resolution for has been removed. A library added back since
    then has a resolution before its scan, and still missed that save (#2942).
    The same libraries as at first are configured again: with any other set,
    every book is read again anyway."""
    for module in (review_cases, review_preparation):
        monkeypatch.setattr(module, "is_actionable", lambda _proposal: False)
    model = PreparationStoreModel(tmp_path / "store.sqlite3")
    connection = model.root._connection
    try:
        for step in (
            *_prepared(0),
            Step(1, "save_library", 1),
            Step(2, "save_library", 0),
            Step(3, "save_policy"),
            *_prepared(3),
            Step(4, "pause"),
            Step(5, "save_library", 0),
            Step(6, "save_library", 1),
        ):
            model.play(step)
        assert model.root.activate_qualified_automatic(model.now) == "automatic"
        # An automatic decision for Preview to reconcile, which the model's
        # books never have: a temporary table stands in front of the real one.
        connection.execute(
            "CREATE TEMP TABLE automatic_decisions AS "
            "SELECT * FROM main.automatic_decisions"
        )
        connection.execute("INSERT INTO temp.automatic_decisions DEFAULT VALUES")
        connection.commit()
        generation = connection.execute(
            "SELECT generation FROM metadata_policy_state"
        ).fetchone()[0]
        assert model.root.enter_shadow_preview(model.now, ("ebooks",)) == "preview"
        connection.execute("DROP TABLE temp.automatic_decisions")
        connection.commit()
        assert connection.execute(
            "SELECT library_name FROM metadata_policy_resolutions WHERE generation=?",
            (generation + 1,),
        ).fetchall() == [("ebooks",)]
        model.settle()
        assert _policies_of_books(model, "ebooks") == {
            model.root.current_resolved_policy_id("ebooks")
        }
    finally:
        model.close()


def test_a_seed_always_plays_the_same_way(tmp_path: Path) -> None:
    (tmp_path / "first").mkdir(mode=0o700)
    (tmp_path / "second").mkdir(mode=0o700)

    first = run(tmp_path / "first" / "store.sqlite3", plan(3, 12))
    second = run(tmp_path / "second" / "store.sqlite3", plan(3, 12))

    assert first.trace == second.trace


def test_the_model_reports_a_store_the_next_start_refuses(tmp_path: Path) -> None:
    model = PreparationStoreModel(tmp_path / "store.sqlite3")
    try:
        model.play(Step(0, "work"))
        # The model owns this connection; a row no product write can leave.
        model.root._connection.execute(
            "UPDATE review_preparation_presentation SET total=0 WHERE row_kind='run'"
        )
        model.root._connection.commit()
        with pytest.raises(StoreModelFailure, match="the next start is refused"):
            model.play(Step(1, "poll"))
    finally:
        model.close()


def test_the_model_reports_a_result_a_stage_could_not_keep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object) -> str:
        raise MetadataReportError("review preparation persistence failed")

    monkeypatch.setattr(SQLiteMetadataReportRepository, "publish_proposal", refuse)

    with pytest.raises(StoreModelFailure, match="a stage could not keep its result"):
        run(tmp_path / "store.sqlite3", (Step(0, "work"), Step(1, "work_on")))


def test_the_model_reports_a_scan_lost_while_it_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next poll reads the library again, so only the scan itself shows it."""
    complete = SQLiteMetadataReportRepository.complete_review_discovery
    refusals = [MetadataReportError("review preparation persistence failed")]

    def refuse_once(
        store: SQLiteMetadataReportRepository, *args: Any, **kwargs: Any
    ) -> object:
        if refusals:
            raise refusals.pop()
        return complete(store, *args, **kwargs)

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "complete_review_discovery", refuse_once
    )

    with pytest.raises(StoreModelFailure, match="a stage could not keep its result"):
        run(tmp_path / "store.sqlite3", ())


def test_the_model_reports_a_save_that_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = PreparationStoreModel(tmp_path / "store.sqlite3")
    monkeypatch.setattr(OwnerSettingsStore, "write", lambda *_args, **_kwargs: None)
    try:
        with pytest.raises(
            StoreModelFailure, match="the saved settings are not the stored ones"
        ):
            model.play(Step(0, "save_matching", 1))
    finally:
        model.close()
