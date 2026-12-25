"""A value changed in Audiobookshelf is the owner's (ADR-0085, Amendment 7).

Before the amendment Automatic wrote its value again over a field the owner
had changed by hand in Audiobookshelf after Automatic's own write: the next
read of the book saw the hand-typed value as just another current value,
and the sources still agreed on theirs. The audit of automatic decision paths
proved it on main 0b1290a, where each test marked so here failed. Synthetic
fixtures only.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.ledger_migrations import (
    LEDGER_MIGRATIONS,
)
from mechanical_librarian.application.review_web import LIBRARY_EDIT_HELD_TEXT
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    provider_access_time,
)
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.automatic_title import (
    ORIGINAL,
    SOURCES,
)
from tests.support.automatic_title import attention_item as _attention
from tests.support.automatic_title import (
    automatic_writes_first as _automatic_writes_first,
)
from tests.support.automatic_title import case_field as _field
from tests.support.automatic_title import queued_write as _queued
from tests.support.automatic_title import title_store as _store
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.owner_field_record import (
    record_recomputes,  # noqa: F401
    resume,
)
from tests.support.owner_values import OwnerStore, rewritten

TYPED = "Typed In Audiobookshelf"
_LATER = "Different Example Title"  # what the sources agree on later


def _edits(store: OwnerStore) -> list[tuple[str, str, str]]:
    return [
        (str(row[0]), str(row[1]), str(row[2]))
        for row in store.repository._connection.execute(
            "SELECT destination,basis_kind,observed_value_document "
            "FROM owner_library_edits ORDER BY ordinal"
        )
    ]


def _read_again(report: MetadataReport, *, at: float) -> MetadataReport:
    """The same values read from the library again later: each source's
    access time is new, so the report is a new one."""
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=tuple(
            replace(provider, accessed_at=provider_access_time(at))
            for provider in report.providers
        ),
    )


def _edited(tmp_path: Path):
    store, report, _ = _store(tmp_path)
    _automatic_writes_first(store, report)
    edited = rewritten(report, title=TYPED)
    store.publish(edited)
    return store, report, edited


# Failed on 0b1290a: Automatic queued "Example Title" over the hand edit.
def test_automatic_leaves_a_title_changed_in_audiobookshelf(tmp_path: Path) -> None:
    store, _, edited = _edited(tmp_path)
    assert _queued(store) is None
    assert _edits(store) == [("title", "write", f'"{TYPED}"')]
    field = _field(store, "title")
    assert field["automatic_withheld_reason"] == LIBRARY_EDIT_HELD_TEXT
    assert field["automatic_decision"] is None
    actions = field["decision_actions"]
    assert isinstance(actions, list) and "keep_current" in actions
    # A later read of the book, with another field changed, still holds it.
    store.publish(rewritten(edited, publisher="Changed Elsewhere"))
    assert _queued(store) is None
    assert len(_edits(store)) == 1
    store.close()


def test_the_changed_title_is_asked_in_attention(tmp_path: Path) -> None:
    store, _, _ = _edited(tmp_path)
    assert _attention(store, "title") is not None
    store.close()


def test_a_value_read_back_unchanged_is_not_an_edit(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    _automatic_writes_first(store, report)
    store.publish(rewritten(report, title=SOURCES, publisher="Changed Elsewhere"))
    assert _edits(store) == []
    store.close()


def test_a_value_the_product_never_wrote_is_not_an_edit(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    store.publish(report)
    assert _queued(store) is not None
    assert _edits(store) == []
    store.close()


# The owner's answer replaces the edit as the field's hold, which Resume then
# hands back to Automatic like any answer; a later hand edit is noticed anew.
def test_an_answer_holds_until_resume_and_a_new_edit_is_noticed(
    tmp_path: Path,
) -> None:
    store, _, edited = _edited(tmp_path)
    store.decide("keep_current")
    assert store.patches == [store.patches[0]]  # keeping writes nothing
    store.publish(rewritten(edited, publisher="Changed Elsewhere"))
    assert _queued(store) is None
    assert _field(store, "title")["automatic_withheld_reason"] != (
        LIBRARY_EDIT_HELD_TEXT
    )
    assert resume(store.repository, store.case.review_case_id, "title", store.clock())
    queued = _queued(store)
    assert queued is not None
    written = store.write(queued)
    assert (written.plan.pre_value, written.plan.desired_value) == (TYPED, SOURCES)
    store.publish(rewritten(edited, title=SOURCES, publisher="Changed Elsewhere"))
    assert len(_edits(store)) == 1
    store.publish(rewritten(edited, title="Typed Again", publisher="Changed Elsewhere"))
    assert _queued(store) is None
    assert [value[2] for value in _edits(store)] == [f'"{TYPED}"', '"Typed Again"']
    store.close()


# Automatic found the library already right and wrote nothing; a hand edit
# after that keep is the owner's too.
def test_a_change_after_an_automatic_keep_is_the_owners(tmp_path: Path) -> None:
    report, category, option, destination = _automatic_no_change_inputs(
        "ordinary_title"
    )
    store = OwnerStore(tmp_path, None)
    store.automatic(category, option, report.target.library)
    store.publish(report)
    keep = _queued(store, destination)
    assert keep is not None and keep.outcome == "keep_current"
    assert store.repository.record_current_field_effect_no_change(keep, store.clock())
    store.publish(rewritten(report, title=TYPED))
    assert _edits(store) == [("title", "no_change", f'"{TYPED}"')]
    assert _field(store, "title")["automatic_withheld_reason"] == (
        LIBRARY_EDIT_HELD_TEXT
    )
    store.close()


# A write planned before the hand edit needs no check of its own: the guard
# reads the library before sending and finds the planned pre-image gone.
def test_a_write_planned_before_the_edit_goes_stale(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    store.publish(report)
    queued = _queued(store)
    assert queued is not None
    operation = store.plan(queued)
    store.target._write(operation.plan, TYPED)  # the owner's edit
    applied = store.service.apply(operation.plan.plan_id)
    assert (applied.state, applied.failure) == ("stale", "target_changed")
    assert store.patches == []
    store.close()


# Found by review: the case that wrote, projected again from what it read
# before its write, is not the owner's change.
def test_the_writing_case_projected_again_notices_nothing(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    store.publish(report)
    queued = _queued(store)
    assert queued is not None
    store.write(queued)
    store.repository.persist_shadow_outcome(store.case.review_case_id, store.clock())
    assert _edits(store) == []
    store.publish(rewritten(report, title=SOURCES))
    assert _edits(store) == []
    store.close()


# Found in the owner's review of #2394: undoing Automatic's write by hand puts
# back the very values the write was decided over. A new read of the book is a
# new report even so, and is not mistaken for the old one projected again.
def test_putting_the_original_title_back_is_noticed(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    _automatic_writes_first(store, report)
    undone = _read_again(rewritten(report, title=ORIGINAL), at=1_900_000_000.0)
    assert undone.report_id != report.report_id
    store.publish(undone)
    assert _edits(store) == [("title", "write", f'"{ORIGINAL}"')]
    assert _queued(store) is None
    assert _field(store, "title")["automatic_withheld_reason"] == (
        LIBRARY_EDIT_HELD_TEXT
    )
    store.close()


# Found by review: once Resume is asked, the library's value counts again only
# against a later write or keep, so Resume hands the field back even where the
# value is not the product's last.
def test_resume_hands_back_a_field_edited_while_answered(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    _automatic_writes_first(store, report)
    store.write(store.decide("owner_entered", {"kind": "text", "value": "Mine"}))
    store.publish(rewritten(report, title="Mine"))
    edited = rewritten(report, title=TYPED)
    store.publish(edited)  # the record holds: nothing is noticed
    assert _edits(store) == []
    assert resume(store.repository, store.case.review_case_id, "title", store.clock())
    assert _queued(store) is not None
    store.publish(rewritten(edited, publisher="Changed Elsewhere"))
    assert _edits(store) == []
    assert _queued(store) is not None
    store.close()


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let a test stop the store's clock: while `store.frozen` is set, every
    clock reading, the guarded application's too, is that second."""
    ticking = OwnerStore.clock

    def clock(self: OwnerStore) -> int:
        frozen = getattr(self, "frozen", None)
        return ticking(self) if frozen is None else int(frozen)

    monkeypatch.setattr(OwnerStore, "clock", clock)


