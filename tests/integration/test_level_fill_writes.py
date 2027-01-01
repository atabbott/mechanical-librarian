"""A description only the Book matching level admits, written unasked (#2899).

The work is prepared by the real pipeline over a real store. Its live answers
state no description, and one refused answer the wide level admits does.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.level_reconciliation import (
    case_level_unreconciled,
)
from mechanical_librarian.application.field_effects import GuardedApplicationError
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.field_effect import FieldEffectOperation
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import ClaimKind
from mechanical_librarian.domain.proposal_set import ProposalSet
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.book_matching_rechecks import _save, _work
from tests.support.level_answers import (
    SYNOPSIS,
    _claim,
    _refused,
    _report,
    _synopsis,
)
from tests.support.prepared_library import (
    Library,
    accept,
    applier,
    planned,
    prepared,
)

_IDENTIFIER = WorkIdentityLevel.IDENTIFIER.value
_WIDE = WorkIdentityLevel.TITLE_AND_CREATOR.value


@pytest.fixture
def library(tmp_path: Path) -> Iterator[Library]:
    with prepared(
        tmp_path,
        automatic=True,
        also_automatic=("description_fill",),
        amend=lambda _prepared: _report(_refused(_synopsis())),
    ) as value:
        yield value


def _choose(library: Library, level: str, at: int) -> None:
    _save(library, level, at=at)
    library.now[0] = at + 1
    library.drain()


def _proposal(library: Library) -> ProposalSet:
    return ProposalSet.from_json(
        library.root.get_proposal(library.case().proposal_set_id)
    )


def _description(library: Library) -> AutomaticDecision | None:
    """The current case's automatic description decision."""
    row = library.root._connection.execute(
        "SELECT document FROM automatic_decisions WHERE destination='description' "
        "AND review_case_id=?",
        (library.case_id(),),
    ).fetchone()
    return None if row is None else AutomaticDecision.from_json(row[0])


def _plan(
    library: Library, decision: AutomaticDecision | HumanDecision
) -> FieldEffectOperation:
    return planned(library)[decision.decision_id]


def test_the_chosen_level_writes_an_empty_description(
    library: Library, tmp_path: Path
) -> None:
    before = library.case_id()
    assert _proposal(library).level_fills is None
    assert _description(library) is None

    _choose(library, _WIDE, 40)

    fills = _proposal(library).level_fills
    assert fills is not None
    assert fills.to_data() == {
        "destinations": ["description"],
        "work_identity_level": _WIDE,
    }
    # The work is proposed again as its own case, already at the new level,
    # with nothing read from the file, Audiobookshelf or a source.
    assert library.case_id() != before
    assert not case_level_unreconciled(library.root._connection, library.case_id())
    assert _work(library)[1] == "complete"
    assert library.external == []
    decision = _description(library)
    assert decision is not None
    assert "description" not in {field for _case, field in library.attention()}
    (field,) = (
        value
        for value in InspectCurrentReviewCase(library.root).run(library.case_id())[
            "fields"
        ]
        if value["destination"] == "description"
    )
    assert field["manual_required"] is False
    assert {"kind": "text", "value": SYNOPSIS} in field["proposed_values"]
    # The value says which records it came from, as an offer does.
    (chosen,) = (
        value
        for value in field["choice_contexts"]
        if value["recommendation"] == "recommended"
    )
    assert chosen["match_basis"] == "title_and_author"

    scheduler, service, target = applier(library, tmp_path)
    library.root.grant_field_effect_consents(
        "primary", ("ebooks",), ("description",), 50
    )
    library.now[0] = 51
    scheduler.schedule()
    operation = _plan(library, decision)
    assert operation.plan.desired_value == SYNOPSIS
    target.seed(operation.plan)
    assert service.apply(operation.plan.plan_id).state == "verified"
    assert target.read(operation.plan).value == SYNOPSIS


