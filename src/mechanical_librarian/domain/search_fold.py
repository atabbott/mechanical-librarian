"""One form for text that is searched and for titles that are put in order.

An owner types "Rauber" for "Räuber" and looks for "Łuk" among the Ls. A title
taken from a macOS file name also holds its accents as separate marks, which
look the same and differ as text (#2556). A stored value and a typed search
both take this form, so either may state an accent the other leaves out.
"""

from __future__ import annotations

import unicodedata
from typing import Final

from mechanical_librarian.domain.evidence_bounds import without_spelling_marks
from mechanical_librarian.domain.script_spelling import OPTIONAL_MARKS, PLAIN_LETTERS

# The accents of Latin, Greek and Cyrillic letters. The marks of other scripts
# are elsewhere, and there they make another letter: "ガ" is not "カ".
_ACCENTS: Final = dict.fromkeys((*range(0x0300, 0x0370), *OPTIONAL_MARKS))
_PLAIN_LETTERS: Final = str.maketrans(PLAIN_LETTERS)


def search_fold(value: str) -> str:
    """Fold case, accents and Unicode form; folding again changes nothing.

    Each accented letter reads as its base letter, so "Rauber" finds "Räuber"
    and "Öl" sorts with "Ofen". So do Arabic and Hebrew letters with the marks
    most texts leave out, and the invisible marks spelling uses (#2554).
    """
    plain = without_spelling_marks(value)
    if plain.isascii():
        return plain.casefold()
    bare = unicodedata.normalize("NFD", plain).translate(_ACCENTS).casefold()
    return unicodedata.normalize("NFC", bare.translate(_PLAIN_LETTERS))