# Found in the owner's review of #2394: Resume and the write it led to landed in
# the same second, and the Resume hid every later change against that write.
# Resume and write logs share only a clock in whole seconds, so a tie counts
# the Resume as before the write.
@pytest.mark.usefixtures("frozen_clock")
def test_a_resume_in_the_same_second_as_its_write_hides_no_later_change(
    tmp_path: Path,
) -> None:
    store, _, edited = _edited(tmp_path)
    store.decide("keep_current")
    store.publish(rewritten(edited, publisher="Changed Elsewhere"))
    store.frozen = 1100
    assert resume(store.repository, store.case.review_case_id, "title", store.clock())
    queued = _queued(store)
    assert queued is not None
    store.write(queued)
    store.publish(rewritten(edited, title=SOURCES, publisher="Changed Elsewhere"))
    store.frozen = None
    assert len(_edits(store)) == 1
    store.publish(rewritten(edited, title="Typed Again", publisher="Changed Elsewhere"))
    assert _queued(store) is None
    assert [value[2] for value in _edits(store)] == [f'"{TYPED}"', '"Typed Again"']
    store.close()


# The other order in one second: the write the field was answered with, a hand
# edit while the answer held, then Resume. The tie is read the same way, so the
# change is asked rather than written over; Resume hands the field back only
# from a later second (test above this one's neighbour).
@pytest.mark.usefixtures("frozen_clock")
def test_a_resume_in_the_same_second_as_the_write_before_it_asks_the_change(
    tmp_path: Path,
) -> None:
    store, report, _ = _store(tmp_path)
    _automatic_writes_first(store, report)
    store.frozen = 1100
    store.write(store.decide("owner_entered", {"kind": "text", "value": "Mine"}))
    store.publish(rewritten(report, title="Mine"))
    edited = rewritten(report, title=TYPED)
    store.publish(edited)
    assert resume(store.repository, store.case.review_case_id, "title", store.clock())
    store.frozen = None
    store.publish(rewritten(edited, publisher="Changed Elsewhere"))
    assert [value[2] for value in _edits(store)] == [f'"{TYPED}"']
    assert _queued(store) is None
    assert _field(store, "title")["automatic_withheld_reason"] == (
        LIBRARY_EDIT_HELD_TEXT
    )
    store.close()


