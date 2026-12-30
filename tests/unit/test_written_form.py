"""The one comparison of how a title or a name is written (#2250)."""

import unicodedata

import pytest

from mechanical_librarian.domain.written_form import (
    DecorationFamily,
    edition_named,
    lists_written_alike,
    names_one_person,
    names_written_alike,
    reads_as_series,
    title_decorations,
    title_key,
    titles_written_alike,
)


@pytest.mark.parametrize(
    ("left", "right"),
    (
        ("Example Title", "EXAMPLE TITLE"),
        ("Example  Title", "Example Title"),
        ("Example Caf\u00e9", unicodedata.normalize("NFD", "Example Caf\u00e9")),
        ("Example Caf\u00e9", "Example Cafe"),
        ("Robin\u2019s Example", "Robin's Example"),
        ("\u201cExample\u201d Title", '"Example" Title'),
        ("Example & Title", "Example and Title"),
        ("Example&Title", "Example and Title"),
    ),
    ids=(
        "case",
        "whitespace",
        "nfc",
        "accent",
        "apostrophe",
        "quotes",
        "ampersand",
        "ampersand_unspaced",
    ),
)
def test_titles_written_alike_share_one_key(left, right) -> None:
    assert title_key(left) == title_key(right)


@pytest.mark.parametrize(
    ("left", "right"),
    (
        ("Example Title", "Example Titles"),
        ("Example Title", "Example: Title"),
        ("Example Title", "The Example Title"),
        ("Example Title", "Example Title Two"),
        ("Example \u0394", "Example D"),
    ),
    ids=("plural", "colon", "article", "extra_word", "non_latin"),
)
def test_titles_written_differently_keep_different_keys(left, right) -> None:
    assert title_key(left) != title_key(right)


@pytest.mark.parametrize(
    ("left", "right"),
    (
        ("R. F. Example", "R.F. Example"),
        ("R. F. Example", "R F Example"),
        ("Robin Ex\u00e4mple", "Robin Example"),
        ("Example, Robin", "Robin Example"),
        ("Robin F. Example", "Robin Example"),
        ("Robin Example", "Robin F Example"),
        ("Example, Robin F.", "Robin Example"),
    ),
    ids=(
        "dotted_initials",
        "spaced_initials",
        "accent",
        "comma_inversion",
        "missing_middle_initial",
        "missing_undotted_initial",
        "inverted_missing_initial",
    ),
)
def test_names_written_alike(left, right) -> None:
    assert names_written_alike(left, right)
    assert names_written_alike(right, left)


@pytest.mark.parametrize(
    ("left", "right"),
    (
        ("Robin F. Example", "Robin G. Example"),
        ("Robin F. G. Example", "Robin Example"),
        ("Robin Example", "Robyn Example"),
        ("Robin Example", "Robin Sample"),
        ("R. Example", "R. F. Example"),
    ),
    ids=(
        "two_initials_differ",
        "two_initials_missing",
        "given_differs",
        "family_differs",
        "initial_given_name",
    ),
)
def test_names_written_differently_are_different_people(left, right) -> None:
    assert not names_written_alike(left, right)


@pytest.mark.parametrize(
    ("left", "right"),
    (
        ("Anna Reed", "Anna May Reed"),
        ("Anna Reed", "Anna May Lou Reed"),
        ("Reed, Anna", "Anna May Reed"),
        ("AB Reed", "A. B. Reed"),
        ("ABC Reed", "A.B.C. Reed"),
        ("Anna O'Neill-Reed", "Anna Zo\u00eb O\u2019Neill-Reed"),
        ("Anna Reed", "Anna Reed"),
    ),
    ids=(
        "middle_name",
        "two_middle_names",
        "surname_first",
        "joined_initials",
        "three_initials",
        "hyphen_and_apostrophe",
        "equal",
    ),
)
def test_names_one_person_reads_middle_names_and_joined_initials(left, right) -> None:
    assert names_one_person(left, right)
    assert names_one_person(right, left)


@pytest.mark.parametrize(
    ("left", "right"),
    (
        ("Anna Reed", "Anna and Reed"),
        ("Anna Reed", "Anna May Lou Beth Reed"),
        ("A Reed", "Anna May Reed"),
        ("A Reed", "A May Reed"),
        ("Reed", "Anna Reed"),
        ("Anna Reed", "Anna May Read"),
        ("AL REED", "A L Reed"),
        ("Anna Reed; Tom Reed", "Anna Reed"),
        ("Anna y Tomas Reed", "Anna Reed"),
        ("Anna Reed/Tom Reed", "Anna Reed"),
        ("Tom Reed, Anna Reed", "Anna Reed"),
        ("Anna Black, Tom Reed", "Tom Black"),
        ("Anna + Tom Reed", "Anna Reed"),
        ("Anna Reed (Editor) Reed", "Anna Reed"),
        ("Anna con Tomas Reed", "Anna Reed"),
        ("Anna - Tom Reed", "Anna Reed"),
        ("Анна и Том Рид", "Анна Рид"),
        ("Anna Reed Tom Reed", "Anna Reed"),
        ("Anna Reed-Tom Reed", "Anna Reed"),
        # Capitals after the comma may be a degree or a suffix.
        ("Reed, MD", "M. D. Reed"),
        ("Reed, AB", "A. B. Reed"),
    ),
    ids=(
        "two_people",
        "three_middle_names",
        "initial_for_a_name",
        "initial_only",
        "surname_only",
        "another_surname",
        "all_capitals",
        "semicolon",
        "spanish_and",
        "slash",
        "comma_list",
        "comma_list_of_others",
        "plus",
        "role",
        "italian_with",
        "dash",
        "cyrillic_and",
        "two_names",
        "two_names_hyphen",
        "degree_after_comma",
        "capitals_after_comma",
    ),
)
def test_names_one_person_keeps_other_people_apart(left, right) -> None:
    assert not names_one_person(left, right)
    assert not names_one_person(right, left)


