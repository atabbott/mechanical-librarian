"""Authors that differ only in how they are written (#2250, rule 6)."""

import pytest

from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalResult,
    evaluate_report,
)
from tests.support.evidence_led_titles import isbn_title_report


def _authors(
    current: tuple[str, ...],
    sources: tuple[tuple[str, ...], ...],
) -> ProposalResult:
    report = isbn_title_report(
        current="Example Title",
        titles=tuple("Example Title" for _ in sources),
        local_authors=current,
        target_authors=current,
        each_provider_authors=sources,
    )
    proposal = evaluate_report(report)
    return next(r for r in proposal.results if r.destination.value == "authors")


@pytest.mark.parametrize(
    ("current", "sources"),
    (
        (("R. F. Example",), (("R.F. Example",), ("R.F. Example",))),
        (("Robin F. Example",), (("Robin Example",), ("Robin Example",))),
        (("Robin Example",), (("Robin F. Example",), ("Robin F Example",))),
    ),
    ids=("dotted_initials", "missing_initial_at_source", "missing_initial_here"),
)
def test_the_current_authors_stay_when_sources_write_them_differently(
    current, sources
) -> None:
    result = _authors(current, sources)

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        ("contributor_names_written_alike",),
    )
    assert [a.value.value for a in result.alternatives] == [current]
    assert result.selected_alternative_id is None


def test_the_current_authors_stay_when_most_sources_state_them() -> None:
    result = _authors(
        ("Robin Example",),
        (("Robin Example",), ("Robin Example",), ("Other Author",)),
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        ("contributor_names_written_alike",),
    )


def test_different_people_still_ask() -> None:
    result = _authors(
        ("Robin F. Example",), (("Robin G. Example",), ("Robin G. Example",))
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_a_turned_round_name_is_written_as_a_source_writes_it() -> None:
    result = _authors(
        ("Example, Robin F.",), (("Robin Example",), ("Robin F. Example",))
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("contributor_name_turned_round",),
    )
    (alternative,) = result.alternatives
    assert alternative.value.value == ("Robin F. Example",)
    assert alternative.alternative_id == result.selected_alternative_id


@pytest.mark.parametrize(
    ("option", "destination", "disposition"),
    (
        ("canonical", "automatic", "candidate"),
        ("preserve", "ask", "manual"),
    ),
)
def test_a_turned_round_name_writes_only_under_canonical(
    tmp_path, option, destination, disposition
) -> None:
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.domain.automatic_decision import AutomaticDecision
    from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
    from tests.support.evidence_led_titles import publish_title_case

    report = isbn_title_report(
        current="Example Title",
        titles=("Example Title", "Example Title"),
        local_authors=("Example, Robin F.",),
        target_authors=("Example, Robin F.",),
        each_provider_authors=(("Robin Example",), ("Robin F. Example",)),
    )
    repository = open_repository(tmp_path / "state.sqlite3")
    try:
        case_id, _ = publish_title_case(
            repository,
            report,
            destinations_override={"contributor_names": "automatic"},
            options_override={"contributor_names": option},
        )
        outcome = ShadowOutcomeSet.from_json(
            repository.persist_shadow_outcome(case_id, 5)
        )
        authors = next(o for o in outcome.outcomes if o.destination == "authors")
        assert (
            authors.policy_category,
            authors.policy_destination,
            authors.disposition,
        ) == ("contributor_names", destination, disposition)
        rows = repository._connection.execute(
            "SELECT document FROM automatic_decisions WHERE destination='authors'"
        ).fetchall()
        written = [
            repository.field_effect_authority_source(
                AutomaticDecision.from_json(row[0])
            )["decision_value"]
            for row in rows
        ]
        assert written == (
            [{"kind": "list", "value": ["Robin F. Example"]}]
            if option == "canonical"
            else []
        )
    finally:
        repository.close()


def test_an_author_only_the_book_states_still_asks() -> None:
    report = isbn_title_report(
        current="Example Title",
        titles=("Example Title", "Example Title"),
        local_authors=("Other Author",),
        target_authors=("Robin Example",),
        each_provider_authors=(("Robin Example",), ("Robin Example",)),
    )
    result = next(
        r for r in evaluate_report(report).results if r.destination.value == "authors"
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.UNRESOLVED_CHOICE,
        ("competing_evidence",),
    )
    assert ("Other Author",) in [a.value.value for a in result.alternatives]
