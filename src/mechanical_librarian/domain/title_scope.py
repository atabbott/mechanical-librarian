"""The closed words by which a title or a series name says it is more, or other,
than one plain book: several books in one volume, or a dramatised, adapted or
split edition (ADR-0070, ADR-0119). They only ever leave a field to the owner.
"""

from __future__ import annotations

import re
from typing import Final

from mechanical_librarian.domain.edition_words import DRAMATIZED, edition_kind

# The closed words and book range a title names several books by: an
# omnibus, a bundle or box set, a collection or anthology, a trilogy, "Books
# 1-3". ADR-0096's collection words without "complete", which also reads
# "Complete and Unabridged" and "The Complete Guide".
COLLECTION: Final = re.compile(
    r"\b(?:omnibus|bundle|anthology|books|collection|collected|duology|trilogy"
    r"|quartet|tetralogy|volumes|box(?:ed)?[\t\n\r\f\v -]?sets?)\b"
    r"|[0-9]{1,3}[\t\n\r\f\v ]*[-\u2013\u2014][\t\n\r\f\v ]*[0-9]{1,3}",
    re.IGNORECASE,
)
# The closed words a source says "one volume of several books" by (ADR-0119,
# #3074). A trilogy's or a collection's name is no such word here: "Book Two
# of the Tide Trilogy" is one book.
COUNT: Final = "two|three|four|five|six|seven|eight|nine|ten|[1-9][0-9]?"
BOOK_RANGE: Final = (
    rf"\b(?:books|volumes)\s+(?:one|{COUNT}|[ivx]{{1,4}})"
    rf"\s*(?:[-\u2013\u2014&,]|(?:and|to|through)\b)\s*(?:{COUNT}|[ivx]{{1,4}})\b"
)
ONE_VOLUME_WORDS: Final = (
    r"\bomnibus\b|\b(?:in|into)\s+(?:(?:this\s+)?one|a\s+single)\s+volume\b"
)
SEVERAL_BOOKS_TITLE: Final = re.compile(
    rf"{ONE_VOLUME_WORDS}|{BOOK_RANGE}|\bbox(?:ed)?[ -]?sets?\b"
    r"|\b(?:first|second|last|final)\s+half\s+of\b"
    rf"|\b(?:{COUNT})(?:\s+(?:complete\s+)?(?:books|novels|novellas)\s+in\s+"
    r"|-in-)(?:one|1)\b(?!\s+(?!volume|book|edition|collection|bundle)\w)",
    re.IGNORECASE,
)
# What a series name sets apart as a label: "Tide (Alternate Split)".
_LABEL_PARTS: Final = re.compile(r"[:,;()\[\]]|\s[-\u2013\u2014]\s")
# The closed words that name a dramatised edition anywhere in a series name,
# and those that name an adapted, dramatised or split one as its label.
_DRAMATISED: Final = re.compile(
    r"\bdramati[sz](?:ed|ations?)\b|\bgraphic\s?audio\b", re.IGNORECASE
)
_EDITION_LABEL: Final = re.compile(
    r"\badapt(?:ed|ations?)\b|\bfull[ -]cast\b|\b(?:audio|radio)\s+(?:dramas?|plays?)\b"
    r"|\bsplit(?:[ -](?:editions?|volumes?|versions?)){0,2}\s*$",
    re.IGNORECASE,
)


def names_collection(text: str) -> bool:
    """Whether a title or subtitle names several books."""
    return COLLECTION.search(text) is not None


def says_several_books(title: str) -> bool:
    """Whether a title says the book is several in one volume, by the closed
    words that leave a series to the owner."""
    return names_collection(title) or SEVERAL_BOOKS_TITLE.search(title) is not None


def names_other_edition(name: str) -> bool:
    """Whether a series name says it lists a dramatised, adapted or split
    edition of the books, by closed words alone (ADR-0119, #3074)."""
    return _DRAMATISED.search(name) is not None or any(
        _EDITION_LABEL.search(label) is not None or edition_kind(label) == DRAMATIZED
        for label in _LABEL_PARTS.split(name)[1:]
    )


def same_scope(one: str, other: str) -> bool:
    """Whether two titles agree on being several books, and on being another
    edition."""
    return says_several_books(one) == says_several_books(other) and names_other_edition(
        one
    ) == names_other_edition(other)
