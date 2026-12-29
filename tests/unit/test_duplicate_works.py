"""Duplicate works: grouping, tiers, keep rules and companion pairs (#1342)."""

from __future__ import annotations

import random
import tracemalloc
import unicodedata
from dataclasses import replace
from typing import Any

import pytest

from mechanical_librarian.domain.duplicate_works import (
    DEFAULT_DUPLICATE_LEVEL,
    PAIRWISE_BUCKET_LIMIT,
    CopyKind,
    DuplicateTier,
    KeepReason,
    WorkCopy,
    compared_candidates,
    find_duplicates,
    group_key,
    language_name,
    with_file_copies,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

EXACT = WorkIdentityLevel.TITLE_AND_CREATOR_EXACT
ANY = WorkIdentityLevel.TITLE_AND_CREATOR


def _copy(
    item: str,
    title: str = "Dune",
    authors: tuple[str, ...] = ("Frank Herbert",),
    kind: CopyKind = CopyKind.EBOOK,
    **facts: Any,
) -> WorkCopy:
    return WorkCopy(
        ("primary", "books", item),
        kind,
        title,
        authors,
        **{"format": "epub" if kind is CopyKind.EBOOK else "m4b", **facts},
    )


def _audio(item: str, **facts: Any) -> WorkCopy:
    return _copy(item, kind=CopyKind.AUDIOBOOK, **facts)


def _items(level: WorkIdentityLevel, *copies: WorkCopy) -> list[list[str]]:
    return [
        [member.identity[2] for member in group.members]
        for group in find_duplicates(copies, level).groups
    ]


def test_the_default_level_is_same_title_and_any_author() -> None:
    assert DEFAULT_DUPLICATE_LEVEL is ANY


def test_two_copies_of_one_work_are_one_group_keyed_by_their_identities() -> None:
    (group,) = find_duplicates((_copy("b"), _copy("a")), ANY).groups
    assert [member.identity[2] for member in group.members] == ["a", "b"]
    assert group.key == group_key(
        (("primary", "books", "b"), ("primary", "books", "a"))
    )
    assert (group.kind, group.tier) == (CopyKind.EBOOK, DuplicateTier.SAME_WORK)


def test_a_nested_author_list_joins_only_at_any_author() -> None:
    copies = (_copy("a"), _copy("b", authors=("Frank Herbert", "Brian Herbert")))
    assert _items(ANY, *copies) == [["a", "b"]]
    assert _items(EXACT, *copies) == []


def test_a_nested_author_list_joins_across_spaced_initials() -> None:
    copies = (
        _copy("a", authors=("J. R. Example", "Zoe")),
        _copy("b", authors=("J.R. Example", "Yan", "Zoe")),
    )
    assert _items(ANY, *copies) == [["a", "b"]]


@pytest.mark.parametrize(
    ("left", "right"),
    (
        pytest.param("Ada’s Journey", "ada's journey", id="curly_and_straight"),
        pytest.param("The Dogs’ Home", "THE DOGS’ HOME", id="unpaired_curly"),
    ),
)
def test_a_title_joins_across_case_and_apostrophe_style(left: str, right: str) -> None:
    assert _items(ANY, _copy("a", title=left), _copy("b", title=right)) == [["a", "b"]]


def test_overlapping_author_lists_never_join() -> None:
    copies = (
        _copy("a", authors=("Frank Herbert", "Brian Herbert")),
        _copy("b", authors=("Frank Herbert", "Kevin Anderson")),
    )
    assert _items(ANY, *copies) == []


def test_a_chain_of_nested_lists_puts_no_copy_in_two_groups() -> None:
    """A(X) and C(Y) each join B(X, Y) but not each other: no merged group,
    and the copies whose exact class repeats still group."""
    copies = (
        _copy("a", authors=("Ada",)),
        _copy("b", authors=("Ada", "Yan")),
        _copy("c", authors=("Yan",)),
    )
    assert _items(ANY, *copies) == []
    assert _items(ANY, *copies, _copy("d", authors=("Ada",))) == [["a", "d"]]


def test_a_decorated_title_joins_its_plain_title_only_at_any_author() -> None:
    copies = (_copy("a", title="Dune (2001)"), _copy("b"))
    assert _items(ANY, *copies) == [["a", "b"]]
    assert _items(EXACT, *copies) == []


def test_a_variant_marked_title_joins_only_byte_for_byte() -> None:
    assert _items(ANY, _copy("a", title="Dune (Abridged)"), _copy("b")) == []
    assert _items(
        ANY, _copy("a", title="Dune (Abridged)"), _copy("b", title="Dune (Abridged)")
    ) == [["a", "b"]]


def test_an_omnibus_beside_one_of_its_volumes_is_not_a_group() -> None:
    assert _items(ANY, _copy("a", title="Dune: The Trilogy"), _copy("b")) == []


def test_a_volume_naming_its_series_position_joins_its_plain_title() -> None:
    """#2545: "Trilogy" and "Books" name the series, not a collection."""
    for decorated in ("Dune (Dune Trilogy, #1)", "Dune (The Books of Dune, #1)"):
        copies = (
            _copy("a", title=decorated),
            _copy("b"),
            _copy("c", title=f"{decorated} (Unabridged)"),
        )
        assert _items(ANY, *copies[:2]) == [["a", "b"]]
        assert _items(ANY, copies[0], copies[2]) == [["a", "c"]]


def test_one_title_stored_in_two_unicode_forms_is_one_group() -> None:
    """#2543: the apostrophe folds after a letter whose marks stand alone."""
    for letter in ("\u00e9", "\u304c", "\u095c"):
        composed = f"Her{letter}\u2019s Journey"
        titles = (
            composed,
            unicodedata.normalize("NFD", composed),
            f"Her{letter}'s Journey",
        )
        copies = tuple(
            _copy(item, title=title) for item, title in zip("abc", titles, strict=True)
        )
        for level in (EXACT, ANY):
            assert _items(level, *copies) == [["a", "b", "c"]]


def test_an_ebook_and_its_audiobook_are_a_pair_never_a_group() -> None:
    finding = find_duplicates((_copy("e"), _audio("r")), ANY)
    assert finding.groups == ()
    (pair,) = finding.pairs
    assert (pair.ebook.identity[2], pair.audiobook.identity[2]) == ("e", "r")


def test_a_pair_joins_a_whole_group_as_one_unit() -> None:
    finding = find_duplicates((_copy("e"), _audio("r1"), _audio("r2")), ANY)
    assert [group.kind for group in finding.groups] == [CopyKind.AUDIOBOOK]
    assert len(finding.pairs) == 1


def test_an_ebook_joined_to_two_audiobook_units_lists_no_pair() -> None:
    finding = find_duplicates(
        (
            _copy("e", authors=("Ada",)),
            _audio("r1", authors=("Ada", "Yan")),
            _audio("r2", authors=("Ada", "Zoe")),
        ),
        ANY,
    )
    assert (finding.groups, finding.pairs) == ((), ())


@pytest.mark.parametrize(
    ("facts", "tier"),
    (
        pytest.param(
            ({"content_digest": "d"}, {"content_digest": "d"}),
            DuplicateTier.SAME_FILE,
            id="same_digest",
        ),
        pytest.param(
            ({"content_digest": "d"}, {}), DuplicateTier.SAME_WORK, id="one_digest"
        ),
        pytest.param(
            ({"isbn": "978-0-306-40615-7"}, {"isbn": "9780306406157"}),
            DuplicateTier.SAME_EDITION,
            id="same_isbn",
        ),
        pytest.param(
            ({"isbn": "0-306-40615-2"}, {"isbn": "9780306406157"}),
            DuplicateTier.SAME_EDITION,
            id="same_isbn_in_ten_and_thirteen",
        ),
        pytest.param(
            ({"isbn": "978 0 306 40615 7"}, {"isbn": "9780306406157"}),
            DuplicateTier.SAME_EDITION,
            id="same_isbn_spaced",
        ),
        pytest.param(
            ({"asin": "b00abc1234"}, {"asin": "B00ABC1234"}),
            DuplicateTier.SAME_EDITION,
            id="same_asin",
        ),
        pytest.param(
            (
                {"publisher": "Ace  Books", "year": "1965"},
                {"publisher": "ace books", "year": "1965"},
            ),
            DuplicateTier.SAME_EDITION,
            id="same_publisher_and_year",
        ),
        pytest.param(
            (
                {"publisher": "Ace", "year": "1965", "language": "English"},
                {"publisher": "Ace", "year": "1965", "language": "French"},
            ),
            DuplicateTier.SAME_WORK,
            id="publisher_and_year_in_two_languages",
        ),
        pytest.param(
            ({"publisher": "Ace", "year": "1965"}, {"publisher": "Ace"}),
            DuplicateTier.SAME_WORK,
            id="one_year_unstated",
        ),
        pytest.param(
            ({"isbn": "9780306406157"}, {"isbn": "9780441013593"}),
            DuplicateTier.SAME_WORK,
            id="two_isbns",
        ),
        # A current value that is not an ISBN or ASIN names no edition (#2429).
        pytest.param(
            ({"isbn": "12345"}, {"isbn": "12345"}),
            DuplicateTier.SAME_WORK,
            id="same_malformed_isbn",
        ),
        pytest.param(
            ({"isbn": "1234567890128"}, {"isbn": "1234567890128"}),
            DuplicateTier.SAME_WORK,
            id="same_ean",
        ),
        pytest.param(
            ({"asin": "B00-BAD"}, {"asin": "B00-BAD"}),
            DuplicateTier.SAME_WORK,
            id="same_malformed_asin",
        ),
    ),
)
def test_tiers_say_how_alike_the_copies_are(
    facts: tuple[dict[str, Any], dict[str, Any]], tier: DuplicateTier
) -> None:
    (group,) = find_duplicates(
        (_copy("a", **facts[0]), _copy("b", **facts[1])), ANY
    ).groups
    assert group.tier is tier


def _decision(*copies: WorkCopy) -> tuple[str | None, KeepReason, str | None]:
    (group,) = find_duplicates(copies, ANY).groups
    return (
        None if group.recommended is None else group.recommended.identity[2],
        group.reason,
        group.format_reason,
    )


def test_identical_files_keep_the_copy_the_service_added_first() -> None:
    digest: dict[str, Any] = {"content_digest": "d"}
    assert _decision(
        _copy("a", added_at=20, **digest), _copy("b", added_at=10, **digest)
    ) == ("b", KeepReason.ADDED_FIRST, None)


@pytest.mark.parametrize(
    "added",
    (
        pytest.param((10, None), id="one_unstated"),
        pytest.param((10, 10), id="tied"),
    ),
)
def test_identical_files_without_one_first_recommend_none(
    added: tuple[int | None, int | None],
) -> None:
    digest: dict[str, Any] = {"content_digest": "d"}
    assert _decision(
        _copy("a", added_at=added[0], **digest), _copy("b", added_at=added[1], **digest)
    ) == (None, KeepReason.IDENTICAL_NONE, None)


def test_a_translation_pair_recommends_none() -> None:
    assert _decision(
        _copy("a", language="English", isbn="9780441013593"),
        _copy("b", language="French"),
    ) == (None, KeepReason.LANGUAGES, None)


def test_a_copy_not_read_recommends_none() -> None:
    assert _decision(
        _copy("a", isbn="9780441013593", publisher="Ace", year="1990"),
        _copy("b", format="azw3", size=9_000_000, read=False),
    ) == (None, KeepReason.UNREAD, None)


def test_a_copy_not_read_is_said_before_two_languages() -> None:
    assert _decision(
        _copy("a", language="English"),
        _copy("b", language="French"),
        _copy("c", read=False),
    ) == (None, KeepReason.UNREAD, None)


def test_identical_files_are_never_unread() -> None:
    # A same-file group has a digest on every copy, so each was read.
    digest: dict[str, Any] = {"content_digest": "d"}
    assert (
        _decision(_copy("a", added_at=20, **digest), _copy("b", added_at=10, **digest))[
            1
        ]
        is KeepReason.ADDED_FIRST
    )


def test_a_pair_names_a_read_copy_of_a_group_with_none_recommended() -> None:
    finding = find_duplicates(
        (
            _copy("a", format="azw3", read=False),
            _copy("b"),
            _audio("c"),
        ),
        ANY,
    )
    (pair,) = finding.pairs
    assert (pair.ebook.identity[2], pair.ebook.format) == ("b", "epub")


def test_a_pair_names_the_first_copy_of_a_group_never_read() -> None:
    finding = find_duplicates(
        (_copy("a", format="azw3", read=False), _copy("b", read=False), _audio("c")),
        ANY,
    )
    (pair,) = finding.pairs
    assert (pair.ebook.identity[2], pair.ebook.format) == ("a", "azw3")


def test_the_earliest_of_three_identical_files_decides_when_later_ones_tie() -> None:
    digest: dict[str, Any] = {"content_digest": "d"}
    assert _decision(
        _copy("a", added_at=20, **digest),
        _copy("b", added_at=10, **digest),
        _copy("c", added_at=20, **digest),
    ) == ("b", KeepReason.ADDED_FIRST, None)


@pytest.mark.parametrize(
    "languages",
    (
        pytest.param(("en", "en-US"), id="tag_and_regional_tag"),
        pytest.param(("en", "EN-us"), id="any_case"),
        pytest.param(("eng", "English"), id="three_letter_code_and_name"),
        pytest.param(("en", "en_US"), id="underscored_tag"),
        pytest.param(("en", "und"), id="undetermined_states_none"),
        pytest.param(("en", "und_Latn"), id="underscored_undetermined"),
    ),
)
def test_one_language_written_two_ways_is_not_a_translation(
    languages: tuple[str, str],
) -> None:
    assert _decision(
        _copy("a", language=languages[0], isbn="9780441013593"),
        _copy("b", language=languages[1]),
    ) == ("a", KeepReason.FULLEST_EDITION, None)


def test_the_comparison_names_a_known_language_and_keeps_any_other() -> None:
    assert [
        language_name(value)
        for value in ("en-US", "EN-us", "eng", "en_US", "Klingon", "Dothraki", None)
    ] == ["English"] * 4 + ["Klingon", "Dothraki", None]


def test_the_fullest_edition_details_decide_first() -> None:
    assert _decision(
        _copy("a", publisher="Ace", year="1965", size=1),
        _copy("b", asin="B00ABC", size=9),
    ) == ("a", KeepReason.FULLEST_EDITION, None)


@pytest.mark.parametrize(
    ("other", "preferred", "winner"),
    (
        pytest.param(
            _audio("a", format="mp3", running_seconds=36_000),
            _audio("b", format="m4b", running_seconds=3_600),
            "M4B",
            id="m4b_over_mp3",
        ),
        pytest.param(
            _audio("a", format="flac"),
            _audio("b", format="mp3"),
            "MP3",
            id="mp3_over_other_audio",
        ),
        pytest.param(
            _copy("a", format="azw3"), _copy("b"), "EPUB", id="epub_over_other_ebook"
        ),
    ),
)
def test_the_preferred_format_decides_among_equal_details(
    other: WorkCopy, preferred: WorkCopy, winner: str
) -> None:
    assert _decision(other, preferred) == ("b", KeepReason.FORMAT, winner)


def test_an_abridged_recording_loses_to_the_longer_one() -> None:
    assert _decision(
        _audio("a", running_seconds=9 * 3600, size=900),
        _audio("b", running_seconds=21 * 3600, size=100),
    ) == ("b", KeepReason.LONGER, None)


def test_running_time_counts_whole_minutes_then_the_larger_file_decides() -> None:
    assert _decision(
        _audio("a", running_seconds=3_600, size=100),
        _audio("b", running_seconds=3_659, size=50),
    ) == ("a", KeepReason.LARGER, None)


def test_the_larger_ebook_decides_last() -> None:
    assert _decision(_copy("a", size=10), _copy("b", size=11)) == (
        "b",
        KeepReason.LARGER,
        None,
    )


@pytest.mark.parametrize(
    "sizes",
    (
        pytest.param((10, 10), id="equal_sizes"),
        pytest.param((10, None), id="one_size_unstated"),
    ),
)
def test_copies_nothing_tells_apart_are_a_tie(
    sizes: tuple[int | None, int | None],
) -> None:
    assert _decision(_copy("a", size=sizes[0]), _copy("b", size=sizes[1])) == (
        None,
        KeepReason.TIE,
        None,
    )


def test_groups_order_by_tier_then_title() -> None:
    finding = find_duplicates(
        (
            _copy("a", title="Alpha"),
            _copy("b", title="Alpha"),
            _copy("c", title="Zulu", content_digest="d"),
            _copy("d", title="Zulu", content_digest="d"),
            _copy("e", title="Beta", isbn="9780441013593"),
            _copy("f", title="Beta", isbn="9780441013593"),
        ),
        ANY,
    )
    assert [group.members[0].title for group in finding.groups] == [
        "Zulu",
        "Beta",
        "Alpha",
    ]


def test_groups_order_by_the_title_each_is_listed_under() -> None:
    finding = find_duplicates(
        (
            _copy("a", title="Dune"),
            _copy("b", title="Dune (2001)"),
            _copy("c", title="Dune & Co"),
            _copy("d", title="Dune & Co"),
        ),
        ANY,
    )
    assert [group.members[0].title for group in finding.groups] == ["Dune", "Dune & Co"]


def test_a_bucket_past_the_bound_joins_only_exact_classes() -> None:
    """Over the bound no pair is compared, so only an exact class groups:
    the nested list that would join below it stays apart."""
    crowd = [
        _copy(f"x{index:03d}", title="Untitled", authors=(f"Author {index}",))
        for index in range(PAIRWISE_BUCKET_LIMIT)
    ]
    copies = (
        *crowd,
        _copy("y1", title="Untitled", authors=("Ada",)),
        _copy("y2", title="untitled", authors=("Ada",)),
        _copy("y3", title="Untitled", authors=("Ada", "Yan")),
    )
    assert _items(ANY, *copies) == [["y1", "y2"]]
    assert _items(ANY, *copies[-3:]) == [["y1", "y2", "y3"]]


def _peak_bytes(count: int) -> int:
    copies = [_copy(f"x{index:04d}", title="Untitled") for index in range(count)]
    find_duplicates(copies, ANY)
    tracemalloc.start()
    try:
        (group,) = find_duplicates(copies, ANY).groups
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(group.members) == count
    return peak


def test_memory_grows_with_the_copies_of_one_work_not_with_their_pairs() -> None:
    """Twice the copies take about twice the memory; every pair of them
    listed would take four times as much (#2811)."""
    assert _peak_bytes(1_000) < 3 * _peak_bytes(500)


@pytest.mark.parametrize("beyond", (0, 1))
def test_a_crowded_title_gives_the_same_works_as_one_under_the_bound(
    beyond: int,
) -> None:
    """Ebooks and audiobooks of one work, some also under a decorated title, a
    copy without an author, and a companion pair of single copies (#2811)."""
    ebooks = [
        _copy(f"e{index:03d}", title="Dune" if index % 2 else "dune")
        for index in range(PAIRWISE_BUCKET_LIMIT - 7 + beyond)
    ]
    audio = [_audio(f"r{index}") for index in range(2)]
    single = [
        _copy("se", authors=("Yan",)),
        _audio("sr", authors=("Yan",)),
    ]
    nobody = _copy("n", authors=())
    # In the crowded bucket, and in one of its own title with a third copy.
    decorated = _copy("d", title="Dune (2001)")
    other = _copy("o", title="Dune (2001)")
    finding = find_duplicates(
        (*ebooks, *audio, *single, nobody, decorated, other), EXACT
    )
    assert sorted(
        (group.kind, [member.identity[2] for member in group.members])
        for group in finding.groups
    ) == [
        (CopyKind.AUDIOBOOK, ["r0", "r1"]),
        (CopyKind.EBOOK, ["d", "o"]),
        (CopyKind.EBOOK, sorted(copy.identity[2] for copy in ebooks)),
    ]
    assert [(pair.ebook.authors, pair.audiobook.authors) for pair in finding.pairs] == [
        (("Frank Herbert",), ("Frank Herbert",)),
        (("Yan",), ("Yan",)),
    ]


def test_only_titles_sharing_a_bucket_are_candidates() -> None:
    assert compared_candidates(
        (("a", "Dune"), ("b", "Dune (2001)"), ("c", "Emma"))
    ) == {"a", "b"}


def test_a_repeated_identity_is_refused() -> None:
    with pytest.raises(ValueError, match="repeat"):
        find_duplicates((_copy("a"), _copy("a")), ANY)


def test_identifier_level_is_refused() -> None:
    with pytest.raises(ValueError, match="level"):
        find_duplicates((), WorkIdentityLevel.IDENTIFIER)


@pytest.mark.parametrize(
    "facts",
    (
        pytest.param({"size": -1}, id="negative_size"),
        pytest.param({"added_at": True}, id="boolean_added_time"),
        pytest.param({"language": 1}, id="numeric_language"),
    ),
)
def test_a_copy_with_facts_of_another_shape_is_refused(
    facts: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="work copy"):
        replace(_copy("a"), **facts)  # type: ignore[arg-type]


@pytest.mark.parametrize("seed", range(20))
def test_seeded_libraries_never_put_a_copy_in_two_groups(seed: int) -> None:
    """Over random libraries, groups are disjoint, every two members join,
    and the answer does not depend on the order the copies come in."""
    generator = random.Random(seed)
    titles = ("Dune", "Dune (2001)", "Dune: The Trilogy", "Emma", "Emma (Abridged)")
    names = ("Ada", "Yan", "Zoe", "A. Ada")
    copies = [
        _copy(
            f"item-{index}",
            title=generator.choice(titles),
            authors=tuple(generator.sample(names, generator.randint(1, 3))),
            kind=generator.choice(tuple(CopyKind)),
        )
        for index in range(40)
    ]
    for level in (EXACT, ANY):
        finding = find_duplicates(copies, level)
        members = [
            member.identity for group in finding.groups for member in group.members
        ]
        assert len(members) == len(set(members))
        for group in finding.groups:
            assert len({member.kind for member in group.members}) == 1
            for left in group.members:
                for right in group.members:
                    if left is not right:
                        assert find_duplicates((left, right), level).groups
        generator.shuffle(copies)
        assert find_duplicates(copies, level) == finding


# The census's proof of equal bytes (#1344).


def test_census_keys_make_a_same_file_group_as_report_digests_do() -> None:
    copies = (
        _copy("a", read=False, file_key="sha256:x", added_at=1),
        _copy("b", read=False, file_key="sha256:x", added_at=2),
    )
    (group,) = find_duplicates(copies, ANY).groups
    assert (group.tier, group.reason) == (
        DuplicateTier.SAME_FILE,
        KeepReason.ADDED_FIRST,
    )
    # One copy without a key is not proven the same file.
    (group,) = find_duplicates((copies[0], _copy("b", read=False)), ANY).groups
    assert group.tier is DuplicateTier.SAME_WORK


def test_file_copies_join_their_work_s_group_or_make_one_of_its_own() -> None:
    a, b, lone = (
        _copy("a"),
        _copy("b"),
        _copy("c", title="Emma", authors=("Jane Austen",)),
    )
    finding = find_duplicates((a, b, lone), ANY)
    loose = ("", "m", "6c6f6f7365")
    inside = ("", "m", "696e73696465")
    found = with_file_copies(
        finding, {b.identity: (loose,), lone.identity: (inside,)}, (a, b, lone)
    )
    joined, alone = sorted(found.groups, key=lambda group: len(group.members))[::-1]
    assert joined.files == (loose,)
    assert joined.key == group_key([a.identity, b.identity, loose])
    assert (
        alone.members,
        alone.files,
        alone.tier,
        alone.recommended,
        alone.reason,
    ) == (
        (lone,),
        (inside,),
        DuplicateTier.SAME_FILE,
        lone,
        KeepReason.ONLY_ITEM,
    )
    # Same file first, as every other group is ordered.
    assert found.groups[0] is alone


def test_works_proven_to_hold_one_file_are_one_group_whatever_their_titles() -> None:
    """#1344: the census's key joins works the titles keep apart; a group that
    joins such a work with a same-title one is only as alike as all of it."""
    alpha = _copy("a", "Alpha", file_key="sha256:x", added_at=1)
    omega = _copy("b", "Omega, mistagged", file_key="sha256:x", added_at=2)
    (group,) = find_duplicates(
        [alpha, omega], WorkIdentityLevel.TITLE_AND_CREATOR
    ).groups
    assert [m.identity[2] for m in group.members] == ["a", "b"]
    assert (group.tier, group.reason) == (
        DuplicateTier.SAME_FILE,
        KeepReason.ADDED_FIRST,
    )
    other = _copy("c", "Alpha", file_key="sha256:y", read=False)
    (group,) = find_duplicates(
        [alpha, omega, other], WorkIdentityLevel.TITLE_AND_CREATOR
    ).groups
    assert [m.identity[2] for m in group.members] == ["a", "b", "c"]
    # Not every copy holds the one file, and one was never read.
    assert (group.tier, group.reason) == (DuplicateTier.SAME_WORK, KeepReason.UNREAD)
    # An audiobook never joins an ebook, whatever its key.
    audio = _audio("d", title="Delta", file_key="sha256:x")
    groups = find_duplicates([alpha, omega, audio], WorkIdentityLevel.TITLE_AND_CREATOR)
    assert [[m.identity[2] for m in g.members] for g in groups.groups] == [["a", "b"]]
