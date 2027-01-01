"""The owner's changes folded onto the starter genre list (ADR-0118, #1347)."""

from __future__ import annotations

from types import MappingProxyType

import pytest

from mechanical_librarian.domain.genre_list import (
    MOST_OWNER_ROWS,
    UNKNOWN,
    EffectiveGenreList,
    GenreListChange,
    GenreListError,
    GenreMeaning,
    apply_genre_list_changes,
    changed_genre_list,
    genre_id_for_owner,
    genre_id_for_starter,
    genre_name_key,
    refuse_genre_list_change,
    starter_effective_list,
    starter_genre_list,
)

HORROR = genre_id_for_starter("Horror")
ROMANCE = genre_id_for_starter("Romance")
FANTASY = genre_id_for_starter("Fantasy")
HORROR_NAME = "Horror"


def _name(kind: str, name: str, *genres: str) -> GenreListChange:
    return GenreListChange(
        kind, name, genre_name_key(name), None, tuple(genres) if genres else None
    )


def _genre(kind: str, genre_id: str, name: str | None = None) -> GenreListChange:
    return GenreListChange(
        kind, name, None if name is None else genre_name_key(name), genre_id
    )


def test_the_starter_list_reads_as_the_shipped_one() -> None:
    effective = starter_effective_list()

    assert starter_genre_list() is effective.reader
    assert 0 == effective.owner_rows
    assert all(row.state == "starter" for row in effective.genres)
    assert effective.names[genre_name_key("Audiobooks")].meaning == GenreMeaning(
        reason="format"
    )
    assert effective.names[genre_name_key("Romantasy")].meaning == GenreMeaning(
        (ROMANCE, FANTASY)
    )


def test_ids_carry_no_text_and_are_stable() -> None:
    assert genre_id_for_starter("Horror") == genre_id_for_starter("Horror")
    assert genre_id_for_owner("Books", 3) != genre_id_for_owner("Books", 4)
    renamed = apply_genre_list_changes([_genre("rename_genre", HORROR, "Scary")])

    assert HORROR == next(row.id for row in renamed.genres if row.name == "Scary")


def test_a_rename_keeps_every_name_and_the_former_name() -> None:
    effective = apply_genre_list_changes([_genre("rename_genre", HORROR, "Scary")])

    assert ("Scary",) == effective.reader.read("Ghost Stories")
    assert ("Scary",) == effective.reader.read("Horror")
    assert ("Scary",) == effective.reader.read("scary")
    assert "Horror" not in effective.reader.genres
    assert 1 == effective.owner_rows


def test_a_genre_renamed_twice_keeps_both_former_names() -> None:
    added = genre_id_for_owner("Books", 1)
    effective = apply_genre_list_changes(
        [
            _genre("add_genre", added, "Spooky"),
            _genre("rename_genre", added, "Eerie"),
            _genre("rename_genre", added, "Uncanny"),
            _genre("rename_genre", HORROR, "Scary"),
            _genre("rename_genre", HORROR, "Frightening"),
        ]
    )

    for name in ("Spooky", "Eerie", "Uncanny"):
        assert ("Uncanny",) == effective.reader.read(name)
    for name in ("Horror", "Scary", "Frightening", "Ghost Stories"):
        assert ("Frightening",) == effective.reader.read(name)
    scary = effective.names[genre_name_key("Scary")]
    assert (None, True) == (scary.starter, scary.mine)
    # The added genre, the renamed one and the three former names of the owner's.
    assert 5 == effective.owner_rows


def test_an_answer_for_a_former_name_wins_and_undo_takes_it_back() -> None:
    renames = [
        _genre("rename_genre", HORROR, "Scary"),
        _genre("rename_genre", HORROR, "Frightening"),
    ]
    mapped = apply_genre_list_changes([*renames, _name("map_name", "Scary", FANTASY)])
    assert ("Fantasy",) == mapped.reader.read("Scary")
    left = apply_genre_list_changes([*renames, _name("leave_out", "Scary")])
    assert () == left.reader.read("Scary")
    undone = apply_genre_list_changes([*renames, _name("undo_name", "Scary")])
    assert None is undone.reader.read("Scary")
    # An answer given before the genre took the name does not outlive it.
    before = apply_genre_list_changes([_name("map_name", "Scary", FANTASY), *renames])
    assert ("Frightening",) == before.reader.read("Scary")


