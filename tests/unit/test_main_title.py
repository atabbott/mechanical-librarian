"""When two titles written differently have one main title (#3075).

Every book, series and author here is invented.
"""

from __future__ import annotations

import pytest

from mechanical_librarian.domain.main_title import (
    Memberships,
    main_titles_agree,
    read_title,
)

_TIDE: Memberships = (("Tide Cycle", "2"),)


def _agree(
    book: str,
    record: str,
    *,
    subtitle: str | None = None,
    record_subtitle: str | None = None,
    memberships: Memberships = _TIDE,
    series_names: tuple[str, ...] = (),
    printed: bool = False,
    for_series: bool = False,
) -> bool:
    return main_titles_agree(
        read_title(book, () if subtitle is None else (subtitle,)),
        read_title(record, () if record_subtitle is None else (record_subtitle,)),
        memberships=memberships,
        series_names=series_names,
        book_subtitle_needed=printed,
        for_series=for_series,
    )


_ONE_BOOK = (
    ("The Glass Harbour", "Glass Harbour"),
    ("The Glass Harbour!", "The Glass Harbour"),
    ("The Glass Harbour: A Novel of World War II", "The Glass Harbour"),
    ("The Glass Harbour: 30 Days at Sea", "The Glass Harbour"),
    ("The Glass Harbour (Tide Cycle Book 2)", "The Glass Harbour"),
    ("The Glass Harbour (Tide Cycle Trilogy)", "The Glass Harbour"),
    ("The Glass Harbour (Tide Cycle Trilogy, #2)", "The Glass Harbour"),
    ("The Glass Harbour: Book Two of the Tide Cycle", "The Glass Harbour"),
    ("The Glass Harbour (The Coast Tales Book 7)", "The Glass Harbour"),
    ("The Glass Harbour (Illustrated Edition)", "The Glass Harbour"),
    ("The Glass Harbour (9780306406157)", "The Glass Harbour"),
    ("The Glass Harbour ISBN 9780306406157", "The Glass Harbour"),
    ("The Glass Harbour (Complete and Unabridged)", "The Glass Harbour"),
    ("Tide Cycle 02 - The Glass Harbour", "The Glass Harbour"),
    ("The Glass Harbour: A Novel", "The Glass Harbour (Tide Cycle, #2)"),
    ("The Glass Harbour (Tide Cycle)", "The Glass Harbour: A Story of the Coast"),
    ("The Glass Harbour: A Life", "The Glass Harbour: A Life at Sea"),
    ("Coast Tales: Volume One", "Coast Tales: Volume One"),
    ("The Glass Harbour: Tide Cycle (Tide Cycle Book 2)", "The Glass Harbour: A Life"),
    ("The Glass Harbour: The Complete Guide", "The Glass Harbour"),
    ("The Glass Harbour: The Second Tide Cycle Novel", "The Glass Harbour"),
    ("The Glass Harbour: The Second Book in the Tide Cycle", "The Glass Harbour"),
    ("The Glass Harbour: A Prequel to the Iron Gate", "The Glass Harbour"),
    ("The Glass Harbour (Seven Coves Mysteries Book 1)", "The Glass Harbour"),
    ("The Glass Harbour: A Life, 1850-1900", "The Glass Harbour: A Life"),
)


@pytest.mark.parametrize(("book", "record"), _ONE_BOOK)
def test_text_around_one_main_title_is_set_aside(book: str, record: str) -> None:
    assert _agree(book, record)
    assert _agree(record, book)


