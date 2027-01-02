"""The form the library already holds stands beside one that says no more.

A source that spells a title or a name with the other apostrophe, or gives
only the year of a date the library holds in full, agrees with the library
(#2638, #2674). A source's description may hold line breaks (#2637).
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from mechanical_librarian.adapters.providers.visible_text import claim_text
from mechanical_librarian.domain.evidence_bounds import EvidenceValueError
from mechanical_librarian.domain.field_value_comparison import values_match
from mechanical_librarian.domain.metadata_report import (
    MAX_DESCRIPTION_CHARACTERS,
    ClaimKind,
    TargetDestination,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalAssessment,
    ProposalValueError,
)
from tests.support.decision_books import Book, Connection, Decided, Record, decide

ISBN = "9781402510311"
ASIN = "B0G8PHTH4X"
# What the audio file states: the recording's identifier and its length.
RECORDING = (("asin", ASIN, None), ("duration", "73260.000", None))


def _audiobook(title: str, source: str) -> Book:
    return Book(
        "audiobook",
        (("title", title), ("authors", ("Ada Marlowe",))),
        RECORDING,
        (
            Connection(
                "audnexus",
                "audnexus",
                (
                    Record(
                        12, source, authors=("Ada Marlowe",), asin=ASIN, minutes=1221
                    ),
                ),
            ),
        ),
    )


def _alternatives(decided: Decided, name: str) -> list[tuple[object, bool]]:
    return [
        (
            alternative.value.value,
            alternative.assessment is ProposalAssessment.PRESERVES_TARGET,
        )
        for result in decided.proposal.results
        if result.destination.value == name
        for alternative in result.alternatives
    ]


@pytest.mark.parametrize("held", ["'", "\u2019"], ids=["straight", "curly"])
@pytest.mark.parametrize("stated", ["'", "\u2019"], ids=["straight", "curly"])
@pytest.mark.parametrize("article", ["The ", ""], ids=["same_words", "bare_form"])
def test_a_title_keeps_its_apostrophe_and_article(
    held: str, stated: str, article: str
) -> None:
    title = f"The Clockmaker{held}s Daughter"
    decided = decide(_audiobook(title, f"{article}Clockmaker{stated}s Daughter"))

    assert not decided.fields["title"].writes
    assert _alternatives(decided, "title") == [(title, True)]


@pytest.mark.parametrize(
    ("held", "stated", "kept"),
    [
        ("An Orchard of Bells (epub)", "Orchard of Bells", "An Orchard of Bells"),
        ("01 - The Salt Roads", "Salt Roads", "The Salt Roads"),
        (
            "A Caf\u00e9 at Low Tide (Harbour Tales Book 1)",
            "Caf\u00e9 at Low Tide",
            "A Caf\u00e9 at Low Tide",
        ),
        (
            "The Clockmaker\u2019s Daughter [9780000000002]",
            "Clockmaker's Daughter",
            "The Clockmaker\u2019s Daughter",
        ),
        # Two articles for the same words name neither.
        ("A Salt Road: The Salt Road", "Salt Road", "Salt Road"),
        # The words have no article of their own here.
        ("The Harbour Tales: Salt Roads", "Salt Roads", "Salt Roads"),
    ],
    ids=["format", "position", "series", "isbn", "two_articles", "other_words"],
)
def test_a_title_keeps_its_article_beside_a_label(
    held: str, stated: str, kept: str
) -> None:
    """The article is the title's, whatever label stands beside it (#2724)."""
    assert _alternatives(decide(_audiobook(held, stated)), "title") == [(kept, False)]


def test_a_series_label_asks_beside_an_article_as_beside_none() -> None:
    """No series is filled, so the label is the owner's to drop (#1252, #2724)."""
    for title in ("An Orchard of Bells", "Orchard of Bells"):
        book = _audiobook(f"{title} (Harbour Tales Book 1)", "Orchard of Bells")
        field = decide(book).fields["title"]

        # Automatic holds back, which Attention lists as a question (#2992).
        assert (field.destination, field.disposition, field.writes) == (
            "automatic",
            "abstention",
            False,
        )


