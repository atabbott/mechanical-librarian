"""The shipped genre list and how a source's genre names are read (#1347)."""

import hashlib

import pytest

from mechanical_librarian.domain.genre_list import (
    GenreListError,
    genre_name_key,
    parse_genre_list,
    starter_genre_list,
)
from mechanical_librarian.domain.starter_genres import (
    STARTER_GENRE_LIST_TEXT,
    STARTER_GENRE_LIST_VERSION,
)

# Each version names one accepted text. Editing a row without a new version
# fails here (ADR-0118, decision 2).
_DIGESTS = {
    "starter-genre-list-v1": (
        "39f8c2c5ee6f051b20c502de014457829c2009b8ec9b0dc44aa33854d2190b53"
    ),
}

_SMALL = """# Fiction
Mystery: Detective
Fantasy:
Romance: Love Stories
Science Fiction: Sci-Fi
# Two genres
Romance + Fantasy: Romantasy
# Left out
-Too broad: Fiction; Science Fiction & Fantasy
"""


def test_the_shipped_text_is_the_accepted_one_for_its_version() -> None:
    digest = hashlib.sha256(STARTER_GENRE_LIST_TEXT.encode("utf-8")).hexdigest()

    assert _DIGESTS[STARTER_GENRE_LIST_VERSION] == digest
    assert 11008 == len(STARTER_GENRE_LIST_TEXT.encode("utf-8"))


def test_the_shipped_list_has_the_accepted_totals() -> None:
    genres = starter_genre_list()
    meanings = list(genres.meanings.values())

    assert 62 == len(genres.genres) == len(set(genres.genres))
    assert 434 == sum(1 for meaning in meanings if meaning) - len(genres.genres)
    assert 20 == sum(1 for meaning in meanings if len(meaning) == 2)
    assert 145 == sum(1 for meaning in meanings if meaning == ())


def test_every_name_a_shipped_row_means_is_a_listed_genre() -> None:
    genres = starter_genre_list()

    assert {genre for meaning in genres.meanings.values() for genre in meaning} == set(
        genres.genres
    )
    assert all(genres.read(genre) == (genre,) for genre in genres.genres), (
        "a genre does not read as itself"
    )


def test_a_name_given_two_meanings_is_refused() -> None:
    with pytest.raises(GenreListError):
        parse_genre_list("# Fiction\nMystery: Mysteries\nCrime: mysteries\n")
    with pytest.raises(GenreListError):
        parse_genre_list("# Fiction\nMystery:\n# Left out\n-Broad: Mystery\n")


def test_a_two_genre_name_must_state_listed_genres() -> None:
    with pytest.raises(GenreListError):
        parse_genre_list("# Fiction\nRomance:\n# Two genres\nRomance + Horror: X\n")


@pytest.mark.parametrize(
    ("one", "other"),
    (
        ("Science Fiction", "science  FICTION"),
        ("Children's", "Childrens"),
        ("Children’s", "Children's"),
        ("Post-Apocalyptic", "Post Apocalyptic"),
        ("Post‐Apocalyptic", "post_apocalyptic"),
        ("Post—Apocalyptic", "Post−Apocalyptic"),
        ("Food & Drink", "Food and Drink"),
        ("Food + Drink", "food and drink"),
        ("Dr. Who", "Dr Who"),
        ("“Quoted”", '"Quoted"'),
        ("Cafe\u0301", "Café"),
    ),
)
def test_the_closed_fold_reads_display_forms_as_one_name(one: str, other: str) -> None:
    assert genre_name_key(one) == genre_name_key(other)


@pytest.mark.parametrize(
    ("one", "other"),
    (
        ("Hörbuch", "Horbuch"),
        ("Mysteries", "Mystery"),
        ("Sci-Fi", "SciFi"),
    ),
)
def test_the_fold_removes_no_diacritic_and_measures_no_distance(
    one: str, other: str
) -> None:
    assert genre_name_key(one) != genre_name_key(other)


def test_only_listed_spellings_are_read() -> None:
    genres = parse_genre_list(_SMALL)

    assert ("Mystery",) == genres.read("Mystery")
    assert None is genres.read("Mysteries")
    assert None is starter_genre_list().read("Horbuch")
    assert () == starter_genre_list().read("Hörbuch")


def test_a_name_that_states_two_genres_means_both_in_list_order() -> None:
    assert ("Fantasy", "Romance") == starter_genre_list().read("Romantasy")
    assert ("Fantasy", "Romance") == parse_genre_list(_SMALL).read("romantasy")


@pytest.mark.parametrize(
    ("value", "genres"),
    (
        ("Fiction / Fantasy / Epic", ("Epic Fantasy",)),
        ("Fiction > Fantasy", ("Fantasy",)),
        ("Fiction:Science Fiction", ("Science Fiction",)),
        ("Fiction | Mystery", ("Mystery",)),
        ("Fiction / Science Fiction & Fantasy", ()),
        ("Fiction / Unheard Of", None),
        ("Unheard Of / Fantasy", ("Fantasy",)),
    ),
)
def test_a_path_means_its_last_part_with_a_genre(
    value: str, genres: tuple[str, ...] | None
) -> None:
    assert genres == starter_genre_list().read(value)


@pytest.mark.parametrize(
    ("value", "genres"),
    (
        ("Fairy Tales, Folk Tales & Myths", ("Folklore & Mythology",)),
        (
            "Space Opera, First Contact, Hard Science Fiction",
            ("Hard Science Fiction", "Science Fiction", "Space Opera"),
        ),
        ("Horror; Fiction", ("Horror",)),
        ("Mystery, Thriller & Suspense", ()),
        ("Space Opera, Unheard Of", None),
        ("Fiction, Literature", ()),
    ),
)
def test_names_run_together_are_read_only_when_every_part_is_known(
    value: str, genres: tuple[str, ...] | None
) -> None:
    assert genres == starter_genre_list().read(value)


def test_more_than_thirty_one_names_run_together_are_unknown() -> None:
    genres = starter_genre_list()

    assert ("Space Opera",) == genres.read(", ".join(("Space Opera",) * 31))
    assert None is genres.read(", ".join(("Space Opera",) * 32))


def test_a_source_s_genres_come_in_list_order_without_unknown_or_left_out() -> None:
    genres = starter_genre_list()

    assert (
        "Adventure",
        "Hard Science Fiction",
        "Science Fiction",
        "Space Opera",
        "Thriller",
    ) == genres.genres_of(
        (
            "Literature & Fiction",
            "Mystery, Thriller & Suspense",
            "Science Fiction & Fantasy",
            "Action & Adventure",
            "Thriller & Suspense",
            "Suspense",
            "Science Fiction",
            "Adventure",
            "Hard Science Fiction",
            "Space Opera",
            "Unheard Of",
        )
    )
    assert () == genres.genres_of(("Fiction", "Unheard Of"))
