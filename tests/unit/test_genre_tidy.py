"""What Automatic writes to genres under each choice, read through the list.

One case per row of the rule table for #1347 PR E: Fill only, Tidy and add,
and Replace, over the shipped list. "Fantasy Fiction" means Fantasy,
"Romantasy" means Fantasy and Romance, "Fiction", "Literature" and
"Audiobook" are left out, and "Zorblax" is unknown.
"""

import pytest

from mechanical_librarian.domain.genre_list import (
    MOST_HELD_GENRES,
    starter_genre_list,
    tidy_genres,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.rich_metadata_preview import (
    compile_rich_metadata_preview,
)
from tests.support.genre_reports import (
    audiobook_genre_report,
    genre_report,
    sourced_genre_report,
)

LIST = starter_genre_list()
KEEP = "keep"
OPTIONS = ("fill_empty", "add", "replace")


def _ebook(present: tuple[str, ...] | None, *sources: str) -> MetadataReport:
    return genre_report(
        current=present,
        state=TargetFieldState.MISSING if present is None else TargetFieldState.VALUE,
        genres=sources,
    )


def _written(report: MetadataReport, option: str) -> object:
    """The genres Automatic would write, KEEP when it writes none, or the
    reason it abstains."""
    builtin = MetadataPolicyProfile.builtin()
    profile = MetadataPolicyProfile.create(
        "Genres",
        {**dict(builtin.options), "genres": option},
        {**dict(builtin.destinations), "genres": "automatic"},
    )
    policy = resolve_policy(profile, report.target.library)
    proposal = evaluate_report(
        report, policy.resolved_id, human_review_destinations(policy)
    )
    field = next(
        value
        for value in compile_rich_metadata_preview(
            policy, report, proposal, LIST
        ).fields
        if value.field == "genres"
    )
    if field.outcome == "projected":
        return field.desired_value
    if field.outcome == "no_op" or field.reason in {"no_candidate", None}:
        return KEEP
    return field.reason


_LISTED = tuple(genre for genre in LIST.genres if genre != "Horror")[:MOST_HELD_GENRES]
ROWS = {
    "1 empty": (_ebook(None, "Fantasy Fiction"), ("Fantasy",), ("Fantasy",)),
    "2 an audiobook's format word": (
        audiobook_genre_report(("Audiobook",), ("Horror Fiction",)),
        ("Horror",),
        ("Horror",),
    ),
    "3 an ebook's format word": (
        _ebook(("Audiobook",), "Horror Fiction"),
        KEEP,
        ("Horror",),
    ),
    "4 only left-out names and no source": (
        _ebook(("Fiction", "Literature")),
        KEEP,
        KEEP,
    ),
    "5 only left-out names": (
        _ebook(("Fiction", "Literature"), "Horror Fiction"),
        KEEP,
        ("Horror",),
    ),
    "6 an unknown name": (
        _ebook(("Zorblax", "Fantasy Fiction"), "Horror Fiction"),
        KEEP,
        ("Zorblax", "Fantasy", "Horror"),
    ),
    "7 a name for two genres": (
        _ebook(("Romantasy",), "Horror Fiction"),
        KEEP,
        ("Fantasy", "Romance", "Horror"),
    ),
    "8 a source name for two genres": (
        _ebook(None, "Romantasy"),
        ("Fantasy", "Romance"),
        ("Fantasy", "Romance"),
    ),
    "9 a full field": (
        _ebook(_LISTED, "Horror Fiction"),
        KEEP,
        "target_projection_oversized",
    ),
    "11 no usable source": (
        _ebook(("Fantasy Fiction", "Fiction"), "Fiction"),
        KEEP,
        KEEP,
    ),
    "14 no reorder": (_ebook(("Thriller", "Mystery"), "Mystery"), KEEP, KEEP),
    "15 already the source's genres": (
        _ebook(("Fantasy",), "Fantasy Fiction"),
        KEEP,
        KEEP,
    ),
}
# What Replace writes for each row, where it differs from Tidy and add.
REPLACED = {
    "6 an unknown name": ("Horror",),
    "7 a name for two genres": ("Horror",),
    "9 a full field": ("Horror",),
    "14 no reorder": ("Mystery",),
}


@pytest.mark.parametrize("row", ROWS)
def test_each_choice_writes_what_the_table_says(row: str) -> None:
    report, filled, tidied = ROWS[row]
    assert _written(report, "fill_empty") == filled
    assert _written(report, "add") == tidied
    assert _written(report, "replace") == REPLACED.get(row, tidied)


@pytest.mark.parametrize("option", OPTIONS)
def test_a_source_reading_to_more_genres_than_a_field_takes_offers_none(
    option: str,
) -> None:
    """Row 10."""
    assert _written(_ebook(None, *LIST.genres), option) == KEEP


@pytest.mark.parametrize("option", OPTIONS)
def test_two_sources_sharing_no_genre_leave_the_genres_to_the_owner(
    option: str,
) -> None:
    """Row 12."""
    report = sourced_genre_report(
        ("hardcover", "hardcover", ("Fantasy Fiction",), ()),
        ("catalogue", "open_library", ("Mystery",), ()),
    )
    assert _written(report, option) == "ambiguous_evidence"


def test_a_name_the_list_does_not_know_stays_where_it_is() -> None:
    assert tidy_genres(("Zorblax", "Fiction", "Zorblax"), ("Horror",), LIST) == (
        "Zorblax",
        "Zorblax",
        "Horror",
    )


def test_a_name_is_renamed_in_its_place_and_nothing_is_reordered() -> None:
    assert tidy_genres(
        ("Thriller", "Fantasy Fiction", "Romantasy"), ("Mystery", "Fantasy"), LIST
    ) == ("Thriller", "Fantasy", "Romance", "Mystery")


def test_an_empty_result_keeps_the_present_names() -> None:
    assert tidy_genres(("Fiction", "Audiobook"), (), LIST) == ("Fiction", "Audiobook")


def test_tidy_leaves_the_bound_to_its_caller() -> None:
    """More than a field takes is returned whole; the preview refuses it."""
    present = LIST.genres[:MOST_HELD_GENRES]
    assert len(tidy_genres(present, ("Zorblax",), LIST)) == MOST_HELD_GENRES + 1


@pytest.mark.parametrize("stored", ("Science  Fiction", "science fiction", "SCI-FI"))
def test_a_genre_stored_in_another_spelling_of_its_name_keeps_it(stored: str) -> None:
    """Only spacing or letter case differs, so nothing is written to respell
    it; a name with another key is renamed."""
    renamed = stored == "SCI-FI"
    assert tidy_genres((stored,), ("Horror",), LIST) == (
        "Science Fiction" if renamed else stored,
        "Horror",
    )


@pytest.mark.parametrize("option", ("add", "replace"))
def test_a_present_genre_in_other_letter_case_is_kept(option: str) -> None:
    """Row 15 for "fantasy": the alternative preserves the target, Tidy keeps
    the stored spelling, and Replace writes the source's spelling."""
    written = _written(_ebook(("fantasy",), "Fantasy Fiction"), option)
    assert written == (KEEP if option == "add" else ("Fantasy",))