def _ebook(
    current: tuple[tuple[str, object], ...],
    records: tuple[Record, Record],
    *stated: tuple[str, str, str | None],
) -> Book:
    google, open_library = records
    return Book(
        "ebook",
        current,  # type: ignore[arg-type]  # reason: each test names plain values
        (("isbn", ISBN, None), *stated),
        (
            Connection("google_books", "google_books", (google,)),
            Connection("open_library", "open_library", (open_library,)),
        ),
    )


def _credited(*authors: str) -> tuple[Record, Record]:
    return (
        Record(11, "Salt Roads", authors=authors, isbn=ISBN),
        Record(31, "Salt Roads", authors=authors, isbn=ISBN),
    )


def test_an_author_keeps_the_apostrophe_the_library_holds() -> None:
    book = _ebook(
        (("title", "Salt Roads"), ("authors", ("Mary-Anne O\u2019Dell",))),
        _credited("Mary-Anne O'Dell"),
        ("creator", "Mary-Anne O'Dell", "author"),
    )
    decided = decide(book)

    assert not decided.fields["authors"].writes
    assert _alternatives(decided, "authors") == [(("Mary-Anne O\u2019Dell",), True)]


def test_an_author_keeps_its_apostrophe_when_another_is_added() -> None:
    book = _ebook(
        (("title", "Salt Roads"), ("authors", ("Mary-Anne O\u2019Dell",))),
        _credited("Mary-Anne O'Dell", "Ada Marlowe"),
        ("creator", "Mary-Anne O'Dell", "author"),
        ("creator", "Ada Marlowe", "author"),
    )
    written = decide(book).fields["authors"]

    assert written.writes
    assert written.value == ["Mary-Anne O\u2019Dell", "Ada Marlowe"]


def test_another_spelling_is_still_another_name() -> None:
    assert values_match(TargetDestination.TITLE, "Winter\u2019s End", "Winter's End")
    assert values_match(TargetDestination.TITLE, "\u2018Tis Winter", "'Tis Winter")
    assert not values_match(TargetDestination.TITLE, "Winters End", "Winter's End")
    assert not values_match(TargetDestination.AUTHORS, ("ODell",), ("O'Dell",))
    # Only titles and author names were settled.
    assert not values_match(TargetDestination.NARRATORS, ("O\u2019Dell",), ("O'Dell",))


def _dated(
    held: str | None, google: str, open_library: str, file: str = "1997-10-11"
) -> Book:
    current = (("title", "Salt Roads"), ("authors", ("Ada Marlowe",)))
    return _ebook(
        current if held is None else (*current, ("publishedDate", held)),
        (
            Record(11, "Salt Roads", authors=("Ada Marlowe",), isbn=ISBN, date=google),
            Record(
                31,
                "Salt Roads",
                authors=("Ada Marlowe",),
                isbn=ISBN,
                date=open_library,
            ),
        ),
        ("publication_date", file, None),
    )


@pytest.mark.parametrize(
    "held", ["1997-10-11", "1997-10", "1997", "1997-10-11T00:00:00Z"]
)
def test_a_fuller_date_that_agrees_is_kept(held: str) -> None:
    decided = decide(_dated(held, "1997-10-11", "1997"))

    assert not decided.fields["publishedDate"].writes
    assert _alternatives(decided, "publishedDate") == [(held[:10], True)]


def test_a_date_that_was_written_is_kept_by_a_later_plain_year() -> None:
    written = decide(_dated(None, "1997-10-11", "1997-10-11")).fields["publishedDate"]
    assert written.writes and written.value == "1997-10-11"

    later = decide(_dated("1997-10-11", "1997-10-11", "1997"))
    assert not later.fields["publishedDate"].writes


@pytest.mark.parametrize("held", ["1998-10-11", "1998", "1997-10-12", "1997"])
def test_a_date_that_disagrees_or_says_less_is_still_replaced(held: str) -> None:
    written = decide(_dated(held, "1997-10-11", "1997-10-11")).fields["publishedDate"]

    assert written.writes and written.value == "1997-10-11"


@pytest.mark.parametrize(
    ("google", "open_library", "file"),
    [
        ("1997-10-12", "1997-10-12", "1997"),
        ("1997-10-12", "1997", "1997"),
        ("1997", "1997", "1997-10-12"),
        ("1997-11", "1997", "1997"),
    ],
)
def test_a_date_is_not_kept_on_a_source_that_states_another(
    google: str, open_library: str, file: str
) -> None:
    """They share the year alone, which is what they support."""
    decided = decide(_dated("1997-10-11", google, open_library, file))

    assert _alternatives(decided, "publishedDate") == [("1997", False)]