def test_a_former_name_goes_with_its_genre_and_to_the_genre_that_takes_it() -> None:
    renames = [
        _genre("rename_genre", HORROR, "Scary"),
        _genre("rename_genre", HORROR, "Frightening"),
    ]
    assert apply_genre_list_changes([*renames, _genre("undo_genre", HORROR)]) == (
        starter_effective_list()
    )
    removed = apply_genre_list_changes([*renames, _genre("remove_genre", HORROR)])
    assert None is removed.reader.read("Scary")
    assert genre_name_key("Scary") not in removed.names
    taken = apply_genre_list_changes(
        [
            *renames,
            _genre("rename_genre", ROMANCE, "Scary"),
            _genre("rename_genre", ROMANCE, "Love"),
        ]
    )
    assert ("Love",) == taken.reader.read("Scary")
    assert ("Frightening",) == taken.reader.read("Horror")
    # Renamed back, a genre keeps the names it had between.
    back = apply_genre_list_changes([*renames, _genre("rename_genre", HORROR, "Scary")])
    assert ("Scary",) == back.reader.read("Frightening")


def test_a_removal_leaves_only_names_unknown_and_two_genre_names_keep_the_other() -> (
    None
):
    effective = apply_genre_list_changes([_genre("remove_genre", ROMANCE)])

    assert None is effective.reader.read("Love Stories")
    assert None is effective.reader.read("Romance")
    assert ("Fantasy",) == effective.reader.read("Romantasy")
    assert "removed" == effective.genre(ROMANCE).state  # type: ignore[union-attr]
    assert UNKNOWN == effective.names[genre_name_key("Love Stories")].meaning


def test_undo_restores_a_genre_and_a_name() -> None:
    effective = apply_genre_list_changes(
        [
            _genre("remove_genre", ROMANCE),
            _name("map_name", "Love Stories", HORROR),
            _genre("undo_genre", ROMANCE),
            _name("undo_name", "Love Stories"),
        ]
    )

    assert effective.reader == starter_genre_list()
    assert 0 == effective.owner_rows


def test_undo_returns_a_name_the_starter_does_not_hold_to_unknown() -> None:
    effective = apply_genre_list_changes(
        [_name("map_name", "Werewolves", HORROR), _name("undo_name", "Werewolves")]
    )

    assert None is effective.reader.read("Werewolves")
    assert genre_name_key("Werewolves") not in effective.names


def test_the_owner_maps_leaves_out_and_makes_names_unknown() -> None:
    effective = apply_genre_list_changes(
        [
            _name("map_name", "Werewolves", HORROR, FANTASY),
            _name("leave_out", "Fantasy Fiction"),
            _name("make_unknown", "Audiobooks"),
        ]
    )

    assert ("Fantasy", "Horror") == effective.reader.read("werewolves")
    assert () == effective.reader.read("Fantasy Fiction")
    assert None is effective.reader.read("Audiobooks")
    row = effective.names[genre_name_key("Fantasy Fiction")]
    assert (GenreMeaning(reason="yours"), GenreMeaning((FANTASY,)), True) == (
        row.meaning,
        row.starter,
        row.mine,
    )
    assert 3 == effective.owner_rows


@pytest.mark.parametrize("kind", ["add_genre", "rename_genre"])
def test_adding_or_renaming_to_a_known_name_moves_it(kind: str) -> None:
    genre = genre_id_for_owner("Books", 1) if kind == "add_genre" else HORROR
    effective = apply_genre_list_changes([_genre(kind, genre, "Ghost Stories")])

    assert ("Ghost Stories",) == effective.reader.read("ghost stories")
    assert (genre,) == effective.names[genre_name_key("Ghost Stories")].meaning.genres


def test_a_genre_s_own_name_means_itself_and_an_added_genre_comes_last() -> None:
    added = genre_id_for_owner("Books", 1)
    effective = apply_genre_list_changes([_genre("add_genre", added, "Werewolves")])

    assert all(
        effective.reader.read(genre) == (genre,) for genre in effective.reader.genres
    )
    assert "Werewolves" == effective.reader.genres[-1]
    assert "added" == effective.genres[-1].state
    gone = apply_genre_list_changes(
        [_genre("add_genre", added, "Werewolves"), _genre("remove_genre", added)]
    )
    assert gone.reader == starter_genre_list()


def test_a_removed_genre_left_in_a_meaning_is_caught() -> None:
    effective = apply_genre_list_changes([_genre("remove_genre", ROMANCE)])
    names = dict(effective.names)
    key = genre_name_key("Love Stories")
    names[key] = names[key].__class__(
        "Love Stories", GenreMeaning((ROMANCE,)), None, True
    )

    with pytest.raises(GenreListError):
        EffectiveGenreList(
            effective.reader, effective.genres, MappingProxyType(names), 1
        )


