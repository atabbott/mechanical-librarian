"""Title, subtitle and series answers are asked again one by one (#2986).

Each proof publishes a book through the real store, answers one of the three,
and publishes the book again with other choices, within a release or across
an upgrade that rebuilt the derived tables. An answer recorded before #2986
keeps an offer half over all three fields, as `_before_2986` records it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from mechanical_librarian.domain import decision_question
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.automatic_title import activate_policy, title_profile
from tests.support.owner_field_record import assert_record_recomputes
from tests.support.owner_values import OwnerStore, rewritten
from tests.support.proposal_evidence import _claim
from tests.support.provider_recovery_rail import (
    _automatic_series_report,
    _series_provider,
)
from tests.support.question_outcomes import regenerate_store

_ASKED = title_profile("Ask", "ask")


def _book(
    *,
    titles: tuple[str, str] = ("Plain Work", "Other Work"),
    series: tuple[str, str] = ("Tawny Order", "Elder Realm"),
) -> MetadataReport:
    """One book whose two sources each state a title and a series."""
    return _automatic_series_report(
        *(
            _series_provider(
                name,
                f"{name}-1",
                name,
                (
                    _claim(
                        name,
                        f"{name}-1",
                        ClaimKind.SERIES,
                        membership,
                        scope=ClaimScope.WORK,
                        order=0,
                    ),
                    _claim(
                        name,
                        f"{name}-1",
                        ClaimKind.SERIES_SEQUENCE,
                        "3",
                        scope=ClaimScope.WORK,
                        order=1,
                    ),
                ),
                current_title=title,
            )
            for name, title, membership in zip(
                ("hardcover", "open_library"), titles, series, strict=True
            )
        )
    )


_OTHER_CHOICES = {
    "title": _book(titles=("Plain Work", "Third Work")),
    "series": _book(series=("Tawny Order", "Distant Shore")),
}


@contextmanager
def _before_2986(monkeypatch: pytest.MonkeyPatch, before: bool) -> Iterator[None]:
    """Record answers as a build before #2986 did: over all three fields."""
    with monkeypatch.context() as patched:
        if before:
            patched.setattr(
                decision_question, "_own", lambda members, _destination: list(members)
            )
        yield


def _store(tmp_path: Path) -> OwnerStore:
    store = OwnerStore(tmp_path, None)
    store.repository.enter_shadow_preview(1, ())
    activate_policy(store, _ASKED, MetadataPolicyProfile.builtin(), "ebooks")
    return store


def _choose(store: OwnerStore, destination: str) -> HumanDecision:
    proposal = next(
        value for value in store.case.proposals if value["destination"] == destination
    )
    return store.decide(
        "accept",
        proposal["result"]["alternatives"][0]["value"],
        destination=destination,
    )


def _checked(store: OwnerStore) -> dict[str, str]:
    """What the check did with each field's answer on the current case."""
    return dict(
        store.repository._connection.execute(
            "SELECT record.destination,outcome.outcome FROM carry_outcomes outcome "
            "JOIN human_decisions record ON record.decision_id=outcome.answer_id "
            "WHERE outcome.review_case_id=?",
            (store.case.review_case_id,),
        ).fetchall()
    )


@pytest.mark.parametrize("before", (False, True), ids=("own_half", "shared_half"))
@pytest.mark.parametrize("across", ("reading", "upgrade"))
@pytest.mark.parametrize("changed", ("title", "series", "neither"))
def test_an_answer_is_asked_again_only_when_its_own_choices_changed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    changed: str,
    across: str,
    before: bool,
) -> None:
    """The three cases of #2986: a series answer whose title choices change
    and a title answer whose series choices change are carried, and the field
    whose own choices changed is asked. An answer kept over all three fields
    is read the same way while its own case is stored; an upgrade removes
    that case, so there it is carried only where nothing changed."""
    store = _store(tmp_path)
    store.publish(_book())
    first = store.case.review_case_id
    with _before_2986(monkeypatch, before):
        for field in ("title", "series"):
            _choose(store, field)
    if across == "upgrade":
        store = regenerate_store(store)
    book = _OTHER_CHOICES.get(changed) or rewritten(_book(), publisher="Elsewhere")
    store.publish(book)
    assert store.case.review_case_id != first

    unreadable = before and across == "upgrade" and changed != "neither"
    assert _checked(store) == {
        field: "question_changed" if field == changed or unreadable else "carried"
        for field in ("title", "series")
    }
    assert_record_recomputes(store.repository._connection)

    # A carried answer keeps its own half, whichever half it came with, so
    # the next upgrade asks only what changed after it.
    if changed == "neither":
        store = regenerate_store(store)
        store.publish(rewritten(_OTHER_CHOICES["title"], publisher="Elsewhere"))
        assert _checked(store) == {"title": "question_changed", "series": "carried"}
        assert_record_recomputes(store.repository._connection)
    store.close()


def test_a_waiting_title_on_ignore_does_not_wait_for_a_series_asked_again(
    tmp_path: Path,
) -> None:
    """A title choice not yet written is carried after Title is set to Ignore
    (#2721), whatever became of the series choice beside it."""
    store = _store(tmp_path)
    store.publish(_book())
    for field in ("title", "series"):
        _choose(store, field)
    activate_policy(store, title_profile("Ignore", "ignore"), _ASKED, "ebooks")
    store.publish(_OTHER_CHOICES["series"])

    assert _checked(store) == {"title": "carried", "series": "question_changed"}
    assert_record_recomputes(store.repository._connection)
    store.close()


@pytest.mark.parametrize("widened", (True, False), ids=("changed", "same"))
def test_a_changed_book_matching_level_still_asks_the_title_with_its_series(
    tmp_path: Path, widened: bool
) -> None:
    """The later case is read at another Book matching level before the
    answered one is checked at it: a title whose own choices stand is asked
    again where the level changed what the series offers."""
    from tests.support.book_matching_changes import _change, _check

    store = _store(tmp_path)
    level = WorkIdentityLevel.TITLE_AND_CREATOR
    _change(store, level, 2)
    store.publish(_book())
    assert _check(store, 3) in {"reconciled", "current"}
    _choose(store, "title")
    if widened:
        _change(store, WorkIdentityLevel.TITLE_AND_CREATOR_EXACT, 4)
    store.publish(_OTHER_CHOICES["series"])
    _check(store, 5)

    assert _checked(store) == {"title": "question_changed" if widened else "carried"}
    assert_record_recomputes(store.repository._connection)
    store.close()