FIRST = "Three sisters keep a ledger of every ship that never came home."
SECOND = "A mapmaker who has never seen the sea is asked to draw its far shore."


def _described(authority: str, text: str) -> Book:
    ebook = authority in {"google_books", "hardcover", "open_library"}
    record = Record(
        11,
        "Salt Roads",
        authors=("Ada Marlowe",),
        description=text,
        isbn=ISBN if ebook else None,
        asin=None if ebook else ASIN,
        minutes=None if ebook else 1221,
    )
    return Book(
        "ebook" if ebook else "audiobook",
        (("title", "Salt Roads"), ("authors", ("Ada Marlowe",))),
        (("isbn", ISBN, None),) if ebook else RECORDING,
        (Connection(authority, authority, (record,)),),
    )


@pytest.mark.parametrize(
    "authority",
    ["google_books", "hardcover", "open_library", "audible_catalog", "audnexus"],
)
@pytest.mark.parametrize(
    "end", ["\n", "\n\n", "\r\n\r\n", " \n \u2028", "\r", "\u2029"], ids=repr
)
def test_a_source_description_keeps_its_line_breaks(authority: str, end: str) -> None:
    written = decide(_described(authority, f"{FIRST}{end}{SECOND}\n")).fields[
        "description"
    ]

    breaks = "\n" * len(end.replace("\r\n", "\n").replace(" ", ""))
    assert written.writes
    assert written.value == f"{FIRST}{breaks}{SECOND}"


@pytest.mark.parametrize(
    "authority",
    ["google_books", "hardcover", "open_library", "audible_catalog", "audnexus"],
)
@pytest.mark.parametrize(
    "word",
    ["The mapmaker\u2019s", "Far \u2014 and", "Caf\u00e9"],
    ids=["curly_quote", "long_dash", "accent"],
)
def test_a_source_description_on_two_lines_may_hold_any_letter(
    authority: str, word: str
) -> None:
    """A line break beside a character outside ASCII is still text (#3091)."""
    text = f"{FIRST}\n\n{word} {SECOND}"
    written = decide(_described(authority, text)).fields["description"]

    assert written.writes
    assert written.value == text


def test_a_library_description_is_kept_beside_the_same_words_on_other_lines() -> None:
    book = _described("google_books", f"{FIRST}\n\n{SECOND}")
    held = (*book.current, ("description", f"{FIRST} {SECOND}"))
    decided = decide(Book(book.media, held, book.stated, book.sources))

    assert not decided.fields["description"].writes


@pytest.mark.parametrize(
    "text",
    [
        "Kept at\n/srv/books/private",
        "password:\nhunter2-hunter2",
        "One\x0btwo",
        "One\x85two",
        "One\n\u202etwo",
        "One\n\u200etwo",
        "Caf\u00e9\n\x0btwo",
        " \n ",
    ],
    ids=[
        "path",
        "credential",
        "vertical_tab",
        "next_line",
        "direction",
        "direction_mark",
        "accent_and_control",
        "blank",
    ],
)
def test_a_line_break_admits_nothing_a_space_would_not(text: str) -> None:
    with pytest.raises(EvidenceValueError):
        claim_text(ClaimKind.DESCRIPTION, text, MAX_DESCRIPTION_CHARACTERS)


@pytest.mark.parametrize("kind", [ClaimKind.TITLE, ClaimKind.PUBLISHER])
def test_only_a_description_holds_line_breaks(kind: ClaimKind) -> None:
    with pytest.raises(EvidenceValueError):
        claim_text(kind, "Salt\nRoads", 512)


def test_a_proposal_holds_line_breaks_only_for_a_description() -> None:
    held = decide(_described("google_books", f"{FIRST}\n{SECOND}"))
    description = next(
        result
        for result in held.proposal.results
        if result.destination is TargetDestination.DESCRIPTION
    )

    with pytest.raises(ProposalValueError):
        replace(description, destination=TargetDestination.PUBLISHER)