def test_lists_compare_in_order_and_length() -> None:
    assert lists_written_alike(
        ("R. F. Example", "Ada Author"), ("R.F. Example", "ADA AUTHOR")
    )
    assert not lists_written_alike(
        ("Ada Author", "R. F. Example"), ("R.F. Example", "Ada Author")
    )
    assert not lists_written_alike(("Ada Author",), ("Ada Author", "Bea Author"))


def _no_series(_: str) -> bool:
    return False


@pytest.mark.parametrize(
    ("title", "family", "clean", "series"),
    (
        (
            "Saga 05 - Example Title",
            DecorationFamily.ORDER_INVERTED_SERIES_PREFIX,
            "Example Title",
            "Saga",
        ),
        (
            "Saga Book 5 - Example Title",
            DecorationFamily.ORDER_INVERTED_SERIES_PREFIX,
            "Example Title",
            "Saga",
        ),
        (
            "05 - Example Title",
            DecorationFamily.LEADING_SEQUENCE_TOKEN,
            "Example Title",
            None,
        ),
        (
            "Example Title (Saga Book 5)",
            DecorationFamily.PARENTHESIZED_SERIES_NAME,
            "Example Title",
            "Saga",
        ),
        (
            "Example Title: A Novel",
            DecorationFamily.GENERIC_TAIL,
            "Example Title",
            None,
        ),
        (
            "Example Title (Stories)",
            DecorationFamily.GENERIC_TAIL,
            "Example Title",
            None,
        ),
        (
            "Example Title: The brand new epic Saga novel from the international"
            " bestseller",
            DecorationFamily.SALES_BLURB_SEGMENT,
            "Example Title",
            None,
        ),
        (
            "Example Title: Saga Book 5",
            DecorationFamily.SERIES_SEGMENT,
            "Example Title",
            "Saga",
        ),
    ),
)
def test_one_step_decorations_name_their_family(title, family, clean, series) -> None:
    matches = title_decorations(title, _no_series)

    assert [(m.family, m.clean_title, m.series_name) for m in matches] == [
        (family, clean, series)
    ]


def test_a_colon_segment_naming_the_books_series_is_series_text() -> None:
    def names_saga(text: str) -> bool:
        return text in {"The Saga", "Saga"}

    assert [
        (m.family, m.clean_title, m.removed)
        for m in title_decorations("Example Title: The Saga", names_saga)
    ] == [(DecorationFamily.SERIES_SEGMENT, "Example Title", "The Saga")]
    assert title_decorations("Example Title: The Saga", _no_series) == ()


@pytest.mark.parametrize(
    "title",
    (
        "Example Title: A History of Examples",
        "Example Title",
        "1984",
        "2001 - Example Title",
    ),
)
def test_a_real_subtitle_or_plain_title_is_no_decoration(title) -> None:
    assert title_decorations(title, _no_series) == ()


@pytest.mark.parametrize(
    ("text", "named"),
    (
        ("Illustrated Edition", True),
        ("Anniversary Edition", True),
        ("Deluxe", True),
        ("The Omnibus", True),
        ("Abridged", True),
        ("Collector\u2019s Edition", True),
        ("Second Edition", True),
        ("Unabridged", False),
        ("Saga Book 5", False),
    ),
)
def test_the_closed_edition_vocabulary(text, named) -> None:
    assert edition_named(text) is named


def test_a_title_differing_by_one_decoration_is_written_alike() -> None:
    assert titles_written_alike("Example Title", "Example Title (Saga Book 5)")
    assert titles_written_alike("Example Title (Saga Book 5)", "EXAMPLE TITLE")
    assert titles_written_alike("Example & Title", "Example and Title")
    assert not titles_written_alike("Example Title", "Other Title (Saga Book 5)")
    assert not titles_written_alike(
        "Example Title", "Example Title (Illustrated Edition)"
    )
    assert not titles_written_alike("Example Title", "Example Title: A History")


@pytest.mark.parametrize(
    ("segment", "series"),
    (
        ("Saga Book 5", True),
        ("Saga, #2", True),
        ("Book 5", True),
        ("The Sequence", False),
        ("Unabridged", False),
        ("Movie Tie-In", False),
        ("Penguin Classics", False),
    ),
)
def test_a_bracket_reads_as_series_by_label_alone(segment, series) -> None:
    assert reads_as_series(segment, lambda _: False) is series


def test_a_bracket_reads_as_series_when_the_book_names_it() -> None:
    assert reads_as_series("The Sequence", lambda text: text == "The Sequence")


@pytest.mark.parametrize(
    "bracket", ("(Unabridged)", "(Movie Tie-In)", "(Penguin Classics)"), ids=str
)
def test_a_bracket_that_is_not_series_text_names_another_title(bracket) -> None:
    assert not titles_written_alike(f"Example Title {bracket}", "Example Title")


def test_a_bracketed_series_label_is_written_alike() -> None:
    assert titles_written_alike("Example Title (Saga Book 5)", "Example Title")
