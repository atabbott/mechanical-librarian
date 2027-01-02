"""Titles that differ only in how they are written (#2250, rules 2-4)."""

import pytest

from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import TargetSeries
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalResult,
    _titles_read_alike,
    evaluate_report,
)
from mechanical_librarian.domain.rich_metadata_preview import (
    compile_rich_metadata_preview,
)
from tests.support.evidence_led_titles import isbn_title_report

SERIES_PREFIX = "Saga 05 - Example Title"
BLURB = "Example Title: The brand new epic Saga novel from the international bestseller"


def _title(**options) -> ProposalResult:
    proposal = evaluate_report(isbn_title_report(**options))
    return next(r for r in proposal.results if r.destination.value == "title")


def _selected(result: ProposalResult) -> object:
    return next(
        a.value.value
        for a in result.alternatives
        if a.alternative_id == result.selected_alternative_id
    )


@pytest.mark.parametrize(
    ("current", "titles"),
    (
        (
            "Example Title",
            (
                "Example Title",
                "Example Title",
                "Example Title: A History of Examples",
            ),
        ),
        ("Example Title", ("Example Title", "Example Title: A Novel")),
        ("Example Title", ("Example Title", "Saga 05 - Example Title")),
    ),
    ids=("most_stated", "plus_generic_tail", "plus_series_prefix"),
)
def test_rule_2_keeps_the_current_title(current, titles) -> None:
    result = _title(current=current, titles=titles)

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        ("current_title_most_stated",),
    )
    assert result.selected_alternative_id is None
    assert [a.value.value for a in result.alternatives] == [current]


def test_rule_2_does_not_keep_against_an_equal_other_title() -> None:
    result = _title(
        current="Example Title", titles=("Example Title", "Example Title Two")
    )

    assert result.reasons == ("isbn_title_material_conflict",)


@pytest.mark.parametrize(
    ("current", "titles", "expected"),
    (
        (
            "Saga 05 - Example Cafe",
            ("Example Caf\u00e9", "Example Cafe"),
            {"Example Caf\u00e9", "Example Cafe"},
        ),
        (
            "Saga 05 - Example and Title",
            ("Example & Title", "Example and Title"),
            {"Example & Title", "Example and Title"},
        ),
        (
            "Other Wording",
            ("Example Caf\u00e9", "Example Cafe"),
            {"Example Caf\u00e9", "Example Cafe"},
        ),
    ),
    ids=("accent", "ampersand", "isbn_backed_without_containment"),
)
def test_rule_3_takes_the_title_the_sources_agree_on(current, titles, expected) -> None:
    result = _title(current=current, titles=titles)

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("sources_agree_title",),
    )
    assert _selected(result) in expected
    assert [a.alternative_id for a in result.alternatives] == [
        result.selected_alternative_id
    ]


@pytest.mark.parametrize(
    ("current", "titles", "expected"),
    (
        (
            "Saga 05 - Cafe Roads Here",
            ("CAFE ROADS HERE", "CAFE ROADS HERE", "Caf\u00e9 Roads Here"),
            "Caf\u00e9 Roads Here",
        ),
        (
            "Cafe Roads Here: A Novel",
            (
                "CAFE ROADS HERE",
                "Caf\u00e9 Roads Here",
                "Cafe Roads Here: A Novel",
            ),
            "Caf\u00e9 Roads Here",
        ),
        (
            "Other Wording",
            ("SALT & ROADS", "SALT & ROADS", "Salt and Roads"),
            "Salt and Roads",
        ),
    ),
    ids=("beside-an-accent", "tidied", "beside-an-ampersand"),
)
def test_capitals_are_never_chosen_over_an_ordinary_spelling(
    current, titles, expected
) -> None:
    """However many sources write the capitals (#2728)."""
    assert _selected(_title(current=current, titles=titles)) == expected


def test_rule_3_writes_the_current_letters_where_every_source_writes_capitals() -> None:
    # A heading stating the current title is not a source, but makes the ISBN
    # election conflict; a heading naming any other title would be material.
    result = _title(
        current=SERIES_PREFIX,
        titles=("EXAMPLE TITLE", "EXAMPLE TITLE"),
        content_title=SERIES_PREFIX,
    )

    assert result.reasons == ("sources_agree_title",)
    assert _selected(result) == "Example Title"
    (alternative,) = result.alternatives
    assert alternative.evidence_references and all(
        reference.startswith("provider_")
        for reference in alternative.evidence_references
    )


def test_rule_3_writes_a_spelling_a_source_states_over_the_books_own() -> None:
    # The opening page writes the title as the current one does; the sources
    # write it with the accent, and only a source's spelling is written.
    result = _title(
        current="Saga 05 - Example Cafe",
        titles=("Example Caf\u00e9", "Example Caf\u00e9"),
        content_title="Example Cafe",
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("sources_agree_title",),
    )
    assert _selected(result) == "Example Caf\u00e9"
    (alternative,) = result.alternatives
    assert all(
        reference.startswith("provider_")
        for reference in alternative.evidence_references
    )


