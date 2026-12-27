"""What a value's capital and small letters say of it.

Title-case suggestions, the value flags (#1334) and the choice between two
spellings of one title (#2728) read the same tests.
"""

from __future__ import annotations

import re
import unicodedata

_ROMAN = re.compile(r"(?:X{0,3})(?:IX|IV|V?I{0,3})", re.IGNORECASE)


def cased(character: str) -> bool:
    """Whether a character is a capital, small or title-case letter."""
    return unicodedata.category(character) in {"Lu", "Ll", "Lt"}


def single_case(value: str) -> str | None:
    """Whether every cased letter of a value is upper case, or every one lower.

    Returns "Lu" or "Ll" when at least two letters are cased and all share
    that category, otherwise None.
    """
    categories = [
        unicodedata.category(character) for character in value if cased(character)
    ]
    if len(categories) >= 2:
        for category in ("Lu", "Ll"):
            if all(found == category for found in categories):
                return category
    return None


def roman_numeral(word: str) -> bool:
    """Whether a word is a non-empty Roman numeral, as title case keeps it."""
    return bool(word) and _ROMAN.fullmatch(word) is not None


def title_single_case(title: str) -> str | None:
    """`single_case` of a title whose case says something of it.

    That takes two space-separated words with two or more cased letters, not
    numerals: "SPQR" and "QB VII" are written so.
    """
    words = 0
    for word in title.split(" "):
        letters = "".join(character for character in word if cased(character))
        if len(letters) >= 2 and not roman_numeral(letters):
            words += 1
    return single_case(title) if words >= 2 else None


__all__ = ["cased", "roman_numeral", "single_case", "title_single_case"]
