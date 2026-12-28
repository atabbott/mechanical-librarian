"""Cases the written-form rules must leave asking (#2250, second review)."""

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.domain import proposal_set
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalResult,
    _name_letters,
    evaluate_report,
)
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from tests.support.evidence_led_titles import isbn_title_report, publish_title_case

_CANONICAL = {
    "destinations_override": {"contributor_names": "automatic"},
    "options_override": {"contributor_names": "canonical"},
}


def _result(report, destination: str) -> ProposalResult:
    return next(
        r for r in evaluate_report(report).results if r.destination.value == destination
    )


def _selected_value(result: ProposalResult) -> object:
    return next(
        a.value.value
        for a in result.alternatives
        if a.alternative_id == result.selected_alternative_id
    )


def _written(tmp_path, report, destination: str, **overrides) -> list[object]:
    tmp_path.mkdir(mode=0o700, exist_ok=True)
    repository = open_repository(tmp_path / "state.sqlite3")
    try:
        case_id, _ = publish_title_case(repository, report, "automatic", **overrides)
        ShadowOutcomeSet.from_json(repository.persist_shadow_outcome(case_id, 5))
        rows = repository._connection.execute(
            "SELECT document FROM automatic_decisions WHERE destination=?",
            (destination,),
        ).fetchall()
        return [
            repository.field_effect_authority_source(
                AutomaticDecision.from_json(row[0])
            )["decision_value"]
            for row in rows
        ]
    finally:
        repository.close()


def _authors_report(current, sources):
    return isbn_title_report(
        current="Example Title",
        titles=tuple("Example Title" for _ in sources),
        local_authors=current,
        target_authors=current,
        each_provider_authors=sources,
    )


@pytest.mark.parametrize(
    "options",
    (
        {"content_title": "Other Wording"},
        {"content_title": "Other Wording", "opening_authors": ("Zed Writer",)},
    ),
    ids=("opening_title", "opening_title_and_author"),
)
def test_the_books_own_opening_title_is_never_outvoted(tmp_path, options) -> None:
    report = isbn_title_report(
        current="Other Wording", titles=("Example Title", "Example Title"), **options
    )
    result = _result(report, "title")

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert result.reasons == ("isbn_title_material_conflict",)
    assert _written(tmp_path, report, "title") == []


def test_an_opening_author_no_record_names_keeps_the_title_asking() -> None:
    report = isbn_title_report(
        current="Saga 05 - Example Title",
        titles=("Example Title", "Example Title", "Saga 05 - Example Title"),
        opening_authors=("Zed Writer",),
    )

    assert _result(report, "title").outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_turning_a_name_round_never_drops_its_accent(tmp_path) -> None:
    report = _authors_report(
        ("Brontë, Charlotte",), (("Charlotte Bronte",), ("Charlotte Bronte",))
    )

    assert _result(report, "authors").outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert _written(tmp_path, report, "authors", **_CANONICAL) == []


def test_a_turned_name_keeps_its_sharp_s() -> None:
    # F38 decides "Weiß, Peter" against two "Peter Weiss" displays before
    # #2250 runs, as on main; the turn-round's own comparison keeps ß apart.
    assert _name_letters("Peter Weiß") != _name_letters("Peter Weiss")
    assert _name_letters("Peter  Weiß") == _name_letters("peter weiß")


def test_a_name_is_turned_round_as_sources_write_it_with_its_accent() -> None:
    report = _authors_report(
        ("Brontë, Charlotte",), (("Charlotte Brontë",), ("Charlotte Brontë",))
    )
    result = _result(report, "authors")

    assert result.outcome is ProposalOutcome.PROPOSE_CHANGE
    assert _selected_value(result) == ("Charlotte Brontë",)


def test_the_books_own_isbn_record_alone_turns_a_name_round() -> None:
    """#2901: one source turns a name round only when it is the record the
    book's own ISBN found, stating the name letter for letter."""
    report = _authors_report(("Smith, Jane",), (("Jane Smith",),))
    result = _result(report, "authors")

    assert result.outcome is ProposalOutcome.PROPOSE_CHANGE
    assert _selected_value(result) == ("Jane Smith",)


def test_one_source_the_books_isbn_did_not_find_never_turns_a_name_round(
    tmp_path, monkeypatch
) -> None:
    """A single record no ISBN lane of this book found is not enough."""
    report = _authors_report(("Smith, Jane",), (("Jane Smith",),))
    monkeypatch.setattr(
        proposal_set, "_target_backed_lookup_contains", lambda *_, **__: False
    )

    assert _result(report, "authors").outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_one_source_writing_other_letters_never_turns_a_name_round(tmp_path) -> None:
    report = _authors_report(("Smith, Jane",), (("Jane Smíth",),))

    assert _result(report, "authors").outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert _written(tmp_path, report, "authors", **_CANONICAL) == []


def test_a_turned_list_is_one_a_source_states() -> None:
    report = _authors_report(
        ("Smith, Jane", "ann lee"),
        (("Jane Smith", "Ann Lee"), ("Jane Smith", "Ann Lee")),
    )
    result = _result(report, "authors")

    # Audiobookshelf keeps "ann lee" first, as it spells it, and adds the
    # turned name after it, so the list the sources state cannot be written in
    # their order: what could be written moves the first author last, which is
    # the owner's choice (#2880, #2884).
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert [value.value.value for value in result.alternatives] == [
        ("Smith, Jane", "ann lee"),
        ("ann lee", "Jane Smith"),
    ]


@pytest.mark.parametrize(
    "decoration",
    (" (2)", " (Book 2)", " (#2)", " (Volume 2)", ": Book 2", ": Part 2"),
    ids=str.strip,
)
def test_a_position_is_removed_only_when_the_series_is_kept(
    tmp_path, decoration
) -> None:
    current = f"Example Title{decoration}"
    report = isbn_title_report(
        current=current, titles=("Example Title", "Example Title", current)
    )
    result = _result(report, "title")

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert result.selected_alternative_id is None
    assert _written(tmp_path, report, "title") == []