def test_capitals_with_no_run_of_the_current_title_ask() -> None:
    result = _title(
        current="Other Wording", titles=("EXAMPLE CAF\u00c9", "EXAMPLE CAFE")
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.UNRESOLVED_CHOICE,
        ("isbn_title_material_conflict",),
    )
    assert result.selected_alternative_id is None


def test_a_title_no_safe_combination_carries_keeps_every_option() -> None:
    # Rule 2 would keep the title, but the subtitle the records state is the
    # title itself, so no combination is safe: the title asks as it did
    # before the written-form rules, with both titles offered.
    proposal = evaluate_report(
        isbn_title_report(
            current="Example Title",
            titles=("Example Title", "Example Title", "Other Book"),
            subtitle="Example Title",
        )
    )
    results = {r.destination.value: r for r in proposal.results}
    title, subtitle = results["title"], results["subtitle"]

    assert (title.outcome, title.reasons) == (
        ProposalOutcome.UNRESOLVED_CHOICE,
        ("isbn_title_material_conflict",),
    )
    assert [a.value.value for a in title.alternatives] == [
        "Other Book",
        "Example Title",
    ]
    assert (subtitle.outcome, subtitle.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("unique_typed_candidate",),
    )
    (combination,) = proposal.bibliographic_combinations
    assert combination.combination_id == (
        "bibliographic_combination_"
        "943f96131b79488e996744311f382b9df9c4b412c1593da89f5be32661b21f7b"
    )


def test_rule_3_needs_records_carrying_the_books_authors() -> None:
    result = _title(
        current="Saga 05 - Example Cafe",
        titles=("Example Caf\u00e9", "Example Cafe"),
        provider_authors=("Other Author",),
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_rule_3_needs_two_independent_sources() -> None:
    result = _title(
        current="Saga 05 - Example Title",
        titles=("EXAMPLE TITLE",),
        content_title="Saga 05 - Example Title",
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE


@pytest.mark.parametrize(
    ("current", "titles", "reason"),
    (
        (
            SERIES_PREFIX,
            ("Example Title", "Example Title", SERIES_PREFIX),
            "decoration_tidy_order_inverted_series_prefix",
        ),
        (
            BLURB,
            ("Example Title", "Example Title", BLURB),
            "decoration_tidy_sales_blurb_segment",
        ),
        (
            "Example Title: A Novel",
            ("Example Title", "Example Title", "Example Title: A Novel"),
            "decoration_tidy_generic_tail",
        ),
    ),
    ids=("series_prefix", "sales_blurb", "generic_tail"),
)
def test_rule_4_takes_the_clean_title(current, titles, reason) -> None:
    result = _title(current=current, titles=titles)

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        (reason,),
    )
    assert _selected(result) == "Example Title"


@pytest.mark.parametrize(
    ("bracket", "series"),
    (
        ("(Saga Book 5)", "Saga"),
        ("(Saga, #2)", "Saga"),
        ("(The Sequence)", "The Sequence"),
    ),
    ids=("series_label", "series_number", "series_name"),
)
def test_rule_4_takes_off_a_bracketed_series_the_book_keeps(bracket, series) -> None:
    current = f"Example Title {bracket}"
    result = _title(
        current=current,
        titles=("Example Title", "Example Title", current),
        target_series=(TargetSeries(series, "5"),),
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("decoration_tidy_parenthesized_series_name",),
    )
    assert _selected(result) == "Example Title"


@pytest.mark.parametrize(
    "bracket", ("(Saga Book 5)", "(Saga, #2)", "(Book 5)"), ids=str
)
def test_rule_4_asks_when_the_bracketed_series_is_not_kept(bracket) -> None:
    current = f"Example Title {bracket}"
    result = _title(current=current, titles=("Example Title", "Example Title", current))

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.UNRESOLVED_CHOICE,
        ("decoration_tidy_series_unpreserved", "isbn_title_material_conflict"),
    )
    assert result.selected_alternative_id is None


@pytest.mark.parametrize(
    "bracket",
    ("(Unabridged)", "(Movie Tie-In)", "(Penguin Classics)", "(The Sequence)"),
    ids=str,
)
def test_a_bracket_that_is_not_series_text_is_no_decoration(bracket) -> None:
    current = f"Example Title {bracket}"
    result = _title(current=current, titles=("Example Title", "Example Title", current))

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.UNRESOLVED_CHOICE,
        ("isbn_title_material_conflict",),
    )
    assert {a.value.value for a in result.alternatives} == {current, "Example Title"}


def test_rule_4_takes_a_colon_series_name_the_book_states() -> None:
    current = "Example Title: The Saga"
    result = _title(
        current=current,
        titles=("Example Title", "Example Title", current),
        target_series=(TargetSeries("Saga", "5"),),
    )

    assert result.reasons == ("decoration_tidy_series_segment",)
    assert _selected(result) == "Example Title"


