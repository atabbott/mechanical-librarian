"""The name variants fold (#1522): ADR-0018's creator comparison, with its
comma inversion applied to every form, and the folds a group needs."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.name_variants import NameVariants
from mechanical_librarian.application.review_web import (
    ReviewWebError,
    _encode_cursor,
    library_work_id,
)
from mechanical_librarian.domain.metadata_report import (
    CreatorFold,
    FileFacts,
    MetadataReport,
    ProviderObservation,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    comma_inverted_name,
    creator_comparison_key,
    creator_name_key,
    default_target_fields,
)
from mechanical_librarian.domain.name_variants import (
    composition_only,
    name_form_digest,
    needed_folds,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.review_cases import _report

COMPOSITION = CreatorFold.COMPOSITION
CASE = CreatorFold.CASE
SPACING = CreatorFold.SPACING
PUNCTUATION = CreatorFold.PUNCTUATION
NAME_ORDER = CreatorFold.NAME_ORDER

# Forms that are one group, and the folds that group needs.
GROUPED: tuple[tuple[str, tuple[str, ...], tuple[CreatorFold, ...]], ...] = (
    ("composition", ("Zoe\u0301 Family", "Zo\u00e9 Family"), (COMPOSITION,)),
    ("case", ("Given Family", "GIVEN FAMILY"), (CASE,)),
    ("sharp_s", ("Given Strau\u00df", "Given Strauss"), (CASE,)),
    # S4: `str.casefold` joins a ligature to its letters, under case.
    ("ligature", ("\ufb01ona Family", "fiona Family"), (CASE,)),
    ("spacing_run", ("Given  Family", "Given Family"), (SPACING,)),
    ("no_break_space", ("Given\u00a0Family", "Given Family"), (SPACING,)),
    (
        "double_quotes",
        ("Given \u201cNick\u201d Family", 'Given "Nick" Family'),
        (PUNCTUATION,),
    ),
    (
        "single_quotes",
        ("Given \u2018Nick\u2019 Family", "Given 'Nick' Family"),
        (PUNCTUATION,),
    ),
    ("apostrophe", ("Given O\u2019Family", "Given O'Family"), (PUNCTUATION,)),
    ("en_dash", ("Given Family\u2013Name", "Given Family-Name"), (PUNCTUATION,)),
    ("em_dash", ("Given Family\u2014Name", "Given Family-Name"), (PUNCTUATION,)),
    ("name_order", ("Family, Given", "Given Family"), (NAME_ORDER,)),
    (
        "initials_inverted",
        ("Family, G. H.", "G. H. Family"),
        (NAME_ORDER,),
    ),
    (
        "author_demonstration",
        ("Given O'Family", "Given O\u2019Family", "O'Family, Given"),
        (PUNCTUATION, NAME_ORDER),
    ),
    (
        "narrator_demonstration",
        ("Reader One", "READER ONE", "One, Reader"),
        (CASE, NAME_ORDER),
    ),
    (
        "inverted_variant",
        ("FAMILY,  Given", "Given Family"),
        (CASE, SPACING, NAME_ORDER),
    ),
    # Spacing around an inversion's comma is spacing, not name order.
    ("comma_doubled_space", ("Family, Given", "Family,  Given"), (SPACING,)),
    ("comma_without_space", ("Family, Given", "Family,Given"), (SPACING,)),
    ("comma_spaced_before", ("Family, Given", "Family , Given"), (SPACING,)),
    (
        "comma_without_space_inverted",
        ("Family,Given", "Given Family"),
        (SPACING, NAME_ORDER),
    ),
)

# Pairs of forms that are never one group, by design.
NEVER_GROUPED: tuple[tuple[str, str, str], ...] = (
    ("initial_and_full_name", "G. Family", "Given Family"),
    ("full_stops_between_initials", "G.H. Family", "G. H. Family"),
    ("initials_without_stops", "G. H. Family", "GH Family"),
    ("added_middle_name", "Given Middle Family", "Given Family"),
    ("added_initial", "Given M. Family", "Given Family"),
    ("accent", "Zo\u00e9 Family", "Zoe Family"),
    ("other_script", "\u0410nna Family", "Anna Family"),
    ("full_width", "\uff27iven Family", "Given Family"),
    ("family_first_without_comma", "Family Given", "Given Family"),
    ("several_names", "Given One and Given Two", "Given One"),
    ("several_names_semicolon", "Given One; Given Two", "Given One"),
    ("credit_line", "Narrated by Reader One", "Reader One"),
    ("two_commas", "Family, Given, Other", "Given, Other Family"),
    ("suffix", "Family, Given Jr", "Given Jr Family"),
    ("lone_v_suffix", "Family, Given V", "Given V Family"),
    ("doctorate_suffix", "Family, Given PhD", "Given PhD Family"),
    ("organisation_word", "Family Press, Given", "Given Family Press"),
    ("joining_word", "Family, Given and Other", "Given and Other Family"),
    ("joining_ampersand", "Family, Given & Other", "Given & Other Family"),
    ("semicolon", "Family, Given; Other", "Given; Other Family"),
    ("slash", "Family, Given/Other", "Given/Other Family"),
    ("nine_word_side", "Family, A B C D E F G H I", "A B C D E F G H I Family"),
    ("side_over_128", "Family, " + "G" * 129, "G" * 129 + " Family"),
    ("unpaired_quote", "Family, \u201cGiven", "\u201cGiven Family"),
    ("side_without_letter", "Family, .-", ".- Family"),
    ("digit_in_side", "Family, Given 2", "Given 2 Family"),
)

ALL_FORMS = tuple(form for _, forms, _ in GROUPED for form in forms) + tuple(
    form for _, first, second in NEVER_GROUPED for form in (first, second)
)


@pytest.mark.parametrize(
    ("forms", "folds"),
    [(forms, folds) for _, forms, folds in GROUPED],
    ids=[name for name, _, _ in GROUPED],
)
def test_each_fold_step_groups_forms_and_names_what_it_needs(
    forms: tuple[str, ...], folds: tuple[CreatorFold, ...]
) -> None:
    assert len({creator_name_key(form) for form in forms}) == 1
    assert needed_folds(forms) == folds


@pytest.mark.parametrize(
    ("first", "second"),
    [(first, second) for _, first, second in NEVER_GROUPED],
    ids=[name for name, _, _ in NEVER_GROUPED],
)
def test_never_grouped_forms_keep_their_own_keys(first: str, second: str) -> None:
    assert creator_name_key(first) != creator_name_key(second)


@pytest.mark.parametrize(
    "form", ALL_FORMS, ids=[f"form{i}" for i in range(len(ALL_FORMS))]
)
def test_default_key_is_the_comparison_with_its_inversion(form: str) -> None:
    assert creator_name_key(form) == (
        comma_inverted_name(form) or creator_comparison_key(form)
    )


def test_inversion_applies_to_every_form_not_only_a_sole_author() -> None:
    # The proposal comparison inverts a sole author only; the listing key
    # inverts each form on its own.
    assert creator_name_key("Family, Given") == "given family"
    assert creator_comparison_key("Family, Given") == "family, given"


def test_folds_are_listed_in_comparison_order() -> None:
    assert [fold.value for fold in CreatorFold] == [
        "composition",
        "case",
        "spacing",
        "punctuation",
        "name_order",
    ]


def test_composition_only_marks_forms_that_look_identical() -> None:
    forms = ("Zoe\u0301 Family", "Zo\u00e9 Family", "ZO\u00c9 FAMILY")
    assert [composition_only(form, forms) for form in forms] == [True, True, False]
    assert not composition_only("Given Family", ("Given Family", "GIVEN FAMILY"))


def test_form_digest_names_one_exact_form() -> None:
    digest = name_form_digest("Given Family")
    assert len(digest) == 64
    assert set(digest) <= set("0123456789abcdef")
    assert digest == name_form_digest("Given Family")
    assert digest != name_form_digest("GIVEN FAMILY")
    assert name_form_digest("Zoe\u0301") != name_form_digest("Zo\u00e9")


# --- The read model over a store (#1522) -------------------------------------------

NamesOrState = tuple[str, ...] | TargetFieldState


def _named_field(field: TargetField, value: NamesOrState) -> TargetField:
    if type(value) is TargetFieldState:
        return replace(field, state=value)
    return replace(field, state=TargetFieldState.VALUE, value=value)


def named_report(
    index: int,
    authors: NamesOrState,
    narrators: NamesOrState = TargetFieldState.MISSING,
    *,
    library: str = "ebooks",
    title: str | None = None,
) -> MetadataReport:
    """A report whose target holds `authors` and `narrators`: forms, or a state."""
    stated = {
        TargetDestination.AUTHORS: authors,
        TargetDestination.NARRATORS: narrators,
    }
    source = _report()
    return MetadataReport.create(
        target=TargetFacts(
            "primary",
            library,
            f"work-{index:04d}",
            tuple(
                _named_field(field, stated[field.destination])
                if field.destination in stated
                else field
                for field in default_target_fields(title or f"Named work {index:04d}")
            ),
        ),
        file=FileFacts(0, f"{index + 1:064x}", f"{index + 5001:064x}"),
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=(ProviderObservation(f"provider-{index}", ProviderStatus.NO_MATCH),),
    )


def _names(repository: SQLiteMetadataReportRepository) -> Any:
    """The read model, its pages read as the JSON they become."""
    return NameVariants(repository)


_LABELS = {
    ("primary", "ebooks"): "Ebooks",
    ("primary", "audiobooks"): "Audiobooks",
    ("primary", "empty"): "Empty shelf",
}


@pytest.fixture
def repository(tmp_path: Path) -> Iterator[SQLiteMetadataReportRepository]:
    repository = open_repository(tmp_path / "application.sqlite3")
    try:
        yield repository
    finally:
        repository.close()


def _publish(
    repository: SQLiteMetadataReportRepository,
    *reports: MetadataReport,
    case: bool = False,
) -> None:
    for report in reports:
        repository.publish(report, lambda: True)
        if case:
            proposal = evaluate_report(report)
            repository.publish_proposal(proposal)
            repository.admit_review_case(proposal)


def _demonstration(repository: SQLiteMetadataReportRepository) -> None:
    """The issue's demonstration library, with an author and a narrator
    form beside it that must group with nothing."""
    authors = ("Given O'Family",) * 2 + ("Given O\u2019Family",) * 2
    _publish(
        repository,
        *(named_report(index, (form,)) for index, form in enumerate(authors)),
        # The narrator role never groups with the author role.
        named_report(4, ("O'Family, Given",), ("GIVEN O'FAMILY",)),
    )
    narrators = ("Reader One",) * 3 + ("READER ONE", "One, Reader", "R. One")
    _publish(
        repository,
        *(
            named_report(
                10 + index,
                # The same author form in another library groups with nothing.
                ("Given O\u2019Family",) if index == 0 else TargetFieldState.MISSING,
                (form,),
                library="audiobooks",
            )
            for index, form in enumerate(narrators)
        ),
    )


def test_summary_counts_each_library_and_role(
    repository: SQLiteMetadataReportRepository,
) -> None:
    _demonstration(repository)
    assert _names(repository).summary(_LABELS) == {
        "schema_version": "review-name-variants-v1",
        "libraries": [
            {
                "connection": "primary",
                "library": "ebooks",
                "label": "Ebooks",
                "authors": {"groups": 1, "works": 5},
                "narrators": {"groups": 0, "works": 0},
            },
            {
                "connection": "primary",
                "library": "audiobooks",
                "label": "Audiobooks",
                "authors": {"groups": 0, "works": 0},
                "narrators": {"groups": 1, "works": 5},
            },
            {
                "connection": "primary",
                "library": "empty",
                "label": "Empty shelf",
                "authors": {"groups": 0, "works": 0},
                "narrators": {"groups": 0, "works": 0},
            },
        ],
    }
    # Only the configured libraries are listed.
    assert _names(repository).summary({})["libraries"] == []


def test_groups_list_forms_in_code_point_order_with_their_folds(
    repository: SQLiteMetadataReportRepository,
) -> None:
    _demonstration(repository)
    names = _names(repository)
    authors = names.groups(_LABELS, "primary", "ebooks", "authors", None)
    forms = ["Given O'Family", "Given O\u2019Family", "O'Family, Given"]
    assert authors == {
        "schema_version": "review-name-variants-v1",
        "connection": "primary",
        "library": "ebooks",
        "role": "authors",
        "total_groups": 1,
        "total_works": 5,
        "groups": [
            {
                "token": name_form_digest(forms[0]),
                "works": 5,
                "forms": [
                    {
                        "form": form,
                        "token": name_form_digest(form),
                        "works": works,
                        "composition_only": False,
                    }
                    for form, works in zip(forms, (2, 2, 1), strict=True)
                ],
                "more_forms": 0,
                "folds": ["punctuation", "name_order"],
            }
        ],
        "next_cursor": None,
        "previous_cursor": None,
    }
    narrators = names.groups(_LABELS, "primary", "audiobooks", "narrators", None)
    (group,) = narrators["groups"]
    assert [form["form"] for form in group["forms"]] == [
        "One, Reader",
        "READER ONE",
        "Reader One",
    ]
    assert [form["works"] for form in group["forms"]] == [1, 1, 3]
    assert group["folds"] == ["case", "name_order"]
    assert group["works"] == 5
    for library, role in (("ebooks", "narrators"), ("audiobooks", "authors")):
        empty = names.groups(_LABELS, "primary", library, role, None)
        assert (empty["groups"], empty["total_groups"], empty["total_works"]) == (
            [],
            0,
            0,
        )


def test_a_work_holding_two_forms_of_a_group_counts_once(
    repository: SQLiteMetadataReportRepository,
) -> None:
    _publish(
        repository,
        named_report(1, ("Given Family", "GIVEN FAMILY")),
        named_report(2, ("Given Family",)),
    )
    page = _names(repository).groups(_LABELS, "primary", "ebooks", "authors", None)
    (group,) = page["groups"]
    assert (page["total_works"], group["works"]) == (2, 2)
    assert [form["works"] for form in group["forms"]] == [1, 2]
    assert _names(repository).summary(_LABELS)["libraries"][0]["authors"] == {
        "groups": 1,
        "works": 2,
    }


def test_composition_only_forms_are_marked(
    repository: SQLiteMetadataReportRepository,
) -> None:
    _publish(
        repository,
        named_report(1, ("Zoe\u0301 Family",)),
        named_report(2, ("Zo\u00e9 Family",)),
        named_report(3, ("ZO\u00c9 FAMILY",)),
    )
    (group,) = _names(repository).groups(_LABELS, "primary", "ebooks", "authors", None)[
        "groups"
    ]
    assert [(form["form"], form["composition_only"]) for form in group["forms"]] == [
        ("ZO\u00c9 FAMILY", False),
        ("Zoe\u0301 Family", True),
        ("Zo\u00e9 Family", True),
    ]
    assert group["folds"] == ["composition", "case"]


@pytest.mark.parametrize(
    "state",
    [state for state in TargetFieldState if state is not TargetFieldState.VALUE],
    ids=[
        state.value for state in TargetFieldState if state is not TargetFieldState.VALUE
    ],
)
def test_a_field_not_holding_a_value_is_in_no_group(
    repository: SQLiteMetadataReportRepository, state: TargetFieldState
) -> None:
    _publish(
        repository,
        named_report(1, ("Given Family",), ("Reader One",)),
        named_report(2, state, state),
    )
    assert _names(repository).summary(_LABELS)["libraries"][0] == {
        "connection": "primary",
        "library": "ebooks",
        "label": "Ebooks",
        "authors": {"groups": 0, "works": 0},
        "narrators": {"groups": 0, "works": 0},
    }


def test_a_group_lists_sixteen_forms_and_counts_the_rest(
    repository: SQLiteMetadataReportRepository,
) -> None:
    # Eighteen casings of one name, each on its own work.
    forms = sorted(
        "".join(
            letter.upper() if index >> bit & 1 else letter
            for bit, letter in enumerate("given family")
        )
        for index in range(18)
    )
    _publish(
        repository,
        *(named_report(index, (form,)) for index, form in enumerate(forms)),
    )
    (group,) = _names(repository).groups(_LABELS, "primary", "ebooks", "authors", None)[
        "groups"
    ]
    assert [form["form"] for form in group["forms"]] == forms[:16]
    assert group["more_forms"] == 2
    assert group["works"] == 18
    assert group["token"] == name_form_digest(forms[0])


def test_groups_page_by_fifty_in_key_order(
    repository: SQLiteMetadataReportRepository,
) -> None:
    _publish(
        repository,
        *(
            named_report(
                index, (f"Given{index:02d} Family", f"GIVEN{index:02d} FAMILY")
            )
            for index in range(51)
        ),
    )
    names = _names(repository)
    first = names.groups(_LABELS, "primary", "ebooks", "authors", None)
    groups = first["groups"]
    assert type(groups) is list and len(groups) == 50
    assert [group["forms"][0]["form"] for group in groups[:2]] == [
        "GIVEN00 FAMILY",
        "GIVEN01 FAMILY",
    ]
    assert (first["total_groups"], first["previous_cursor"]) == (51, None)
    cursor = first["next_cursor"]
    assert type(cursor) is str
    second = names.groups(_LABELS, "primary", "ebooks", "authors", cursor)
    assert [group["forms"][0]["form"] for group in second["groups"]] == [
        "GIVEN50 FAMILY"
    ]
    assert second["next_cursor"] is None
    assert type(second["previous_cursor"]) is str
    # A cursor is bound to its library and role.
    for library, role in (("audiobooks", "authors"), ("ebooks", "narrators")):
        with pytest.raises(ReviewWebError) as raised:
            names.groups(_LABELS, "primary", library, role, cursor)
        assert raised.value.code == "request"


def test_a_forms_works_page_by_twenty_and_open_in_library(
    repository: SQLiteMetadataReportRepository,
) -> None:
    _publish(
        repository,
        *(
            named_report(
                index, ("Given Family", "Other Writer"), title=f"Title {index:02d}"
            )
            for index in range(21)
        ),
        named_report(30, ("GIVEN FAMILY",), title="A cased title"),
    )
    _publish(repository, named_report(31, ("GIVEN FAMILY",), title="Opened"), case=True)
    names = _names(repository)
    token = name_form_digest("Given Family")
    first = names.works(_LABELS, "primary", "ebooks", "authors", token, None)
    assert first["form"] == {"form": "Given Family", "works": 21}
    assert first["total"] == 21
    works = first["works"]
    assert type(works) is list and len(works) == 20
    assert works[0] == {
        "title": "Title 00",
        "authors": ["Given Family", "Other Writer"],
        "review_case_id": None,
        "work_id": library_work_id("primary", "ebooks", "work-0000"),
    }
    cursor = first["next_cursor"]
    assert type(cursor) is str and first["previous_cursor"] is None
    second = names.works(_LABELS, "primary", "ebooks", "authors", token, cursor)
    assert [work["title"] for work in second["works"]] == ["Title 20"]
    # A cursor is bound to its form.
    other = name_form_digest("GIVEN FAMILY")
    with pytest.raises(ReviewWebError):
        names.works(_LABELS, "primary", "ebooks", "authors", other, cursor)
    cased = names.works(_LABELS, "primary", "ebooks", "authors", other, None)
    assert [work["title"] for work in cased["works"]] == ["A cased title", "Opened"]
    opened = cased["works"][1]
    assert type(opened["review_case_id"]) is str
    assert opened["review_case_id"].startswith("review_case_")


def test_a_token_no_work_holds_is_an_empty_page(
    repository: SQLiteMetadataReportRepository,
) -> None:
    _demonstration(repository)
    names = _names(repository)
    # A held form, asked for under the other role or in another library.
    held = name_form_digest("Reader One")
    for library, role, token in (
        ("audiobooks", "narrators", name_form_digest("Nobody Holds This")),
        ("audiobooks", "authors", held),
        ("ebooks", "narrators", held),
    ):
        page = names.works(_LABELS, "primary", library, role, token, None)
        assert (page["form"], page["works"], page["total"]) == (None, [], 0)
        assert (page["next_cursor"], page["previous_cursor"]) == (None, None)


def test_a_successor_report_regroups_the_work(
    repository: SQLiteMetadataReportRepository,
) -> None:
    earlier = named_report(2, ("GIVEN FAMILY",))
    _publish(repository, named_report(1, ("Given Family",)), earlier)
    names = _names(repository)
    assert (
        names.groups(_LABELS, "primary", "ebooks", "authors", None)["total_groups"] == 1
    )
    # The target now states the other form: the work's next preparation
    # publishes a successor, and the group is gone.
    repository.publish(
        named_report(2, ("Given Family",)),
        lambda: True,
        expected_current=earlier.report_id,
    )
    assert (
        names.groups(_LABELS, "primary", "ebooks", "authors", None)["total_groups"] == 0
    )
    assert (
        names.works(
            _LABELS,
            "primary",
            "ebooks",
            "authors",
            name_form_digest("GIVEN FAMILY"),
            None,
        )["form"]
        is None
    )


@pytest.mark.parametrize(
    ("connection", "library", "role", "form", "cursor"),
    [
        ("primary", "unconfigured", "authors", "0" * 64, None),
        ("other", "ebooks", "authors", "0" * 64, None),
        ("primary", "ebooks", "publishers", "0" * 64, None),
        ("primary", "ebooks", "authors", "0" * 63, None),
        ("primary", "ebooks", "authors", "G" * 64, None),
        ("primary", "ebooks", "authors", "0" * 64, "not-a-cursor"),
        (
            "primary",
            "ebooks",
            "authors",
            "0" * 64,
            _encode_cursor(20, "library", "all", None),
        ),
    ],
    ids=[
        "unconfigured_library",
        "unconfigured_connection",
        "role",
        "short_token",
        "token_alphabet",
        "malformed_cursor",
        "foreign_cursor",
    ],
)
def test_requests_outside_the_closed_parameters_are_refused(
    repository: SQLiteMetadataReportRepository,
    connection: str,
    library: str,
    role: str,
    form: str,
    cursor: str | None,
) -> None:
    names = _names(repository)
    with pytest.raises(ReviewWebError) as raised:
        names.works(_LABELS, connection, library, role, form, cursor)
    assert raised.value.code == "request"
    if form == "0" * 64:
        with pytest.raises(ReviewWebError) as raised:
            names.groups(_LABELS, connection, library, role, cursor)
        assert raised.value.code == "request"