_TWO_BOOKS = (
    # Another title, or another article.
    ("The Glass Harbour", "The Iron Gate"),
    ("The Glass Harbour", "The Glass Harbours"),
    ("A Harbour", "The Harbour"),
    # A volume of a book, on one side only.
    ("Coast Tales", "Coast Tales: Volume One"),
    ("Coast Tales", "Coast Tales (Book 2)"),
    ("Coast Tales", "Coast Tales: Part One"),
    ("Coast Tales", "Coast Tales: 2"),
    ("Coast Tales", "Coast Tales: Book 2 of the Coast Tales"),
    ("Coast Tales: Volume One", "Coast Tales: Volume Two"),
    ("Coast Tales", "Coast Tales: Book the Second"),
    ("Coast Tales", "Coast Tales (Book the 2nd)"),
    ("Coast Tales", "Coast Tales: The Second Book"),
    ("Coast Tales", "Coast Tales: Second Volume"),
    ("Coast Tales", "Coast Tales: Season 2"),
    ("Coast Tales", "Coast Tales (The Sequel)"),
    # Another place in the record's series.
    ("The Glass Harbour (Tide Cycle Book 3)", "The Glass Harbour"),
    ("The Glass Harbour: Book Three of the Tide Cycle", "The Glass Harbour"),
    ("The Glass Harbour: The Third Tide Cycle Novel", "The Glass Harbour"),
    ("The Glass Harbour: The Third Book in the Tide Cycle", "The Glass Harbour"),
    # Several books, or several works.
    ("The Glass Harbour", "The Glass Harbour (Tide Cycle Books 1-3)"),
    ("The Glass Harbour", "The Glass Harbour: Tide Cycle 2 & 3"),
    ("The Glass Harbour", "The Glass Harbour: The Complete Collection"),
    ("The Glass Harbour", "The Glass Harbour (Coast Trilogy)"),
    ("The Glass Harbour", "The Glass Harbour: Stories"),
    ("The Glass Harbour", "The Glass Harbour: And Other Stories"),
    ("The Glass Harbour", "The Glass Harbour: Collected Tales"),
    ("The Glass Harbour", "The Glass Harbour: A Short Story"),
    ("The Glass Harbour", "The Glass Harbour (Box Set)"),
    ("The Glass Harbour", "The Glass Harbour: Two Thrillers"),
    ("The Glass Harbour", "The Glass Harbour: Three Cosy Mysteries"),
    ("The Glass Harbour", "The Glass Harbour: Two Classic Romances"),
    ("The Glass Harbour", "The Glass Harbour: The First Two Adventures"),
    ("The Glass Harbour", "The Glass Harbour: A Double Feature"),
    ("The Glass Harbour", "The Glass Harbour: A Duet"),
    ("The Glass Harbour", "The Glass Harbour: 3-in-1"),
    # A piece of the book, or a book about it or made from it.
    ("The Glass Harbour", "The Glass Harbour: Free Preview"),
    ("The Glass Harbour", "The Glass Harbour: Summary and Notes"),
    ("The Glass Harbour", "The Glass Harbour: A Study Guide"),
    ("The Glass Harbour", "The Glass Harbour: The Official Companion"),
    ("The Glass Harbour", "The Glass Harbour: The Graphic Novel"),
    ("The Glass Harbour", "The Glass Harbour (Young Readers Edition)"),
    ("The Glass Harbour", "The Glass Harbour (Abridged)"),
    ("The Glass Harbour", "The Glass Harbour: A New Translation"),
    # Two subtitles or two brackets that name two books.
    ("Tide Cycle: The Salt Road", "Tide Cycle: The Iron Gate"),
    ("Harbour: 30 Days at Sea", "Harbour: The Lost Year"),
    ("Harbour Plays (The Salt Road)", "Harbour Plays (The Iron Gate)"),
    ("Harbour: The Lost Year", "Harbour: The Lost Year 2"),
    ("Harbour: The Lost Year", "Harbour: The Lost Year II"),
    ("Harbour: The Lost Year", "Harbour: The Lost Year Returns"),
    ("Harbour: The Lost Year", "Harbour: The Lost Year, the Second Voyage"),
    # The record is titled as the series.
    ("Tide Cycle: The Salt Road", "Tide Cycle"),
    ("Tide Cycle: The Salt Road (Tide Cycle Book 2)", "Tide Cycle"),
    # One label goes on where the other stops.
    ("The Glass Harbour (Tide Cycle)", "The Glass Harbour (Tide Cycle Omnibus)"),
    # Too many labels to be sure of any.
    ("The Glass Harbour: A: B: C: D: E", "The Glass Harbour"),
)