def test_rule_4_needs_one_source_when_the_book_states_the_removed_series() -> None:
    titles = ("Example Title", SERIES_PREFIX)

    assert _title(
        current=SERIES_PREFIX, titles=titles, target_series=(TargetSeries("Saga", "5"),)
    ).reasons == ("decoration_tidy_order_inverted_series_prefix",)
    assert _title(current=SERIES_PREFIX, titles=titles).reasons == (
        "isbn_title_material_conflict",
    )


def test_the_current_title_stated_most_is_kept_over_a_clean_one() -> None:
    result = _title(
        current=SERIES_PREFIX,
        titles=("Example Title", SERIES_PREFIX, SERIES_PREFIX),
        target_series=(TargetSeries("Saga", "5"),),
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        ("current_title_most_stated",),
    )


@pytest.mark.parametrize(
    ("current", "titles", "options", "reason"),
    (
        (
            "Example Title (Illustrated Edition)",
            ("Example Title", "Example Title", "Example Title (Illustrated Edition)"),
            {},
            "title_edition_named",
        ),
        (
            "Example Title (Saga Omnibus)",
            ("Example Title", "Example Title", "Example Title (Saga Omnibus)"),
            {},
            "title_edition_named",
        ),
        (
            "Saga: A Novel",
            ("Saga", "Saga", "Saga: A Novel"),
            {"target_series": (TargetSeries("Saga", "5"),)},
            "title_is_series_name",
        ),
        (
            "Saga: The Second Story",
            ("Saga", "Saga"),
            {
                "target_series": (TargetSeries("Saga", "5"),),
                "content_title": "Saga: The Second Story",
            },
            "title_is_series_name",
        ),
        (
            SERIES_PREFIX,
            ("Example Title", "Example Title", "Other Title"),
            {},
            "decoration_equivalence_provider_dissent",
        ),
    ),
    ids=(
        "edition",
        "omnibus",
        "series_name_tidy",
        "series_name_agree",
        "provider_dissent",
    ),
)
def test_refusals_never_shorten_the_title(current, titles, options, reason) -> None:
    result = _title(current=current, titles=titles, **options)

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert reason in result.reasons
    assert result.selected_alternative_id is None


def test_a_title_the_existing_elections_decide_is_unchanged() -> None:
    result = _title(current=SERIES_PREFIX, titles=("Example Title", "Example Title"))

    assert result.reasons == ("isbn_creator_supported_title",)


@pytest.mark.parametrize(
    "options",
    (
        {"provider_languages": ("English", "fr")},
        {"role": "translator", "variant_conflict": True},
        {"second_work": True, "second_work_title": "Another Story Entirely"},
        {"second_work": True, "second_work_title": "Example Caf\u00e9: Book 2"},
        {"second_work": True, "second_work_title": "Example Caf\u00e9 2"},
        {"second_work": True, "second_work_title": "Example Caf\u00e9: Deluxe Edition"},
        {"second_work": True, "second_work_title": "Saga 05 - Example Caf\u00e9"},
        {
            "second_work": True,
            "second_work_title": "Example Caf\u00e9: Saga, Book 2",
            "target_series": (TargetSeries("Saga", "5"),),
        },
        {
            "second_work": True,
            "second_work_title": "Example Caf\u00e9: Volume 2: Return",
        },
        {"second_work": True, "second_work_title": "Example Caf\u00e9: Book Eleven"},
        {"second_work": True, "second_work_title": "Example Caf\u00e9: 2: Return"},
        {
            "second_work": True,
            "second_work_title": "Example Caf\u00e9: The Second Story",
            "target_series": (TargetSeries("Example Caf\u00e9", "1"),),
        },
        {"second_work": True, "second_work_authors": ("Ada Author", "Bo Other")},
        {"second_work": True, "second_work_authors": ("Cy Someone",)},
    ),
    ids=(
        "language",
        "translator",
        "second_work",
        "second_work_numbered_tail",
        "second_work_sequel_number",
        "second_work_edition_tail",
        "second_work_series_prefix",
        "second_work_series_label_tail",
        "second_work_volume_then_subtitle",
        "second_work_spelled_number",
        "second_work_number_and_name",
        "second_work_after_the_series_name",
        "second_work_extra_author",
        "second_work_other_author",
    ),
)
def test_a_material_variant_is_never_decided_by_how_titles_are_written(options):
    result = _title(
        current="Saga 05 - Example Cafe",
        titles=("Example Caf\u00e9", "Example Cafe"),
        **options,
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.UNRESOLVED_CHOICE,
        ("isbn_title_material_conflict",),
    )


@pytest.mark.parametrize(
    "options",
    (
        {},
        {"second_work_title": "EXAMPLE CAFE"},
        {
            "second_work_authors": ("A. B. Author",),
            "author": "A B Author",
            "local_authors": ("A B Author",),
            "target_authors": ("A B Author",),
        },
    ),
    ids=("same_title", "written_alike", "initials"),
)
def test_one_book_entered_twice_is_not_a_second_work(options) -> None:
    """#2901: a provider's second work record that states the same title, or
    a longer form of it, with the same people is one book entered twice."""
    result = _title(
        current="Saga 05 - Example Cafe",
        titles=("Example Caf\u00e9", "Example Cafe"),
        second_work=True,
        second_work_source=0,
        **options,
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("sources_agree_title",),
    )