def test_the_chosen_level_writes_genres_through_the_genre_list(
    tmp_path: Path,
) -> None:
    """The check before a write reads the level's records through the list
    the set was read with (#1347)."""
    genres = tuple(
        _claim("refused-1", ClaimKind.GENRE, value, raw_order=3 + index)
        for index, value in enumerate(("Hard Sci-Fi", "Fantasy & Magic"))
    )
    with prepared(
        tmp_path,
        automatic=True,
        also_automatic=("genres",),
        amend=lambda _prepared: _report(_refused(*genres)),
    ) as library:
        _choose(library, _WIDE, 40)
        (document,) = library.root._connection.execute(
            "SELECT document FROM automatic_decisions WHERE destination='genres' "
            "AND review_case_id=?",
            (library.case_id(),),
        ).fetchone()
        scheduler, service, target = applier(library, tmp_path)
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("genres",), 50
        )
        library.now[0] = 51
        scheduler.schedule()
        operation = _plan(library, AutomaticDecision.from_json(document))
        assert operation.plan.desired_value == ["Fantasy", "Hard Science Fiction"]
        target.seed(operation.plan)
        assert service.apply(operation.plan.plan_id).state == "verified"


def test_a_narrower_level_withdraws_a_description_not_yet_written(
    library: Library, tmp_path: Path
) -> None:
    """From the save on, the write waits, and the check that follows leaves
    nothing to write it."""
    _choose(library, _WIDE, 40)
    decision = _description(library)
    assert decision is not None
    scheduler, service, target = applier(library, tmp_path)
    library.root.grant_field_effect_consents(
        "primary", ("ebooks",), ("description",), 50
    )
    library.now[0] = 51
    scheduler.schedule()
    plan = _plan(library, decision).plan
    target.seed(plan)

    _save(library, _IDENTIFIER, at=60)
    assert library.root.field_effect_deferred(plan.plan_id)
    with pytest.raises(GuardedApplicationError) as waiting:
        service.apply(plan.plan_id)
    assert waiting.value.code == "deferred"

    library.now[0] = 61
    library.drain()

    assert _work(library)[1] == "complete"
    assert _proposal(library).level_fills is None
    assert _description(library) is None
    assert not library.root.field_effect_deferred(plan.plan_id)
    assert service.apply(plan.plan_id).state == "stale"
    assert target.read(plan).value != SYNOPSIS


def test_a_level_saved_just_before_the_claim_stops_the_write(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim itself refuses, after every earlier guard has passed."""
    _choose(library, _WIDE, 40)
    decision = _description(library)
    assert decision is not None
    scheduler, service, target = applier(library, tmp_path)
    library.root.grant_field_effect_consents(
        "primary", ("ebooks",), ("description",), 50
    )
    library.now[0] = 51
    scheduler.schedule()
    plan = _plan(library, decision).plan
    target.seed(plan)
    monkeypatch.setattr(
        service, "_claim_hook", lambda _plan: _save(library, _IDENTIFIER, at=60)
    )

    with pytest.raises(GuardedApplicationError) as waiting:
        service.apply(plan.plan_id)

    assert waiting.value.code == "deferred"
    assert _plan(library, decision).state == "planned"
    assert target.read(plan).value != SYNOPSIS


def test_a_level_saved_before_admission_proposes_the_work_again(
    library: Library,
) -> None:
    _save(library, _WIDE, at=40)
    library.now[0] = 41
    while _work(library)[0] != "admission":
        assert library.pipeline.run_next(maximum_actions=1)

    _choose(library, _IDENTIFIER, 50)

    assert _work(library)[1] == "complete"
    assert _proposal(library).level_fills is None
    assert _description(library) is None


def test_an_owner_choice_not_yet_written_ends_with_the_case_a_fill_replaces(
    library: Library, tmp_path: Path
) -> None:
    """The replaced case is never checked again, so its write does not wait for
    that check: it closes, and the owner's answer is carried or asked again."""
    before = library.case_id()
    choice = accept(library.case(), "title", "owner-title-choice-0001", 30)
    library.root.record_human_decision(choice)
    scheduler, service, target = applier(library, tmp_path)
    library.root.grant_field_effect_consents("primary", ("ebooks",), ("title",), 31)
    library.now[0] = 32
    scheduler.schedule()
    plan = _plan(library, choice).plan
    target.seed(plan)

    _save(library, _WIDE, at=40)
    assert library.root.field_effect_deferred(plan.plan_id)
    library.now[0] = 41
    library.drain()

    assert library.case_id() != before
    assert not library.root.field_effect_deferred(plan.plan_id)
    assert service.apply(plan.plan_id).state == "stale"
    library.root.retry_question_checks(None, 42, provisional_only=True)
    library.drain()
    assert "title" in {field for _case, field in library.attention()}
