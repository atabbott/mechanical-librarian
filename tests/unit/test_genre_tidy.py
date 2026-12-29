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
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.proven_record import FAILED_LOOKUP_STATUSES
from mechanical_librarian.domain.rich_metadata_preview import (
    compile_rich_metadata_preview,
    sourceless_genre_tidy,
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
        ("Fantasy",),
    ),
    "13 no source genre at all": (
        _ebook(("Zorblax", "Romantasy", "Fiction")),
        KEEP,
        ("Zorblax", "Fantasy", "Romance"),
    ),
    "16 no source genre and nothing to tidy": (
        _ebook(("Zorblax", "fantasy")),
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
    # Replace has nothing to put in place of the names, so it leaves them.
    "11 no usable source": KEEP,
    "13 no source genre at all": KEEP,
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


def _with_lookup(kind: ProviderQueryKind, status: ProviderStatus) -> MetadataReport:
    """A book holding Fantasy Fiction, no source genre, and one more lookup."""
    return genre_report(
        current=("Fantasy Fiction",),
        state=TargetFieldState.VALUE,
        genres=(),
        extra=(
            ProviderObservation(
                "second", status, query_kind=kind, authority="open_library"
            ),
        ),
    )


@pytest.mark.parametrize(
    ("kind", "reason"),
    (
        (ProviderQueryKind.WORK, "provider_failure_work"),
        (ProviderQueryKind.ISBN, "provider_failure_isbn"),
    ),
)
def test_a_tidy_with_no_source_waits_while_a_lookup_failed(
    kind: ProviderQueryKind, reason: str
) -> None:
    """The source that did not answer may still give a genre."""
    assert _written(_with_lookup(kind, ProviderStatus.UNAVAILABLE), "add") == reason
    assert _written(_with_lookup(kind, ProviderStatus.NO_MATCH), "add") == ("Fantasy",)


@pytest.mark.parametrize(
    "status",
    sorted(
        FAILED_LOOKUP_STATUSES - {ProviderStatus.CANDIDATE_LIMIT_EXCEEDED},
        key=lambda status: status.value,
    ),
)
def test_every_failed_lookup_holds_a_tidy_with_no_source(
    status: ProviderStatus,
) -> None:
    report = _with_lookup(ProviderQueryKind.WORK, status)
    assert _written(report, "add") == "provider_failure_work"
    tidy = sourceless_genre_tidy(report, evaluate_report(report), "add", LIST)
    assert tidy is not None and tidy.waits_for is ProviderQueryKind.WORK


def test_a_source_with_too_many_matches_has_answered() -> None:
    """Every later search meets the same limit, so a wait would never end."""
    limited = _with_lookup(
        ProviderQueryKind.WORK, ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
    )
    assert _written(limited, "add") == ("Fantasy",)


def test_a_tidy_with_no_source_leaves_sources_that_disagree_to_the_owner() -> None:
    """Two sources sharing no genre offer two lists, so there is a source."""
    report = sourced_genre_report(
        ("hardcover", "hardcover", ("Fantasy Fiction",), ()),
        ("catalogue", "open_library", ("Mystery",), ()),
        current=("Horror Fiction",),
    )
    assert _written(report, "add") == "ambiguous_evidence"
    assert (
        sourceless_genre_tidy(
            report, evaluate_report(report, genre_list=LIST), "add", LIST
        )
        is None
    )


def test_a_recording_nobody_accepted_is_never_tidied() -> None:
    report = audiobook_genre_report(
        ("Audiobook", "Horror Fiction"), (), recording_runtime="100.000"
    )
    assert sourceless_genre_tidy(report, evaluate_report(report), "add", LIST) is None


def test_a_failed_lookup_is_no_reason_where_tidy_changes_nothing() -> None:
    report = genre_report(
        current=("Fantasy",),
        state=TargetFieldState.VALUE,
        genres=(),
        extra=(
            ProviderObservation(
                "second",
                ProviderStatus.UNAVAILABLE,
                query_kind=ProviderQueryKind.WORK,
                authority="open_library",
            ),
        ),
    )
    assert _written(report, "add") == KEEP


def test_a_tidy_with_no_source_is_named_by_its_set_and_its_names() -> None:
    """Another book's names, set or option never derive the same candidate."""
    first, other = _ebook(("Fantasy Fiction",)), _ebook(("Romantasy",))
    sets = {report: evaluate_report(report) for report in (first, other)}
    tidy = sourceless_genre_tidy(first, sets[first], "add", LIST)
    assert tidy is not None and tidy.genres == ("Fantasy",)
    assert tidy == sourceless_genre_tidy(first, sets[first], "add", LIST)
    beside = sourceless_genre_tidy(other, sets[other], "add", LIST)
    assert beside is not None and beside.candidate_id != tidy.candidate_id
    assert sourceless_genre_tidy(first, sets[other], "add", LIST) is None
    for option in ("fill_empty", "replace"):
        assert sourceless_genre_tidy(first, sets[first], option, LIST) is None


def test_an_audiobook_with_no_source_genre_is_tidied() -> None:
    assert _written(
        audiobook_genre_report(("Audiobook", "Horror Fiction"), ()), "add"
    ) == ("Horror",)
    # Only format words are as good as empty, and nothing fills them.
    assert _written(audiobook_genre_report(("Audiobook",), ()), "add") == KEEP