@pytest.mark.parametrize(
    "second_title",
    (
        "Example Caf\u00e9: A Story of Examples",
        "Example Caf\u00e9: A Novel",
        "Example Caf\u00e9: 12 Rules for Examples",
    ),
    ids=("subtitle", "generic_tail", "counting_subtitle"),
)
def test_a_second_record_with_a_longer_form_is_the_same_book(second_title) -> None:
    result = _title(
        current="Example Caf\u00e9",
        titles=("Example Caf\u00e9", "Example Caf\u00e9"),
        second_work=True,
        second_work_source=0,
        second_work_title=second_title,
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        ("current_title_most_stated",),
    )


def _outcome(tmp_path, report, mode):
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.domain.automatic_decision import AutomaticDecision
    from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
    from tests.support.evidence_led_titles import publish_title_case

    tmp_path.mkdir(mode=0o700, exist_ok=True)
    repository = open_repository(tmp_path / "state.sqlite3")
    try:
        case_id, _ = publish_title_case(repository, report, mode)
        outcome = ShadowOutcomeSet.from_json(
            repository.persist_shadow_outcome(case_id, 5)
        )
        title = next(
            value for value in outcome.outcomes if value.destination == "title"
        )
        rows = repository._connection.execute(
            "SELECT document FROM automatic_decisions WHERE destination='title'"
        ).fetchall()
        decisions = [AutomaticDecision.from_json(row[0]) for row in rows]
        written = [
            repository.field_effect_authority_source(decision)["decision_value"]
            for decision in decisions
        ]
        return title, decisions, written
    finally:
        repository.close()


@pytest.mark.parametrize(
    "titles",
    (
        ("Example Title", "Example Title", "Example Title: A History of Examples"),
        ("Example Title", "Example Title: A Novel"),
    ),
    ids=("most_stated", "plus_generic_tail"),
)
def test_a_kept_title_does_not_ask_under_automatic(tmp_path, titles) -> None:
    report = isbn_title_report(current="Example Title", titles=titles)

    title, decisions, written = _outcome(tmp_path, report, "automatic")
    assert (title.policy_destination, title.disposition) == (
        "automatic",
        "keep_current",
    )
    # A keep is decided, with nothing to write.
    assert [decision.policy_category for decision in decisions] == ["title_layout"]
    assert written == [None]
    title, decisions, _ = _outcome(tmp_path / "ask", report, "ask")
    assert (title.policy_destination, title.disposition) == ("ask", "manual")


@pytest.mark.parametrize(
    ("options", "option", "value"),
    (
        (
            {
                "current": "Saga 05 - Example Cafe",
                "titles": ("Example Caf\u00e9", "Example Cafe"),
            },
            "replace_target:provider_consensus_noise",
            "Example Cafe",
        ),
        (
            {
                "current": SERIES_PREFIX,
                "titles": ("EXAMPLE TITLE", "EXAMPLE TITLE"),
                "content_title": SERIES_PREFIX,
            },
            "replace_target:provider_consensus_noise",
            "Example Title",
        ),
        (
            {
                "current": SERIES_PREFIX,
                "titles": ("Example Title", "Example Title", SERIES_PREFIX),
            },
            "replace_target:decoration_tidy",
            "Example Title",
        ),
        (
            {"current": BLURB, "titles": ("Example Title", "Example Title", BLURB)},
            "replace_target:decoration_tidy",
            "Example Title",
        ),
    ),
    ids=("sources_agree", "capitals", "series_prefix", "sales_blurb"),
)
def test_a_written_form_title_is_automatic_only_under_automatic(
    tmp_path, options, option, value
) -> None:
    report = isbn_title_report(**options)

    title, decisions, written = _outcome(tmp_path, report, "automatic")
    assert (title.policy_category, title.policy_option, title.disposition) == (
        "title",
        option,
        "candidate",
    )
    assert [decision.policy_option for decision in decisions] == [option]
    assert written == [{"kind": "text", "value": value}]
    title, decisions, _ = _outcome(tmp_path / "ask", report, "ask")
    assert (title.policy_destination, title.disposition) == ("ask", "manual")
    assert decisions == []


@pytest.mark.parametrize(
    ("current", "titles"),
    (
        ("Example Title", ("Example Title", "Example Title")),
        ("Saga 05 - Example Title", ("Example Title", "Example Title")),
        ("EXAMPLE TITLE", ("Example Title", "Example Title")),
        ("Example Title", ("Example Title: A Novel", "Example Title: A Novel")),
    ),
    ids=("rule_2", "rule_3", "rule_3_capitals", "rule_4"),
)
def test_a_title_only_the_book_states_is_never_outvoted(current, titles) -> None:
    result = _title(current=current, titles=titles, content_title="Other Work")

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.UNRESOLVED_CHOICE,
        ("isbn_title_material_conflict",),
    )
    assert "Other Work" in [a.value.value for a in result.alternatives]


