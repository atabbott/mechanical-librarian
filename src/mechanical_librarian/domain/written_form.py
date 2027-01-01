"""How a title or a name is written, compared once (#2250).

Two values are written alike when they are equal after folding case, Unicode
normalization, whitespace, Latin accents, straight and curly quotes and
apostrophes, and `&` against `and`. A name also folds dotted initials, reads a
personal `Family, Given` name in display order, and may lack one middle
initial. Tokens must match after folding: nothing here is fuzzy.

The title rules, the author rule and the cover title check read this one
comparison. The folds that work matching, provider search and `values_match`
read are deliberately not this one and do not change here.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from mechanical_librarian.domain.field_value_comparison import marketing_copy
from mechanical_librarian.domain.metadata_report import comma_inverted_name
from mechanical_librarian.domain.work_identity import (
    _EDITION,
    WorkTitleTransformationFamily,
    _ampersand_fold,
    _clean,
    _comparison_text,
    _creator_display_pair_possible,
    _initials_fold,
    _latin_combining_marks_fold,
    apply_work_title_transformation,
    direct_work_title_election_matches,
    election_series_prefix,
    series_label_name,
    series_label_segment,
)

# Typographic quotes and their straight forms; a title differing only in these
# says nothing new about the work (#1253).
STRAIGHT_QUOTES: Final = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
    }
)
# ADR-0067's closed generic lexicon: a segment that only says what kind of
# book it is.
GENERIC_SUBTITLES: Final = frozenset({"a novel", "stories"})
# Headings of the EPUB front matter (EPUB Structural Semantics: copyright-page,
# toc, dedication, acknowledgments, epigraph, titlepage). An opening-page
# heading that is one of these names a page, never the book (#2250, rule 1).
FRONT_MATTER_HEADINGS: Final = frozenset(
    {
        "acknowledgements",
        "acknowledgments",
        "contents",
        "copyright",
        "copyright page",
        "dedication",
        "epigraph",
        "table of contents",
        "title page",
    }
)
# The words that name an edition beside ADR-0018's edition label.
_EDITION_WORDS: Final = re.compile(
    r"\b(?:illustrated|anniversary|deluxe|omnibus|abridged|collector['\u2019]?s)\b",
    re.IGNORECASE,
)


def title_key(value: str) -> str:
    """The written-form key of a title: equal keys are titles written alike."""
    text = _ampersand_fold(
        unicodedata.normalize("NFC", value).translate(STRAIGHT_QUOTES)
    )
    folded = _latin_combining_marks_fold(text)
    return _comparison_text(text if folded is None else folded)


def front_matter_heading(value: str) -> bool:
    """Whether a heading only names a front-matter page: "Copyright",
    "Contents.", "TABLE OF CONTENTS". Trailing punctuation is ignored."""
    key = title_key(value)
    while key and unicodedata.category(key[-1]).startswith("P"):
        key = key[:-1].rstrip()
    return key in FRONT_MATTER_HEADINGS


# A heading that opens a section of a book: "Chapter One", "CHAPTER 1",
# "Prologue", "Part I". It is read as one only on the book's own pages (#3076).
_SECTION_HEADING: Final = re.compile(
    r"(?:chapter|part|section|book|volume)\W*(?:[0-9]{1,3}|[ivxl]{1,6}|one|two|three"
    r"|four|five|six|seven|eight|nine|ten)?|prologue|epilogue|introduction|foreword"
    r"|preface|afterword|cover|half title(?: page)?|maps?|begin reading|start"
    r"|(?:about|also by|by|other books by|books by) (?:the )?(?:author|publisher)s?"
    r"|author'?s? note|a note (?:from|to|on) the (?:author|reader|text)"
    r"|(?:[0-9]{1,3}|[ivxl]{1,6}|one)"
)


def page_heading(value: str) -> bool:
    """Whether text the book's own pages show is a page's or a section's
    heading, which names no book (#3076)."""
    key = title_key(value).strip(" .:*-\u2013\u2014")
    return front_matter_heading(value) or _SECTION_HEADING.fullmatch(key) is not None


def name_key(value: str) -> str:
    """The written-form key of one creator name, in display order."""
    return _initials_fold(title_key(comma_inverted_name(value) or value))


def names_written_alike(left: str, right: str) -> bool:
    """Whether two creator names are one person written differently.

    Beside the title folds, dotted initials fold ("R. F." and "R.F."), a
    personal `Family, Given` name reads in display order, and one side may
    lack one single-letter middle initial the other carries, with the given
    and family names equal. Two different initials never match.
    """
    left_key, right_key = name_key(left), name_key(right)
    return left_key == right_key or _creator_display_pair_possible(left_key, right_key)


def lists_written_alike(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    """Whether two ordered creator lists name the same people in order."""
    return len(left) == len(right) and all(
        names_written_alike(a, b) for a, b in zip(left, right, strict=True)
    )


# One person's name: words that each start with a capital, with at most a
# one-word family name before a comma. Anything else may list two people.
_ONE_NAME: Final = re.compile(
    r"(?:[^\W\d_]+, *)?[^\W\d_][\w.'\u2019\-\u2010\u2011]*"
    r"(?: +[^\W\d_][\w.'\u2019\-\u2010\u2011]*)*"
)
_NAME_JOINS: Final = frozenset("and avec con e en et i mit och og und with y".split())


def _joined_initials_parted(value: str) -> str:
    """A name with initials run together parted: "AB Reed" gives "A B Reed".

    Only two or three capitals before a word that is not all capitals are
    initials, so "Al Reed" and "AL REED" are left as they stand.
    """
    words = value.split()
    return " ".join(
        " ".join(word)
        if 2 <= len(word) <= 3
        and word.isalpha()
        and word.isupper()
        and not all(later.isupper() for later in words[index + 1 :])
        else word
        for index, word in enumerate(words)
    )


def names_one_person(left: str, right: str) -> bool:
    """Whether two creator names are one person, when an identifier already
    says their books are one (#2998).

    Wider than `names_written_alike`, which decides what may be written: it
    also reads initials run together ("AB Reed", "A. B. Reed") and one or two
    middle names only one side gives ("Anna Reed", "Anna May Reed"). A middle
    name counts only where each side is one person's name; two credits that
    differ only in their initials' form still name the same people.
    """
    if names_written_alike(left, right):
        return True
    keys = [name_key(_joined_initials_parted(value)) for value in (left, right)]
    if keys[0] == keys[1]:
        return True
    short, long = sorted((key.split() for key in keys), key=len)
    return (
        len(short) == 2
        and 3 <= len(long) <= 4
        and (short[0], short[1]) == (long[0], long[-1])
        and all(len(word) > 1 for word in short)
        and _NAME_JOINS.isdisjoint(long)
        and not {short[0], short[1]} & set(re.findall(r"\w+", " ".join(long[1:-1])))
        and all(
            _ONE_NAME.fullmatch(value.strip())
            and all(word[0].isupper() for word in value.split())
            for value in (left, right)
        )
    )


_NAME_TITLES: Final = frozenset(
    "dr prof professor sir dame mr mrs ms jr sr phd md".split()
)


def names_may_be_one_person(left: str, right: str) -> bool:
    """Whether two names could be one person's, where the books agree already.

    Wider than `names_one_person`: a form of address or "Jr." is ignored, and
    an initial stands for any name it begins ("L. Marsh", "Lena Marsh"). The
    family names must be equal, and "Jr." is never "Sr.". It proves nothing on
    its own; it only keeps a record from being called another book's (#2936).
    """
    if names_one_person(left, right):
        return True
    if {"jr", "sr"} <= {
        part.strip(".,") for name in (left, right) for part in name_key(name).split()
    }:
        return False
    short, long = sorted(
        (
            [
                word
                for part in name_key(_joined_initials_parted(value)).split()
                if (word := part.strip(".,")) and word not in _NAME_TITLES
            ]
            for value in (left, right)
        ),
        key=len,
    )
    return (
        len(short) > 1
        and len(long) - len(short) <= 2
        and _NAME_JOINS.isdisjoint((*short, *long))
        and short[-1] == long[-1]
        and all(
            one == other or min(len(one), len(other)) == 1 and one[0] == other[0]
            for one, other in zip(short[:-1], long, strict=False)
        )
    )


def people_written_alike(
    left: tuple[str, ...],
    right: tuple[str, ...],
    alike: Callable[[str, str], bool] = names_written_alike,
) -> bool:
    """Whether two creator lists name the same people, in any order: every
    name on each side is matched, one to one, by a name written alike on the
    other (#2901)."""
    if len(left) != len(right):
        return False
    matched: dict[int, int] = {}

    def assign(index: int, seen: set[int]) -> bool:
        for other in range(len(right)):
            if other in seen or not alike(left[index], right[other]):
                continue
            seen.add(other)
            if other not in matched or assign(matched[other], seen):
                matched[other] = index
                return True
        return False

    return all(assign(index, set()) for index in range(len(left)))


def written_span(text: str, other: str) -> str | None:
    """The run of words in `text` written alike with `other`, in `text`'s own
    letters: "Example Title" from "Saga 05 - Example Title" for "EXAMPLE
    TITLE". None when no run is."""
    key, words = title_key(other), text.split()
    return next(
        (
            span
            for start in range(len(words))
            for end in range(start + 1, len(words) + 1)
            if title_key(span := _clean(" ".join(words[start:end]))) == key
        ),
        None,
    )


def edition_named(text: str) -> bool:
    """Whether text names an edition: illustrated, anniversary, deluxe,
    omnibus, abridged, collector's, or an edition label. `Unabridged` is not
    one."""
    return _EDITION.search(text) is not None or _EDITION_WORDS.search(text) is not None


class DecorationFamily(StrEnum):
    """What one removed decoration was. Shared names are ADR-0067's families."""

    ORDER_INVERTED_SERIES_PREFIX = (
        WorkTitleTransformationFamily.ORDER_INVERTED_SERIES_PREFIX.value
    )
    LEADING_SEQUENCE_TOKEN = WorkTitleTransformationFamily.LEADING_SEQUENCE_TOKEN.value
    PARENTHESIZED_SERIES_NAME = (
        WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME.value
    )
    PARENTHESIZED_BARE_NUMBER = (
        WorkTitleTransformationFamily.PARENTHESIZED_BARE_NUMBER.value
    )
    SERIES_SEGMENT = "series_segment"
    SALES_BLURB_SEGMENT = "sales_blurb_segment"
    GENERIC_TAIL = "generic_tail"


@dataclass(frozen=True, slots=True)
class TitleDecoration:
    """One decoration removed from a title in one step."""

    family: DecorationFamily
    clean_title: str
    removed: str
    # The series name the removed text carries, when its grammar reads one.
    series_name: str | None


def reads_as_series(segment: str, names_series: Callable[[str], bool]) -> bool:
    """Whether a removed segment reads as series text: a series label such as
    "Saga Book 5", "Saga, #2" or "Book 5", or a name `names_series` reads as
    the book's own series. "Unabridged" or "Penguin Classics" does not."""
    return series_label_segment(segment) or names_series(segment)


def _segment_decoration(
    family: DecorationFamily | None,
    clean_title: str,
    segment: str,
    names_series: Callable[[str], bool],
) -> TitleDecoration | None:
    if title_key(segment) in GENERIC_SUBTITLES:
        return TitleDecoration(
            DecorationFamily.GENERIC_TAIL, clean_title, segment, None
        )
    if series_label_segment(segment):
        name = series_label_name(segment)
        return TitleDecoration(
            family or DecorationFamily.SERIES_SEGMENT,
            clean_title,
            segment,
            name or None,
        )
    if names_series(segment):
        return TitleDecoration(
            family or DecorationFamily.SERIES_SEGMENT, clean_title, segment, segment
        )
    if family is None and marketing_copy(segment):
        return TitleDecoration(
            DecorationFamily.SALES_BLURB_SEGMENT, clean_title, segment, None
        )
    if family is None:
        return None
    return TitleDecoration(family, clean_title, segment, None)


def title_decorations(
    title: str, names_series: Callable[[str], bool]
) -> tuple[TitleDecoration, ...]:
    """Every one-step decoration of a title, one for each clean title.

    Series text before the title ("Saga 05 - Example Title", "05 - Example
    Title"), series text after it (a parenthesized name or position, or a
    colon segment that is a series label or a name `names_series` reads as
    the book's series), a sales blurb after a colon, or a generic tail.
    A colon segment that is none of these is a subtitle, not decoration.
    """
    found: list[TitleDecoration] = []
    leading = apply_work_title_transformation(
        WorkTitleTransformationFamily.LEADING_SEQUENCE_TOKEN, title, ()
    )
    if leading != title:
        found.append(
            TitleDecoration(
                DecorationFamily.LEADING_SEQUENCE_TOKEN,
                leading,
                _clean(title[: len(title) - len(leading)]),
                None,
            )
        )
    prefix = election_series_prefix(title)
    if prefix is not None:
        series, clean_title = prefix
        found.append(
            TitleDecoration(
                DecorationFamily.ORDER_INVERTED_SERIES_PREFIX,
                clean_title,
                _clean(title[: len(title) - len(clean_title)]),
                series,
            )
        )
    for match in direct_work_title_election_matches(title, ()):
        if match.preserved_component is None or match.family.value not in {
            DecorationFamily.PARENTHESIZED_SERIES_NAME,
            DecorationFamily.PARENTHESIZED_BARE_NUMBER,
        }:
            continue
        decoration = _segment_decoration(
            DecorationFamily(match.family.value),
            match.clean_title,
            match.preserved_component,
            names_series,
        )
        if decoration is not None:
            found.append(decoration)
    if title.count(":") == 1:
        head, segment = (_clean(part) for part in title.split(":", 1))
        decoration = (
            _segment_decoration(None, head, segment, names_series)
            if head and segment
            else None
        )
        if decoration is not None:
            found.append(decoration)
    unique: dict[str, TitleDecoration] = {}
    for decoration in found:
        unique.setdefault(decoration.clean_title, decoration)
    return tuple(unique.values())


def _no_series(_: str) -> bool:
    return False


def titles_written_alike(left: str, right: str) -> bool:
    """Whether two titles name one work as written: equal keys, or equal once
    one side loses one decoration that names no edition; a bracket counts
    only when it reads as a series label."""
    left_key, right_key = title_key(left), title_key(right)
    return left_key == right_key or any(
        title_key(decoration.clean_title) == other
        and not edition_named(decoration.removed)
        and (
            decoration.family is not DecorationFamily.PARENTHESIZED_SERIES_NAME
            or reads_as_series(decoration.removed, _no_series)
        )
        for value, other in ((left, right_key), (right, left_key))
        for decoration in title_decorations(value, _no_series)
    )


__all__ = [
    "FRONT_MATTER_HEADINGS",
    "GENERIC_SUBTITLES",
    "STRAIGHT_QUOTES",
    "DecorationFamily",
    "TitleDecoration",
    "edition_named",
    "front_matter_heading",
    "lists_written_alike",
    "name_key",
    "names_one_person",
    "names_written_alike",
    "page_heading",
    "people_written_alike",
    "reads_as_series",
    "title_decorations",
    "title_key",
    "titles_written_alike",
    "written_span",
]
