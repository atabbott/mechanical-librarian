"""A publisher kept on two spellings of it is settled, not tried for ever (#2916).

Two sources that spell the current publisher in different letter case are two
alternatives, and both hold the current value. Automatic keeps it and cites
both, so the check that applies the decision has to accept both."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from dataclasses import fields, replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import FakeCapabilityObserver
from mechanical_librarian.adapters.persistence import field_effect_validation
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    _automatic_decision_value,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    GuardedFieldApplication,
)
from mechanical_librarian.domain import shadow_outcome
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import ProposalAssessment, ProposalSet
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from tests.support.decision_books import Book, Connection, Record, report_for
from tests.support.evidence_led_titles import publish_title_case

ISBN = "9780306406157"
CURRENT = "Quillfeather Press"


def _publish(
    path: Path, *spellings: str
) -> tuple[AutomaticDecision, MetadataReport, ProposalSet, ShadowOutcomeSet]:
    """Automatic's publisher decision for a book whose file and first source
    state the current publisher and whose other sources state ``spellings``."""
    names = ("google_books", "hardcover", "open_library")
    book = Book(
        "ebook",
        (
            ("title", "Salt Roads"),
            ("authors", ("Ada Marlowe",)),
            ("publisher", CURRENT),
        ),
        (
            ("title", "Salt Roads", None),
            ("creator", "Ada Marlowe", "author"),
            ("isbn", ISBN, None),
            ("publisher", CURRENT, None),
        ),
        tuple(
            Connection(
                name,
                name,
                (
                    Record(
                        number,
                        "Salt Roads",
                        authors=("Ada Marlowe",),
                        publisher=publisher,
                        isbn=ISBN,
                    ),
                ),
            )
            for number, (name, publisher) in enumerate(
                zip(names, (CURRENT, *spellings), strict=False), 1
            )
        ),
    )
    report = report_for(book)
    with closing(open_repository(path)) as repository:
        case_id, proposal = publish_title_case(repository, report)
        outcome = ShadowOutcomeSet.from_json(repository.list_shadow_outcomes(1)[0][0])
        (decision,) = (
            decision
            for document in repository.get_review_case_decisions(case_id)
            for decision in (AutomaticDecision.from_json(document),)
            if decision.destination == "publisher"
        )
    return decision, report, proposal, outcome


def _scheduler(
    repository: SQLiteMetadataReportRepository,
) -> ContinuousGuardedApplication:
    return ContinuousGuardedApplication(
        repository,
        {
            ("primary", "books"): cast(
                GuardedFieldApplication,
                SimpleNamespace(run_pending_cleanups=lambda **_: 0),
            )
        },
        {("primary", "books"): FakeCapabilityObserver("c" * 64)},
        PersistedFieldEffectAuthority(repository),
        (("primary", "books"),),
        lambda: 10,
        lambda *_: None,
    )


@pytest.mark.parametrize(
    "spellings",
    (
        pytest.param((CURRENT,), id="one_spelling"),
        pytest.param((CURRENT.upper(),), id="two_spellings"),
        pytest.param((CURRENT.upper(), CURRENT.lower()), id="three_spellings"),
        pytest.param((CURRENT.upper(), "Tideline Books"), id="beside_another_name"),
    ),
)
def test_a_stored_keep_is_settled_by_the_next_pass(
    tmp_path: Path, spellings: tuple[str, ...]
) -> None:
    path = tmp_path / "state.sqlite3"
    decision, _, proposal, _ = _publish(path, *spellings)
    assert (decision.outcome, decision.candidate_id) == ("keep_current", None)
    (kept,) = (
        sum(
            alternative.assessment is ProposalAssessment.PRESERVES_TARGET
            for alternative in result.alternatives
        )
        for result in proposal.results
        if result.destination.value == "publisher"
    )
    assert kept == len({CURRENT, *spellings} - {"Tideline Books"})

    # The start after an upgrade finds the decision as the store holds it.
    with closing(open_repository(path, create=False)) as repository:

        def pending() -> bool:
            return (
                decision.to_json()
                in repository.pending_field_effect_decision_documents(32)
            )

        scheduler = _scheduler(repository)
        assert pending()
        assert scheduler.schedule() == 0
        assert scheduler.activity()["last_failure"] is None
        assert not pending()
        assert repository._connection.execute(
            "SELECT (SELECT count(*) FROM field_effect_no_changes "
            "WHERE decision_id=?),(SELECT count(*) FROM field_effects)",
            (decision.decision_id,),
        ).fetchone() == (1, 0)


@pytest.mark.parametrize(
    "change",
    (
        pytest.param(lambda cited: cited[1:], id="one_not_cited"),
        pytest.param(
            lambda cited: tuple(sorted((*cited, "provider_claim_" + "0" * 64))),
            id="one_unknown",
        ),
    ),
)
def test_a_keep_must_cite_exactly_what_its_spellings_stand_on(
    tmp_path: Path, change: Callable[[tuple[str, ...]], tuple[str, ...]]
) -> None:
    decision, report, proposal, outcome = _publish(
        tmp_path / "state.sqlite3", CURRENT.upper()
    )
    case = ReviewCase.create(proposal, report)
    assert (
        _automatic_decision_value(
            decision, case, report, proposal, outcome, starter_genre_list()
        )
        is None
    )

    # The same outcome with other citations, each identity made to agree with it.
    index, source = next(
        (index, value)
        for index, value in enumerate(outcome.outcomes)
        if value.outcome_id == decision.source_outcome_id
    )
    data = source._identity_data() | {"citation_ids": list(change(source.citation_ids))}
    data["qualification_candidate_id"] = (
        "qualification_candidate_"
        + shadow_outcome._digest(
            {
                key: data[key]
                for key in (
                    "action_id",
                    "candidate_id",
                    "citation_ids",
                    "combination_ids",
                    "rule_id",
                )
            }
            | {"catalogue_sha256": outcome.catalogue_sha256}
        )
    )
    changed = replace(
        source,
        citation_ids=change(source.citation_ids),
        qualification_candidate_id=cast("str", data["qualification_candidate_id"]),
        outcome_id="shadow_outcome_" + shadow_outcome._digest(data),
    )
    members = (*outcome.outcomes[:index], changed, *outcome.outcomes[index + 1 :])
    altered = replace(
        outcome,
        outcomes=members,
        outcome_set_id="shadow_outcome_set_"
        + shadow_outcome._digest(
            outcome._identity_data()
            | {"outcomes": [value.to_data() for value in members]}
        ),
    )
    rebound = AutomaticDecision.create(
        **{
            value.name: getattr(decision, value.name)
            for value in fields(decision)
            if value.name
            not in {"decision_id", "source_outcome_id", "idempotency_digest"}
        },
        source_outcome_id=changed.outcome_id,
    )
    with pytest.raises(FieldEffectError, match="^authority_binding$"):
        _automatic_decision_value(
            rebound, case, report, proposal, altered, starter_genre_list()
        )


@pytest.mark.parametrize("which", (0, 1), ids=("first", "second"))
def test_every_kept_spelling_must_hold_the_current_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: int
) -> None:
    decision, report, proposal, outcome = _publish(
        tmp_path / "state.sqlite3", CURRENT.upper()
    )
    case = ReviewCase.create(proposal, report)
    kept = [
        alternative.value.value
        for result in proposal.results
        if result.destination.value == "publisher"
        for alternative in result.alternatives
    ]
    assert sorted(map(str, kept)) == sorted((CURRENT, CURRENT.upper()))
    monkeypatch.setattr(
        field_effect_validation,
        "values_match",
        lambda destination, current, value: value != kept[which],
    )
    with pytest.raises(FieldEffectError, match="^authority_binding$"):
        _automatic_decision_value(
            decision, case, report, proposal, outcome, starter_genre_list()
        )