@pytest.mark.parametrize(
    "bracket", ("(Unabridged)", "(Movie Tie-In)", "(Penguin Classics)"), ids=str
)
@pytest.mark.parametrize(
    "titles",
    (("Example Title", "Example Title"), ("EXAMPLE TITLE", "EXAMPLE TITLE")),
    ids=("as_written", "capitals"),
)
def test_rule_3_never_drops_a_bracket_that_is_not_series_text(bracket, titles):
    current = f"Example Title {bracket}"
    result = _title(current=current, titles=titles, content_title=current)

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert "isbn_title_material_conflict" in result.reasons
    assert "sources_agree_title" not in result.reasons
    assert result.selected_alternative_id is None
    assert current in {a.value.value for a in result.alternatives}


def test_rule_3_asks_when_a_bracketed_series_it_would_drop_is_not_kept() -> None:
    current = "Example Title (Saga, #2)"
    result = _title(
        current=current,
        titles=("Example Title", "Example Title"),
        content_title=current,
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert "decoration_tidy_series_unpreserved" in result.reasons
    assert result.selected_alternative_id is None


def test_rule_3_drops_a_bracketed_series_the_book_keeps() -> None:
    current = "Example Title (Saga, #2)"
    result = _title(
        current=current,
        titles=("Example Title", "Example Title"),
        content_title=current,
        target_series=(TargetSeries("Saga", "5"),),
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("sources_agree_title",),
    )
    assert _selected(result) == "Example Title"


@pytest.mark.parametrize(
    "titles",
    (
        (
            "Plain Work",
            "Plain Work (Penguin Classics)",
            "Plain Work (Penguin Classics)",
        ),
        ("Plain Work", "Plain Work (Movie Tie-In)", "Plain Work (Movie Tie-In)"),
        ("Plain Work", "Plain Work (Unabridged)"),
    ),
    ids=("penguin_classics", "movie_tie_in", "unabridged"),
)
def test_a_bracket_that_is_not_series_text_only_adds_to_the_current_title(titles):
    """Rule 2 left these asking; the current title stays since #3076."""
    result = _title(current="Plain Work", titles=titles)

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        ("current_title_most_stated",),
    )


