"""An ebook with no series is written the whole list it is offered (#3074)."""

import json
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.automatic_refusal import AUTOMATIC_REFUSAL_TEXT
from mechanical_librarian.domain.metadata_report import MetadataReport, TargetSeries
from tests.support.audiobook_reports import publish_audiobook_preview
from tests.support.automatic_title import attention_item, case_field, queued_write
from tests.support.owner_values import OwnerStore, rewritten
from tests.support.same_name_series import same_name_series_report
from tests.support.title_group_books import (
    asking_store,
    checked_answers,
    title_group_book,
)

_LIST = [
    {"name": "Reading Order", "sequence": "1"},
    {"name": "Wider World", "sequence": "8"},
]
# As Audiobookshelf keeps it: its own order, another book's capitals.
_KEPT = (TargetSeries("Wider world", "8"), TargetSeries("reading order", "1"))


def _store(
    tmp_path: Path, second: str = "Wider World"
) -> tuple[OwnerStore, MetadataReport]:
    report = same_name_series_report(
        "ebook", name="Reading Order", second_series=(second, "8")
    )
    store = OwnerStore(tmp_path, None)
    store.automatic("series", "source_order", report.target.library)
    store.publish(report)
    return store, report


def _series_edits(store: OwnerStore) -> int:
    (count,) = store.repository._connection.execute(
        "SELECT count(*) FROM owner_library_edits WHERE destination='series'"
    ).fetchone()
    return int(count)


def test_automatic_writes_the_whole_list_and_knows_it_when_read_again(
    tmp_path: Path,
) -> None:
    store, report = _store(tmp_path)
    queued = queued_write(store, "series")
    assert queued is not None
    written = store.write(queued)
    assert written.state == "verified"
    assert written.plan.desired_value == _LIST

    # Audiobookshelf's own order and capitals are no change by the owner.
    store.publish(rewritten(report, series=_KEPT))
    assert _series_edits(store) == 0
    assert attention_item(store, "series") is None
    # A series taken out, or a number changed, is.
    store.publish(rewritten(report, series=_KEPT[:1]))
    assert _series_edits(store) == 1
    assert queued_write(store, "series") is None
    store.close()


def test_a_list_only_partly_taken_is_not_called_written(tmp_path: Path) -> None:
    store, _ = _store(tmp_path)
    queued = queued_write(store, "series")
    assert queued is not None
    operation = store.plan(queued)
    store.target.after_apply = lambda plan: store.target.drift(plan, _LIST[:1])
    store.service.apply(operation.plan.plan_id)
    settled = store.service.reconcile(operation.plan.plan_id)
    assert (settled.state, settled.failure) == ("stale", "third_value")
    store.close()


def test_a_list_with_an_author_series_is_offered_whole(tmp_path: Path) -> None:
    store, _ = _store(tmp_path, "Target Author Collection")
    assert queued_write(store, "series") is None
    assert attention_item(store, "series") is not None
    field = case_field(store, "series")
    assert AUTOMATIC_REFUSAL_TEXT["series_author_grouping"] in json.dumps(field)
    (offered,) = cast("list[dict[str, object]]", field["proposed_values"])
    names = [item["name"] for item in cast("list[dict[str, str]]", offered["value"])]
    assert names == ["Reading Order", "Target Author Collection"]
    store.close()


@pytest.mark.parametrize(
    ("kept", "outcome"),
    (
        pytest.param(_KEPT, "carried", id="the-librarys-order-and-capitals"),
        pytest.param(_KEPT[:1], "target_changed", id="one-taken-out"),
    ),
)
def test_your_own_list_is_asked_again_only_when_a_series_changed(
    tmp_path: Path, kept: tuple[TargetSeries, ...], outcome: str
) -> None:
    """The sources still differ, so the question stands beside your answer."""
    store = asking_store(tmp_path)
    store.publish(title_group_book())
    entered = {"kind": "series", "value": _LIST}
    store.write(store.decide("owner_entered", entered, destination="series"))
    store.publish(rewritten(title_group_book(), series=kept))
    assert checked_answers(store) == {"series": outcome}
    store.close()


def test_an_audiobook_is_still_written_the_first_series(tmp_path: Path) -> None:
    report = same_name_series_report(
        "audiobook", name="Reading Order", second_series=("Wider World", "8")
    )
    with closing(open_repository(tmp_path / "series.sqlite")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository,
            report,
            ("series", "title_layout"),
            selected_options={
                "series": "primary_narrative",
                "title_layout": "preserve",
            },
        )
        repository.persist_shadow_outcome(case_id, 4)
        decision = next(
            value
            for value in map(
                AutomaticDecision.from_json,
                repository.get_review_case_decisions(case_id),
            )
            if value.destination == "series"
        )
        source = repository.field_effect_authority_source(decision)
        assert source["decision_value"] == {"kind": "series", "value": _LIST[:1]}
