"""An automatic change that ended unsent returns with its case (#2944).

Automatic decides a field and plans the change, and the change ends before
anything is sent because the library or a setting moved on. When the value or
the setting returns, the work is back on the case it had, with the same
decision, so the change is planned again. A change that may have been sent, one
that ended on the case as it still stands, and one the owner has answered over
are not.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from mechanical_librarian.adapters.field_effect_fakes import FakeTargetService
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import GuardedFieldApplication
from mechanical_librarian.domain.field_effect import (
    FieldEffectOperation,
    FieldEffectPlan,
)
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.book_matching_rechecks import _save
from tests.support.level_answers import SYNOPSIS, _refused, _report, _synopsis
from tests.support.prepared_library import (
    PRODUCER,
    Library,
    accept,
    applier,
    planned,
    prepared,
)

_ELSEWHERE = ("Someone Else",)
_WIDE = WorkIdentityLevel.TITLE_AND_CREATOR.value
_NARROW = WorkIdentityLevel.IDENTIFIER.value


@dataclass
class _Write:
    """One planned automatic change and what would send it."""

    library: Library
    scheduler: ContinuousGuardedApplication
    service: GuardedFieldApplication
    target: FakeTargetService
    plan: FieldEffectPlan

    @classmethod
    def planned(cls, library: Library, tmp_path: Path, field: str) -> _Write:
        scheduler, service, target = applier(library, tmp_path)
        library.root.grant_field_effect_consents("primary", ("ebooks",), (field,), 50)
        library.now[0] = 51
        scheduler.schedule()
        (operation,) = planned(library).values()
        assert operation.plan.destination == field
        target.seed(operation.plan)
        return cls(library, scheduler, service, target, operation.plan)

    def send(self) -> FieldEffectOperation:
        return self.service.apply(self.plan.plan_id)

    def schedule(self, at: int) -> FieldEffectOperation:
        """Walk every decision from the start, as after preparation's notice."""
        self.library.now[0] = at
        self.scheduler.wake()
        self.scheduler.schedule()
        return self.library.root.get_field_effect(self.plan.plan_id)

    def kinds(self) -> list[str]:
        return [
            kind
            for (kind,) in self.library.root._connection.execute(
                "SELECT kind FROM field_effect_events WHERE plan_id=? ORDER BY sequence",
                (self.plan.plan_id,),
            )
        ]


@pytest.fixture
def library(tmp_path: Path) -> Iterator[Library]:
    with prepared(tmp_path, automatic=True, library_model="publication") as value:
        yield value


def _read(library: Library, authors: tuple[str, ...], at: int) -> None:
    """Someone sets the authors in Audiobookshelf, and a scan reads them."""
    assert library.held is not None
    library.held.write(TargetDestination.AUTHORS, authors)
    library.held.revision += 1
    library.root.request_review_scan("primary", "ebooks", "lib-1", PRODUCER, at)
    library.now[0] = at + 1
    library.drain()


@pytest.mark.parametrize("met", ["after-the-scan", "before-the-scan"])
def test_a_change_returns_when_its_value_is_put_back(
    library: Library, tmp_path: Path, met: str
) -> None:
    assert library.held is not None
    before, case = library.held.authors, library.case_id()
    write = _Write.planned(library, tmp_path, "authors")
    if met == "before-the-scan":
        # The write meets the other value first, and ends on it.
        write.target.drift(write.plan, list(_ELSEWHERE))
        assert (write.send().state, write.schedule(60).failure) == (
            "stale",
            "target_changed",
        )
        # The case still stands, so nothing plans the change over that value.
        assert library.pending() == []
    _read(library, _ELSEWHERE, 70)
    assert library.case_id() != case
    assert write.send().state == "stale"

    write.target.seed(write.plan)
    _read(library, before, 80)

    assert library.case_id() == case
    assert write.schedule(90).state == "planned"
    assert write.send().state == "verified"
    assert write.kinds() == [
        "planned",
        "stale",
        "planned",
        "claimed",
        "applying",
        "verified",
    ]


def test_a_description_returns_with_the_book_matching_level(tmp_path: Path) -> None:
    with prepared(
        tmp_path,
        automatic=True,
        also_automatic=("description_fill",),
        amend=lambda _prepared: _report(_refused(_synopsis())),
    ) as library:

        def choose(level: str, at: int) -> None:
            _save(library, level, at=at)
            library.now[0] = at + 1
            library.drain()

        choose(_WIDE, 40)
        case = library.case_id()
        write = _Write.planned(library, tmp_path, "description")
        choose(_NARROW, 60)
        assert write.send().state == "stale"
        assert write.schedule(65).state == "stale"

        choose(_WIDE, 70)

        assert library.case_id() == case
        assert write.schedule(80).state == "planned"
        assert write.send().state == "verified"
        assert write.target.read(write.plan).value == SYNOPSIS


def test_a_change_that_may_have_been_sent_is_never_planned_again(
    library: Library, tmp_path: Path
) -> None:
    assert library.held is not None
    before, case = library.held.authors, library.case_id()
    write = _Write.planned(library, tmp_path, "authors")
    write.target.fail_next = True
    assert write.send().state == "retryable"
    _read(library, _ELSEWHERE, 60)
    assert write.send().state == "stale"
    assert "applying" in write.kinds()

    _read(library, before, 70)

    assert library.case_id() == case
    assert library.pending() == []
    assert write.schedule(80).state == "stale"


def test_a_change_the_owner_has_answered_over_stays_ended(
    library: Library, tmp_path: Path
) -> None:
    assert library.held is not None
    before = library.held.authors
    write = _Write.planned(library, tmp_path, "authors")
    _read(library, _ELSEWHERE, 60)
    assert write.send().state == "stale"
    _read(library, before, 70)
    choice = accept(library.case(), "authors", "owner-authors-choice-01", 75)
    library.root.record_human_decision(choice)

    assert write.plan.authority.decision_id not in library.pending()
    assert write.schedule(80).state == "stale"