@pytest.mark.parametrize(
    ("current", "reason"),
    (
        ("Example Title: A Novel (Penguin Classics)", None),
        ("Saga 05 - Example Title (Unabridged)", None),
        ("Example Title (Penguin Classics) (Saga, #2)", None),
        ("Example Title [Unabridged]", None),
        ("Example Title (Title)", None),
        ("Example Title: A Novel (Le)", None),
        ("Example Title (Saga, #2): A Novel", "decoration_tidy_series_unpreserved"),
    ),
    ids=(
        "tail_and_imprint",
        "prefix_and_unabridged",
        "two_brackets",
        "square_brackets",
        "word_also_in_title",
        "short_word",
        "unkept",
    ),
)
def test_rule_3_keeps_brackets_it_would_drop_with_other_text(current, reason):
    result = _title(
        current=current,
        titles=("Example Title", "Example Title"),
        content_title=current,
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert "isbn_title_material_conflict" in result.reasons
    assert "sources_agree_title" not in result.reasons
    assert reason is None or reason in result.reasons
    assert current in {a.value.value for a in result.alternatives}


def test_rule_3_never_drops_a_volume_letter() -> None:
    result = _title(
        current="Mission (I)",
        titles=("Mission", "Mission"),
        content_title="Mission (I)",
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert "sources_agree_title" not in result.reasons


def test_rule_3_takes_a_title_that_keeps_the_bracketed_words() -> None:
    current = "Example Title (Part One)"
    result = _title(
        current=current,
        titles=("Example Title: Part One", "Example Title: Part One"),
        content_title="Example Title: Part One",
    )

    assert result.outcome is ProposalOutcome.PROPOSE_CHANGE
    assert _selected(result) == "Example Title: Part One"


def test_rule_3_asks_when_the_books_heading_keeps_text_it_would_drop() -> None:
    current = "Example Title (Saga, #2): A Novel"
    result = _title(
        current=current,
        titles=("Example Title", "Example Title"),
        content_title=current,
        target_series=(TargetSeries("Saga", "5"),),
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert result.selected_alternative_id is None


@pytest.mark.parametrize(
    ("content_title", "reason"),
    (
        ("Example Title: A Story of Examples", "file_title_replaced"),
        ("Saga 05 - Example Title", "current_title_most_stated"),
    ),
    ids=("subtitle", "series_prefix"),
)
def test_the_books_own_longer_form_does_not_outvote_two_sources(content_title, reason):
    """#2901: two sources state the current title and none states another. Text
    that names no series the book lacks settles it without the file (#3099)."""
    result = _title(
        current="Example Title",
        titles=("Example Title", "Example Title"),
        content_title=content_title,
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        (reason,),
    )


def test_one_source_keeps_the_title_the_books_own_page_only_adds_to() -> None:
    """Rule 2 needs two sources here; added text needs one (#3076), and the
    record found by the book's ISBN settles it alone (#3099)."""
    result = _title(
        current="Example Title",
        titles=("Example Title",),
        content_title="Example Title: A Story of Examples",
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        ("file_title_replaced",),
    )


@pytest.mark.parametrize(
    ("titles", "content_title"),
    (
        (("Example Title", "Example Title", "Other Words"), "Example Title: A Novel"),
        (("Example Title", "Example Title"), "Example Title: Deluxe Edition"),
        (("Example Title", "Example Title"), "Example Title Two"),
        *(
            (("Example Title", "Example Title"), f"Example Title{tail}")
            for tail in (": Book 2", ": Part II", " (Book 2)", ": 2: Return")
        ),
    ),
    ids=(
        "another_source_title",
        "edition",
        "not_a_longer_form",
        "numbered",
        "roman_part",
        "bracketed_number",
        "number_and_name",
    ),
)
def test_the_books_own_longer_form_still_asks_otherwise(titles, content_title):
    result = _title(current="Example Title", titles=titles, content_title=content_title)

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert content_title in [a.value.value for a in result.alternatives]


@pytest.mark.parametrize(
    "options",
    (
        {
            "local_authors": ("Ada Author", "Bo Other"),
            "target_authors": ("Bo Other", "Ada Author"),
            "provider_authors": ("Ada Author", "Bo Other"),
        },
        {
            "local_authors": ("A. B. Author",),
            "target_authors": ("A. B. Author",),
            "provider_authors": ("A B Author",),
        },
        {
            "local_authors": ("Ada B. Author",),
            "target_authors": ("Ada Author",),
            "provider_authors": ("Ada B. Author",),
        },
        {
            "local_authors": ("Ada Author", "Bea Contributor"),
            "target_authors": ("Ada Author", "Bea Contributor"),
            "provider_authors": ("Ada Author",),
            "role": "translator",
        },
    ),
    ids=("order", "dotted_initials", "middle_initial", "translator_beside_author"),
)
def test_records_name_the_books_authors_person_by_person(options) -> None:
    """#2901: the same people in another order or spelling still carry the
    book's authors, and a translator the record credits as one is set aside."""
    result = _title(
        current="Saga 05 - Example Cafe",
        titles=("Example Caf\u00e9", "Example Cafe"),
        **options,
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("sources_agree_title",),
    )


@pytest.mark.parametrize(
    "options",
    (
        {
            "local_authors": ("Ada Author",),
            "target_authors": ("Ada Author",),
            "provider_authors": ("Ada Author", "Bo Other"),
        },
        {
            "local_authors": ("Ada Author", "Bo Other"),
            "target_authors": ("Ada Author", "Bo Other"),
            "provider_authors": ("Ada Author",),
        },
        {
            "local_authors": ("Ada Author",),
            "target_authors": ("Ada Author",),
            "provider_authors": ("Cy Penname",),
        },
    ),
    ids=("extra_on_record", "extra_on_book", "other_name"),
)
def test_records_naming_other_people_still_carry_no_authors(options) -> None:
    result = _title(
        current="Saga 05 - Example Cafe",
        titles=("Example Caf\u00e9", "Example Cafe"),
        **options,
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE


def _recording_report(
    current: str,
    sources: tuple[tuple[str, str], ...],
    *,
    embedded_asin: str | None = None,
    series: tuple[tuple[str, str] | None, ...] | None = None,
):
    """A recording whose sources were looked up by ASIN, with these titles."""
    from mechanical_librarian.application.metadata_report import (
        MetadataLookup,
        qualify_provider_observation,
    )
    from mechanical_librarian.domain.metadata_report import (
        ClaimKind,
        FileFacts,
        LocalClaim,
        MetadataReport,
        ProviderObservation,
        ProviderQueryKind,
        ProviderStatus,
        TargetDestination,
        TargetFacts,
        TargetField,
        TargetFieldState,
    )
    from tests.support.audiobook_reports import (
        audio_local_claims,
        audio_target_fields,
        audiobook_candidate,
    )
    from tests.support.metadata_report_doubles import single_track_audio_facts

    claims = audio_local_claims()
    if embedded_asin is not None:
        claims = (
            *claims,
            LocalClaim.create(
                kind=ClaimKind.ASIN,
                observed=embedded_asin,
                canonical=embedded_asin,
                excerpt=embedded_asin,
                applicability="not_applicable",
                basis="embedded_tag",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                occurrence=3,
            ),
        )
    audio = single_track_audio_facts("b" * 64)
    lookup = MetadataLookup(
        ProviderQueryKind.ASIN,
        claims,
        work_title="Ember Tide Protocol" if series is None else current,
        work_authors=("Corin Halloway",),
        audio=audio,
    )
    providers = tuple(
        qualify_provider_observation(
            ProviderObservation(
                name,
                ProviderStatus.CANDIDATES,
                (),
                (
                    audiobook_candidate(
                        claims,
                        provider=name,
                        title=title,
                        identity=f"product-{i}",
                        series=None if series is None else series[i],
                    ),
                ),
                ProviderQueryKind.ASIN,
                authority,
            ),
            lookup,
        )
        for i, (authority, title) in enumerate(sources)
        for name in ("catalogue" if i == 0 else f"source{i}",)
    )
    fields = tuple(
        TargetField(TargetDestination.TITLE, TargetFieldState.VALUE, current)
        if field.destination is TargetDestination.TITLE
        else field
        for field in audio_target_fields()
    )
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", "item-1", fields),
        file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
        local_claims=claims,
        local_reasons=("embedded_tag_duration",),
        providers=tuple(sorted(providers, key=lambda value: value.provider)),
        audio=audio,
    )


def _recording_title(current: str, sources: tuple[tuple[str, str], ...]):
    proposal = evaluate_report(_recording_report(current, sources))
    return next(r for r in proposal.results if r.destination.value == "title")


def test_an_audiobooks_sources_elect_the_written_form_of_its_title() -> None:
    """Two recording sources that differ only in how they write the title
    elect it on an audiobook as on an ebook (#2992)."""
    result = _recording_title(
        "Saga 05 - Ember Tide Protocol",
        (
            ("audible_catalog", "Ember Tid\u00e9 Protocol"),
            ("audiosilo", "Ember Tide Protocol"),
        ),
    )

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("sources_agree_title",),
    )
    assert _selected(result) == "Ember Tide Protocol"


def test_audible_and_audnexus_are_one_source_for_a_written_form() -> None:
    """Audnexus repeats Audible's record, so the two never make two sources
    (#2992)."""
    result = _recording_title(
        "Saga 05 - Ember Tide Protocol",
        (
            ("audible_catalog", "Ember Tid\u00e9 Protocol"),
            ("audnexus", "Ember Tide Protocol"),
        ),
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert len(result.alternatives) == 2


@pytest.mark.parametrize(
    ("other", "outcome", "value"),
    [
        pytest.param(("Wrong Saga", "2"), "abstain", None, id="another-series"),
        pytest.param(
            ("Tide Cycle", "1"),
            "projected",
            ({"name": "Tide Cycle", "sequence": "1"},),
            id="the-same-series",
        ),
    ],
)
def test_two_recording_sources_that_give_different_series_ask(
    other: tuple[str, str],
    outcome: str,
    value: tuple[dict[str, str], ...] | None,
) -> None:
    """A series whose name stands in the book's title is in no safe combination
    with it, which says nothing for the other source's series (#3014)."""
    title = "Tide Cycle and the Glass Harbour"
    builtin = MetadataPolicyProfile.builtin()
    destinations = {**dict(builtin.destinations), "series": "automatic"}
    policy = resolve_policy(
        MetadataPolicyProfile.create(
            "Two series",
            {**dict(builtin.options), "series": "primary_narrative"},
            destinations,
        ),
        "audio",
    )
    report = _recording_report(
        title,
        (("audible_catalog", title), ("audiosilo", title)),
        embedded_asin="B0SYNE7P1K",
        series=(("Tide Cycle", "1"), other),
    )
    proposal = evaluate_report(report, policy.resolved_id, destinations)
    preview = compile_rich_metadata_preview(
        policy, report, proposal, starter_genre_list()
    )

    field = next(field for field in preview.fields if field.field == "series")

    assert (field.outcome, field.desired_value) == (outcome, value)


def test_an_audiobook_written_form_that_loses_a_series_label_is_not_elected() -> None:
    result = _recording_title(
        "Ember Tide Protocol (Saga Book 2)",
        (
            ("audible_catalog", "Ember Tid\u00e9 Protocol"),
            ("audiosilo", "Ember Tide Protocol"),
        ),
    )

    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert "decoration_tidy_series_unpreserved" in result.reasons


def test_an_owners_answer_on_an_audiobook_title_is_never_written_over(
    tmp_path,
) -> None:
    """The written form an audiobook now elects never replaces the title the
    owner kept (#2992)."""
    import json

    from tests.support.owner_values import OwnerStore

    report = _recording_report(
        "Saga 05 - Ember Tide Protocol",
        (
            ("audible_catalog", "Ember Tid\u00e9 Protocol"),
            ("audiosilo", "Ember Tide Protocol"),
        ),
    )
    builtin = MetadataPolicyProfile.builtin()
    profile = MetadataPolicyProfile.create(
        "Titles",
        dict(builtin.options),
        {**dict(builtin.destinations), "title_layout": "automatic"},
    )
    store = OwnerStore(tmp_path, None)

    def about_to_write() -> set[str]:
        return {
            str(document["destination"])
            for document in map(
                json.loads,
                store.repository.pending_field_effect_case_decision_documents(
                    store.case.review_case_id
                ),
            )
            if str(document.get("schema_version", "")).startswith("automatic")
            and document["outcome"] == "candidate"
        }

    try:
        store.activate(profile, report.target.library)
        store.publish(report)
        assert "title" in about_to_write()
        store.decide("keep_current", destination="title")
        assert "title" not in about_to_write()
        store.publish(report)
        assert "title" not in about_to_write()
    finally:
        store.close()


@pytest.mark.parametrize(
    ("audible_title", "written"),
    (("The Iron Harbour", False), ("Ember Tide Protocol", True)),
    ids=("another_work", "this_work"),
)
def test_a_settled_audiobook_title_never_fills_another_works_cover(
    tmp_path, audible_title: str, written: bool
) -> None:
    """Two sources state the library's title, so it is kept; Audible's record
    names another work, whose picture still never fills the empty cover
    (#2992)."""
    import json
    from dataclasses import replace

    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.cover_consideration import (
        CoverConsiderationService,
    )
    from mechanical_librarian.domain.cover_evidence import (
        CoverArtifact,
        CoverSourceKind,
    )
    from mechanical_librarian.domain.metadata_report import MetadataReport
    from mechanical_librarian.domain.review_case import ReviewCase
    from tests.support.audiobook_reports import publish_audiobook_preview
    from tests.support.cover_packet_cases import _audiobook_cover_source
    from tests.support.cover_producers import _preview

    base = _recording_report(
        "Ember Tide Protocol",
        (
            ("audible_catalog", audible_title),
            ("audiosilo", "Ember Tide Protocol"),
            ("hardcover", "Ember Tide Protocol"),
        ),
        embedded_asin="B0SYNE7P1K",
    )
    audible = next(p for p in base.providers if p.authority == "audible_catalog")
    (record,) = audible.candidates
    payload = _preview(41)
    source = _audiobook_cover_source(
        41,
        payload,
        CoverSourceKind.AUDIBLE_CATALOG,
        audible.provider,
        "0f1e2d3c4b5a6970",
    )
    assert source.artifact is not None and source.provenance is not None
    source = replace(
        source,
        artifact=CoverArtifact.create(
            b"original",
            payload,
            "image/png",
            1000,
            1000,
            source.artifact.perceptual_hash,
        ),
        provenance=replace(
            source.provenance,
            work_identity=record.work_identity,
            edition_identity=record.identity,
        ),
    )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
        cover_sources=(source,),
    )
    title = next(
        r for r in evaluate_report(report).results if r.destination.value == "title"
    )
    assert title.outcome is ProposalOutcome.KEEP

    repository = open_repository(tmp_path / "reports.sqlite")
    try:
        case_id, _ = publish_audiobook_preview(repository, report, ("cover_order",))
        case = ReviewCase.create_from_data(
            json.loads(repository.get_review_case(case_id))["case"]
        )
        CoverConsiderationService(
            repository,
            read_preview=lambda *_: payload,
            read_preview_digest=lambda _: payload,
            clock=lambda: 10,
        ).ensure(
            case_id,
            report.to_json(),
            next(p for p in case.proposals if p["destination"] == "cover"),
        )
        chosen = [
            decision
            for decision in map(
                json.loads, repository.get_review_case_decisions(case_id)
            )
            if "candidate_reference" in decision
        ]
        assert bool(chosen) is written
    finally:
        repository.close()


@pytest.mark.parametrize(
    ("left", "right", "alike"),
    (
        ("Glass Tide, The", "The Glass Tide", True),
        ("Glass Tide", "The Glass Tide", True),
        ("A Glass Tide", "The Glass Tide", False),
        ("Harbour Saga 2: The Glass Tide", "The Glass Tide", True),
        ("The Glass Tide (Harbour Saga, #2)", "The Glass Tide", True),
        ("The Glass Tide (Harbour Saga, #2)", "Harbour Saga 02: Glass Tide", True),
        ("The Glass Tide (Harbour Saga, #2)", "The Glass Tide (Harbour Saga)", True),
        ("The Glass Tide (Harbour Saga, #2)", "Harbour Saga 1: Glass Tide", False),
        ("Harbour Saga 2: The Glass Tide", "Harbour Saga 1: The Glass Tide", False),
        ("The Glass Tide (Book 2)", "The Glass Tide", False),
        ("Book 2: The Glass Tide", "The Glass Tide", False),
        ("Volume 2: The Glass Tide", "Volume 1: The Glass Tide", False),
        ("2: The Glass Tide", "The Glass Tide", False),
        ("1984: A Novel", "A Novel", False),
        ("Harbour Saga 2: Harbour Saga", "Harbour Saga", False),
        ("The Glass Tide (Abridged)", "The Glass Tide", False),
        ("The Glass Tide Returns", "The Glass Tide", False),
    ),
)
def test_a_series_label_or_article_is_another_way_to_write_a_title(
    left: str, right: str, alike: bool
) -> None:
    assert _titles_read_alike(left, right, ("Harbour Saga",)) is alike
    assert _titles_read_alike(right, left, ("Harbour Saga",)) is alike