@pytest.mark.parametrize(("book", "record"), _TWO_BOOKS)
def test_text_that_names_another_book_refuses(book: str, record: str) -> None:
    assert not _agree(book, record)
    assert not _agree(record, book)


def test_a_subtitle_field_is_read_as_text_after_a_colon() -> None:
    assert _agree("Harbour: A Life", "Harbour", record_subtitle="A Life")
    assert _agree("Harbour", "Harbour: A Life", subtitle="A Life", printed=True)
    assert not _agree("Harbour", "Harbour", record_subtitle="A Study Guide")
    assert not _agree(
        "Harbour", "Harbour", subtitle="The Lost Year", record_subtitle="The Return"
    )


def test_a_printed_isbn_never_proves_a_subtitle_only_the_record_gives() -> None:
    """A page may print the ISBN of the author's next book."""
    assert _agree("Harbour", "Harbour: The Lost Year")
    assert not _agree("Harbour", "Harbour: The Lost Year", printed=True)
    assert not _agree("Harbour", "Harbour: 30 Days at Sea", printed=True)
    assert _agree("Harbour: The Lost Year", "Harbour", printed=True)
    assert _agree("Harbour", "Harbour: A Novel (Tide Cycle Book 2)", printed=True)


@pytest.mark.parametrize(
    "text",
    (
        "Harbour (The Return)",
        "Harbour: A Novella",
        "Harbour: A Companion Novel",
        "Harbour: A Tale of Spies",
        "Harbour (Coast Tales Book 3)",
        "Harbour: The Return to the Tide Cycle",
    ),
)
def test_other_text_only_the_record_gives_is_no_proof_beside_a_printed_isbn(
    text: str,
) -> None:
    assert not _agree("Harbour", text, printed=True)
    assert not _agree("Harbour: The Lost Year", f"{text}", printed=True)


@pytest.mark.parametrize(
    "text",
    (
        "Harbour: A Novel",
        "Harbour (Tide Cycle)",
        "Harbour: A Tide Cycle Novel",
        "Harbour: The Second Tide Cycle Novel",
        "Harbour: The Second Book in the Tide Cycle",
        "Harbour (Illustrated Edition)",
        "Harbour (9780306406157)",
        "Harbour: The Number One Bestseller",
    ),
)
def test_text_that_names_no_later_book_proves_beside_a_printed_isbn(text: str) -> None:
    assert _agree("Harbour", text, printed=True)


def test_a_longer_subtitle_beside_a_printed_isbn_may_be_a_later_books() -> None:
    longer = ("Harbour: A Life", "Harbour: A Life at Sea")

    assert _agree(*longer)
    assert not _agree(*longer, printed=True)


def test_a_title_that_is_a_series_some_source_names_needs_its_other_words() -> None:
    names = ("The Coast Mysteries",)

    assert _agree("Coast", "Coast: The Lost Year", memberships=())
    assert not _agree(
        "Coast", "Coast: The Lost Year", memberships=(), series_names=names
    )
    assert _agree("Coast: A Novel", "Coast", memberships=(), series_names=names)


@pytest.mark.parametrize(
    ("book", "fills"),
    (
        ("The Glass Harbour (Tide Cycle Book 2)", True),
        ("The Glass Harbour (The Tide Cycle Mysteries Book 2)", True),
        ("The Glass Harbour (A Tide Cycle Novel)", True),
        ("The Glass Harbour (Illustrated Edition)", True),
        ("The Glass Harbour: A Story of the Coast", True),
        ("The Glass Harbour: A Novel of World War II", True),
        ("The Glass Harbour: The Winter of 1916", True),
        ("The Glass Harbour: Book Seven of the Coast Tales", False),
        ("The Glass Harbour (Coast Tales Book 7)", False),
        ("The Glass Harbour: Coast Tales, Book 7", False),
        ("The Glass Harbour (Coast Mysteries)", False),
        ("Coast Tales 07 - The Glass Harbour", False),
    ),
)
def test_a_title_naming_another_series_leaves_the_series_to_the_owner(
    book: str, fills: bool
) -> None:
    assert _agree(book, "The Glass Harbour")
    assert _agree(book, "The Glass Harbour", for_series=True) is fills