def test_refusals_are_closed_codes() -> None:
    starter = starter_effective_list()

    assert "genre_exists" == refuse_genre_list_change(
        starter, _genre("rename_genre", HORROR, "fantasy")
    )
    assert None is refuse_genre_list_change(
        starter, _genre("rename_genre", HORROR, "HORROR")
    )
    assert "genre_exists" == refuse_genre_list_change(
        starter, _genre("add_genre", genre_id_for_owner("Books", 1), "Horror")
    )
    assert "genre_exists" == refuse_genre_list_change(
        starter, _name("map_name", "Horror", FANTASY)
    )
    assert "invalid" == refuse_genre_list_change(
        starter, _name("undo_name", "Werewolves")
    )
    assert "invalid" == refuse_genre_list_change(starter, _genre("undo_genre", HORROR))
    assert "invalid" == refuse_genre_list_change(
        starter, _genre("remove_genre", "0" * 64)
    )
    removed = apply_genre_list_changes([_genre("remove_genre", HORROR)])
    assert "invalid" == refuse_genre_list_change(
        removed, _genre("remove_genre", HORROR)
    )
    assert "invalid" == refuse_genre_list_change(
        removed, _name("map_name", "Werewolves", HORROR)
    )
    assert None is refuse_genre_list_change(removed, _genre("undo_genre", HORROR))


def test_an_undo_that_would_give_two_genres_one_name_is_refused() -> None:
    prior = [
        _genre("rename_genre", HORROR, "Scary"),
        _genre("add_genre", genre_id_for_owner("Books", 2), "Horror"),
    ]
    effective = apply_genre_list_changes(prior)

    assert "genre_exists" == changed_genre_list(
        effective, prior, _genre("undo_genre", HORROR)
    )


def test_mapping_a_name_already_read_waits_for_the_owner_to_replace_it() -> None:
    """`name_has_meaning` guards a known or left-out name; an unknown one, or
    a confirmed replace, maps at once; a genre's own name stays a genre."""
    starter = starter_effective_list()
    left_out = [_name("leave_out", "Zzqx Unlisted")]
    after_left_out = apply_genre_list_changes(left_out)

    assert starter.reader.read("Romantasy") is not None
    assert () == starter.reader.read("England")
    assert "name_has_meaning" == changed_genre_list(
        starter, (), _name("map_name", "Romantasy", HORROR), replace=False
    )
    assert "name_has_meaning" == changed_genre_list(
        after_left_out,
        left_out,
        _name("map_name", "Zzqx Unlisted", HORROR),
        replace=False,
    )
    assert "name_has_meaning" == changed_genre_list(
        starter, (), _name("map_name", "England", HORROR), replace=False
    )
    assert "genre_exists" == changed_genre_list(
        starter, (), _name("map_name", "Horror", ROMANCE), replace=False
    )
    for effective, prior, name in (
        (starter, (), "Zzqx Unlisted"),
        (starter, (), "Romantasy"),
    ):
        mapped = changed_genre_list(
            effective,
            prior,
            _name("map_name", name, HORROR),
            replace=name == "Romantasy",
        )
        assert isinstance(mapped, EffectiveGenreList)
        assert (HORROR_NAME,) == mapped.reader.read(name)


def test_the_owner_rows_are_bounded() -> None:
    prior = [_name("leave_out", f"Name {index}") for index in range(MOST_OWNER_ROWS)]
    effective = apply_genre_list_changes(prior)

    assert MOST_OWNER_ROWS == effective.owner_rows
    assert "owner_rows_full" == changed_genre_list(
        effective, prior, _name("leave_out", "One more")
    )
    assert isinstance(
        changed_genre_list(effective, prior, _name("undo_name", "Name 1")),
        EffectiveGenreList,
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda: GenreListChange("map_name", "Werewolves", "werewolves", None, None),
        lambda: GenreListChange("map_name", "Werewolves", "wolves", None, (HORROR,)),
        lambda: GenreListChange("leave_out", "Werewolves", "werewolves", HORROR),
        lambda: GenreListChange("remove_genre", "Werewolves", "werewolves", HORROR),
        lambda: GenreListChange("map_name", "W", "w", None, (HORROR, HORROR)),
        lambda: GenreListChange("map_name", "W", "w", None, (HORROR, ROMANCE, FANTASY)),
        lambda: GenreListChange("rename", "W", "w", HORROR),
        lambda: _name("leave_out", "bad\nname"),
        lambda: _name("leave_out", "bad\u202ename"),
        lambda: _name("leave_out", "x" * 513),
    ],
)
def test_a_change_whose_fields_do_not_fit_its_kind_is_refused(change: object) -> None:
    with pytest.raises(GenreListError):
        change()  # type: ignore[operator]