def test_resume_hands_back_a_field_edited_twice_before_its_answer(
    tmp_path: Path,
) -> None:
    store, _, edited = _edited(tmp_path)
    store.publish(rewritten(edited, title="Typed Twice"))
    assert len(_edits(store)) == 1  # already held
    store.decide("keep_current")
    assert resume(store.repository, store.case.review_case_id, "title", store.clock())
    store.repository.persist_shadow_outcome(store.case.review_case_id, store.clock())
    assert len(_edits(store)) == 1
    assert _queued(store) is not None
    store.close()


# Withdrawing the answer gives the field back to the change, as to an
# earlier answer: it is asked again and Automatic stays off it.
def test_withdrawing_the_answer_gives_the_field_back_to_the_change(
    tmp_path: Path,
) -> None:
    store, _, edited = _edited(tmp_path)
    store.decide("keep_current")
    assert _field(store, "title")["automatic_withheld_reason"] != (
        LIBRARY_EDIT_HELD_TEXT
    )
    store.decide("withdraw")
    store.publish(rewritten(edited, publisher="Changed Elsewhere"))
    assert _field(store, "title")["automatic_withheld_reason"] == (
        LIBRARY_EDIT_HELD_TEXT
    )
    assert _queued(store) is None
    store.close()


# Found by review: a one-character value is a value like any other.
def test_a_one_character_change_is_recorded(tmp_path: Path) -> None:
    store, report, _ = _store(tmp_path)
    _automatic_writes_first(store, report)
    store.publish(rewritten(report, title="V"))
    assert _edits(store) == [("title", "write", '"V"')]
    store.close()


def test_the_ledger_migration_adds_the_table() -> None:
    # The step from format 7, whatever later formats add (#2773).
    (migration,) = (step for step in LEDGER_MIGRATIONS if step.source == 7)
    assert ("table", "owner_library_edits") in migration.created


# Found by the second review of #2394: a retry that a read showed had not
# landed hid a hand edit beside it, and Automatic wrote over the owner's value.
# Only a value an unverified write would leave is the product's.
def test_a_hand_edit_beside_a_retry_known_not_to_have_landed_is_noticed(
    tmp_path: Path,
) -> None:
    store, report, _ = _store(tmp_path)
    _automatic_writes_first(store, report)
    second = isbn_title_report(current=SOURCES, titles=(_LATER,))
    store.publish(second)
    queued = _queued(store)
    assert queued is not None
    operation = store.plan(queued)
    store.target.ambiguous_next = "pre"  # an odd answer; nothing written
    waiting = store.service.apply(operation.plan.plan_id)
    assert (waiting.state, waiting.failure) == ("retryable", "not_applied")
    store.target._write(operation.plan, TYPED)  # the owner's hand edit
    store.publish(rewritten(second, title=TYPED))
    assert _edits(store) == [("title", "write", f'"{TYPED}"')]
    again = _queued(store)
    if again is not None:
        store.write(again)
    assert store.target.read(operation.plan).value == TYPED
    store.close()


def _lost_after_send(plan: object) -> None:
    raise RuntimeError("connection lost after the request was sent")


# Found by the second review of #2394: Automatic's own write that landed
# without a read-back, then ended without one, read as a hand edit.
@pytest.mark.parametrize("ending", ["abandon", "backup", "capability"])
def test_automatics_own_write_landed_unverified_is_not_a_hand_edit(
    tmp_path: Path, ending: str
) -> None:
    store, report, _ = _store(tmp_path)
    _automatic_writes_first(store, report)
    second = isbn_title_report(current=SOURCES, titles=(_LATER,))
    store.publish(second)
    queued = _queued(store)
    assert queued is not None
    operation = store.plan(queued)
    store.target.after_apply = _lost_after_send  # lands; the answer is lost
    applied = store.service.apply(operation.plan.plan_id)
    assert (applied.state, applied.failure) == ("retryable", "target_failure")
    assert store.target.read(operation.plan).value == _LATER
    if ending == "abandon":
        ended = store.service.abandon(operation.plan.plan_id)
    elif ending == "backup":
        store.service._backup.ready_value = False
        ended = store.service.apply(operation.plan.plan_id)
    else:
        store.service._capabilities.digest = "d" * 64
        ended = store.service.apply(operation.plan.plan_id)
    assert ended.state in {"abandoned", "stale"}
    store.publish(rewritten(second, title=_LATER))
    assert _edits(store) == []
    assert _field(store, "title")["automatic_withheld_reason"] != (
        LIBRARY_EDIT_HELD_TEXT
    )
    store.close()
