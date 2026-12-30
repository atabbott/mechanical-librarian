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

from mechanical_librarian.application.metadata_report import (
    ProviderLaneResult,
    TargetSnapshot,
    metadata_discovery_plan,
    provider_observation,
)
from mechanical_librarian.domain import decision_question
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderQueryKind,
    ProviderStatus,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.automatic_title import activate_policy, title_profile
from tests.support.book_matching_changes import _change
from tests.support.owner_field_record import assert_record_recomputes
from tests.support.owner_values import OwnerStore, rewritten
from tests.support.proposal_evidence import _claim
from tests.support.provider_recovery_rail import (
    _automatic_series_fields,
)
from tests.support.question_outcomes import regenerate_store
from tests.support.refused_identities import PROVIDER
from tests.support.title_group_books import (
    ASKED,
    asking_store,
    checked_answers,
    title_group_book,
)

_SERIES_IGNORED = MetadataPolicyProfile.create(
    "Series ignored",
    dict(ASKED.options),
    dict(ASKED.destinations) | {"series": "ignore"},
)


_OTHER_CHOICES = {
    "title": title_group_book(titles=("Plain Work", "Third Work")),
    "series": title_group_book(series=("Tawny Order", "Distant Shore")),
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


def _choose(store: OwnerStore, destination: str) -> HumanDecision:
    proposal = next(
        value for value in store.case.proposals if value["destination"] == destination
    )
    return store.decide(
        "accept",
        proposal["result"]["alternatives"][0]["value"],
        destination=destination,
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
    store = asking_store(tmp_path)
    store.publish(title_group_book())
    first = store.case.review_case_id
    with _before_2986(monkeypatch, before):
        for field in ("title", "series"):
            _choose(store, field)
    if across == "upgrade":
        store = regenerate_store(store)
    book = _OTHER_CHOICES.get(changed) or rewritten(
        title_group_book(), publisher="Elsewhere"
    )
    store.publish(book)
    assert store.case.review_case_id != first

    unreadable = before and across == "upgrade" and changed != "neither"
    assert checked_answers(store) == {
        field: "question_changed" if field == changed or unreadable else "carried"
        for field in ("title", "series")
    }
    assert_record_recomputes(store.repository._connection)

    # A carried answer keeps its own half, whichever half it came with, so
    # the next upgrade asks only what changed after it.
    if changed == "neither":
        store = regenerate_store(store)
        store.publish(rewritten(_OTHER_CHOICES["title"], publisher="Elsewhere"))
        assert checked_answers(store) == {
            "title": "question_changed",
            "series": "carried",
        }
        assert_record_recomputes(store.repository._connection)
    store.close()


def test_a_waiting_title_on_ignore_does_not_wait_for_a_series_asked_again(
    tmp_path: Path,
) -> None:
    """A title choice not yet written is carried after Title is set to Ignore
    (#2721), whatever became of the series choice beside it."""
    store = asking_store(tmp_path)
    store.publish(title_group_book())
    for field in ("title", "series"):
        _choose(store, field)
    activate_policy(store, title_profile("Ignored", "ignore"), ASKED, "ebooks")
    store.publish(_OTHER_CHOICES["series"])

    assert checked_answers(store) == {"title": "carried", "series": "question_changed"}
    assert_record_recomputes(store.repository._connection)
    store.close()


def _level_book(
    series: tuple[str, str] = ("Tawny Order", "Elder Realm"),
) -> MetadataReport:
    """`title_group_book` with a third record, refused for its second author, that only
    `title_and_creator` admits: it states the title the library holds and no
    series, so that level changes what the title offers and not the series."""
    title = "Current title"
    base = title_group_book(titles=("Plain Work", title), series=series)
    claim = LocalClaim.create(
        kind=ClaimKind.TITLE,
        observed=title,
        canonical=title,
        excerpt=title,
        applicability="not_applicable",
        basis="target_metadata",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.WORK,
    )
    lanes = metadata_discovery_plan(
        TargetSnapshot("ebook", title, (), fields=_automatic_series_fields(title)),
        (claim,),
    ).lanes
    record = ProviderCandidate(
        "refused-1",
        "unresolved",
        tuple(
            _claim(
                PROVIDER,
                "refused-1",
                kind,
                value,
                scope=ClaimScope.WORK,
                role=role,
                order=order,
            )
            for order, (kind, value, role) in enumerate(
                (
                    (ClaimKind.TITLE, title, None),
                    (ClaimKind.CREATOR, "Ada Example", "author"),
                    (ClaimKind.CREATOR, "Second Person", "author"),
                )
            )
        ),
    )
    refused = provider_observation(
        PROVIDER,
        (
            ProviderLaneResult(
                next(lane for lane in lanes if lane.kind is ProviderQueryKind.WORK),
                ProviderStatus.NO_MATCH,
                identity_refused_candidates=(record,),
            ),
        ),
        authority=PROVIDER,
    )
    return MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=(*base.local_claims, claim),
        local_reasons=base.local_reasons,
        providers=tuple(
            sorted((*base.providers, refused), key=lambda value: value.provider)
        ),
    )


@pytest.mark.parametrize("widened", (True, False), ids=("changed", "same"))
@pytest.mark.parametrize(
    "path",
    ("later_case", "returned_case", "ignored_between", "ignored_after_upgrade"),
)
def test_a_changed_book_matching_level_still_asks_again(
    tmp_path: Path, path: str, widened: bool
) -> None:
    """A series whose own choices stand is asked again where Book matching
    changed what the title offers since it was answered: on a later case, on
    the answered case when the book returns to it, and after a time on Ignore,
    whose carried row names a case already at the new level, or, after an
    upgrade removed the answered case, a later case than the one that keeps the
    old level. At the same level it is carried on every path."""
    store = asking_store(tmp_path)
    _change(store, WorkIdentityLevel.IDENTIFIER, 0)
    store.publish(_level_book())
    first = store.case.review_case_id
    _choose(store, "series")
    if path == "returned_case":
        store.publish(_level_book(series=("Tawny Order", "Distant Shore")))
        assert checked_answers(store) == {"series": "question_changed"}
    elif path == "ignored_between":
        activate_policy(store, _SERIES_IGNORED, ASKED, "ebooks")
    elif path == "ignored_after_upgrade":
        store = regenerate_store(store)
        activate_policy(store, _SERIES_IGNORED, ASKED, "ebooks")
        store.publish(rewritten(_level_book(), publisher="Elsewhere"))
        assert checked_answers(store) == {"series": "carried"}
    if widened:
        _change(store, WorkIdentityLevel.TITLE_AND_CREATOR, 5)
    if path == "ignored_between":
        store.publish(rewritten(_level_book(), publisher="Elsewhere"))
        assert checked_answers(store) == {"series": "carried"}
        activate_policy(store, ASKED, _SERIES_IGNORED, "ebooks")
        store.publish(rewritten(_level_book(), publisher="Elsewhere Again"))
    elif path == "ignored_after_upgrade":
        # Read on Ignore at the new level too: the first reading keeps the old.
        store.publish(rewritten(_level_book(), publisher="Still Ignored"))
        assert checked_answers(store) == {"series": "carried"}
        activate_policy(store, ASKED, _SERIES_IGNORED, "ebooks")
        store.publish(rewritten(_level_book(), publisher="Elsewhere Again"))
    elif path == "returned_case":
        store.publish(_level_book())
    else:
        store.publish(rewritten(_level_book(), publisher="Elsewhere"))

    assert (store.case.review_case_id == first) is (path == "returned_case")
    assert checked_answers(store) == {
        "series": "question_changed" if widened else "carried"
    }
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_a_book_matching_level_that_changes_nothing_asks_nothing(
    tmp_path: Path,
) -> None:
    """The level counts only where it changed another field's choices since the
    reading that last carried the answer: title choices a source changed
    before that, at the earlier level, ask nothing."""
    store = asking_store(tmp_path)
    _change(store, WorkIdentityLevel.IDENTIFIER, 0)
    store.publish(title_group_book())
    _choose(store, "series")
    store.publish(_OTHER_CHOICES["title"])
    assert checked_answers(store) == {"series": "carried"}
    _change(store, WorkIdentityLevel.TITLE_AND_CREATOR, 5)
    store.publish(rewritten(_OTHER_CHOICES["title"], publisher="Elsewhere"))

    assert checked_answers(store) == {"series": "carried"}
    assert_record_recomputes(store.repository._connection)
    store.close()


def test_a_waiting_series_on_ignore_is_carried_at_another_level(
    tmp_path: Path,
) -> None:
    """Ignore offers nothing to compare, so a choice waiting there is carried
    although Book matching and the title choices both changed."""
    store = asking_store(tmp_path)
    _change(store, WorkIdentityLevel.IDENTIFIER, 0)
    store.publish(title_group_book())
    _choose(store, "series")
    activate_policy(store, _SERIES_IGNORED, ASKED, "ebooks")
    _change(store, WorkIdentityLevel.TITLE_AND_CREATOR, 5)
    store.publish(_OTHER_CHOICES["title"])

    assert checked_answers(store) == {"series": "carried"}
    assert_record_recomputes(store.repository._connection)
    store.close()
