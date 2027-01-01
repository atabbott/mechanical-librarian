"""Authors that differ only in how they are written (#2250, rule 5)."""

from typing import cast

import pytest

from mechanical_librarian.domain.field_value_comparison import (
    audiobookshelf_author_order,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalResult,
    evaluate_report,
)
from mechanical_librarian.domain.written_form import names_may_be_one_person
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


@pytest.mark.parametrize(
    ("current", "sources"),
    (
        (
            ("Ada Author", "Bo Other"),
            (("Bo Other", "Ada Author"), ("Bo Other", "Ada Author")),
        ),
        (("Ada Author", "Bo Other"), (("Bo Other", "Ada Author"),)),
    ),
    ids=("two_sources", "one_source"),
)
def test_the_same_people_in_another_order_keep_the_current_list(
    current, sources
) -> None:
    """#2901: lists are compared person by person; the current order stays."""
    result = _authors(current, sources)

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        ("positive_preservation_evidence",),
    )
    assert [a.value.value for a in result.alternatives] == [current]


@pytest.mark.parametrize(
    ("current", "sources", "outcome"),
    (
        (
            ("ada example", "Smith, Jane"),
            (("Ada Example", "Jane Smith"), ("Ada Example", "Jane Smith")),
            ProposalOutcome.UNRESOLVED_CHOICE,
        ),
        (
            ("Smith, Jane", "Ada Example"),
            (("Jane Smith", "Ada Example"), ("Jane Smith", "Ada Example")),
            ProposalOutcome.UNRESOLVED_CHOICE,
        ),
        (
            ("Smith, Jane", "Ada Example"),
            (("Jane Smith", "Ada Example"),),
            ProposalOutcome.UNRESOLVED_CHOICE,
        ),
        (
            ("ada example",),
            (("Ada Example",), ("Ada Example",)),
            ProposalOutcome.KEEP,
        ),
    ),
    ids=("held_capitals", "held_order", "held_order_isbn_alone", "capitals_alone"),
)
def test_automatic_writes_no_authors_audiobookshelf_would_store_otherwise(
    current, sources, outcome
) -> None:
    """Audiobookshelf keeps the names a book has in their order and capitals
    and adds new names after them (#2880, #2884)."""
    result = _authors(current, sources)

    assert result.outcome is outcome
    assert result.selected_alternative_id is None
    for alternative in result.alternatives:
        value = cast("tuple[str, ...]", alternative.value.value)
        assert audiobookshelf_author_order(current, value) == value


def test_a_list_adding_a_name_still_asks() -> None:
    result = _authors(
        ("Ada Author",), (("Ada Author", "Bo Other"), ("Ada Author", "Bo Other"))
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE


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


def _recording_with_author(credit: str):
    """A recording whose stored author is `credit`; both audiobook sources
    credit the author as "Corin Halloway"."""
    from mechanical_librarian.application.metadata_report import (
        MetadataLookup,
        qualify_provider_observation,
    )
    from mechanical_librarian.domain.metadata_report import (
        FileFacts,
        MetadataReport,
        ProviderObservation,
        ProviderQueryKind,
        ProviderStatus,
        TargetDestination,
        TargetFacts,
        TargetField,
        TargetFieldState,
        WorkDispatchLineage,
        target_performance_claims,
    )
    from mechanical_librarian.domain.work_identity import work_query_ladder
    from tests.support import audiobook_reports as ar
    from tests.support.metadata_report_doubles import single_track_audio_facts

    title = "Ember Tide Protocol"
    fields = tuple(
        TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, (credit,))
        if field.destination is TargetDestination.AUTHORS
        else field
        for field in ar.audio_target_fields()
    )
    claims = (*target_performance_claims(fields), *ar.audio_local_claims())
    providers = tuple(
        qualify_provider_observation(
            ProviderObservation(
                provider,
                ProviderStatus.CANDIDATES,
                (),
                (ar.audiobook_candidate(claims, provider=provider),),
                ProviderQueryKind.WORK,
                authority,
                dispatch_lineage=WorkDispatchLineage.from_query(
                    work_query_ladder(title, (credit,))[0]
                ),
            ),
            MetadataLookup(ProviderQueryKind.WORK, claims, title, (credit,)),
        )
        for provider, authority in (
            ("catalogue", "audible_catalog"),
            ("registry", "audnexus"),
        )
    )
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", "item-1", fields),
        file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
        local_claims=claims,
        local_reasons=("embedded_tag_duration",),
        providers=providers,
        audio=single_track_audio_facts("b" * 64),
    )


@pytest.mark.parametrize("option", ("canonical", "preserve"))
def test_a_recordings_turned_round_author_is_not_admitted(tmp_path, option) -> None:
    # What routing does today: the sources' recording rules do not admit a
    # recording whose stored author is turned round, so rule 5 never sees it
    # and no review case is opened, under either option.
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from tests.support.evidence_led_titles import publish_title_case

    report = _recording_with_author("Halloway, Corin")
    authors = next(
        r for r in evaluate_report(report).results if r.destination.value == "authors"
    )
    assert (authors.outcome, authors.reasons) == (
        ProposalOutcome.INELIGIBLE,
        ("no_supported_evidence",),
    )
    repository = open_repository(tmp_path / "state.sqlite3")
    try:
        case_id, _ = publish_title_case(
            repository,
            report,
            destinations_override={"contributor_names": "automatic"},
            options_override={"contributor_names": option},
        )
        assert case_id is None
        assert (
            repository._connection.execute(
                "SELECT count(*) FROM automatic_decisions"
            ).fetchone()[0]
            == 0
        )
    finally:
        repository.close()


def test_a_recording_crediting_the_author_as_the_sources_do_keeps_it() -> None:
    authors = next(
        r
        for r in evaluate_report(_recording_with_author("Corin Halloway")).results
        if r.destination.value == "authors"
    )

    assert (authors.outcome, authors.reasons) == (
        ProposalOutcome.KEEP,
        ("positive_preservation_evidence",),
    )


@pytest.mark.parametrize(
    "order",
    tuple(__import__("itertools").permutations((0, 1, 2))),
    ids=lambda order: "".join(map(str, order)),
)
@pytest.mark.parametrize(
    "current",
    (("Robin Example",), ("Robin F. Example",)),
    ids=("no_middle", "initial_f"),
)
def test_sources_naming_different_middle_initials_still_ask(order, current) -> None:
    displays = (("Robin Example",), ("Robin F. Example",), ("Robin G. Example",))
    result = _authors(current, tuple(displays[index] for index in order))

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert "contributor_names_written_alike" not in result.reasons
    assert result.selected_alternative_id is None


@pytest.mark.parametrize(
    ("left", "right", "one_person"),
    (
        ("Lena Marsh", "Marsh, Lena", True),
        ("L. Marsh", "Lena Marsh", True),
        ("Lena May Marsh", "Lena Marsh", True),
        ("Dr. Lena Marsh", "Lena Marsh", True),
        ("Lena Marsh Jr.", "Lena Marsh", True),
        ("Lena Marsh Jr.", "Lena Marsh Sr.", False),
        ("Lena Marsh", "Lisa Marsh", False),
        ("Lena May Marsh", "Lena Beth Marsh", False),
        ("Lena Marsh", "Lena Finch", False),
        ("Marsh", "Lena Marsh", False),
    ),
)
def test_a_name_shortened_or_titled_may_be_one_person(
    left: str, right: str, one_person: bool
) -> None:
    assert names_may_be_one_person(left, right) is one_person
    assert names_may_be_one_person(right, left) is one_person
