"""One form for text that is searched, whatever its case or Unicode form.

A title taken from a macOS file name often holds its accents as separate
marks, and a keyboard types them joined, so the two look the same and differ
as text (#2556). A stored value and a typed search both take this form.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

from mechanical_librarian.domain.evidence_bounds import without_spelling_marks

# A dotless i, or an i with its dot stated as a mark of its own.
_TURKISH_I: Final = re.compile("[i\u0131]\u0307*")


def search_fold(value: str) -> str:
    """Fold case and Unicode form; folding a folded value changes nothing.

    Turkish has four letters where Unicode's default case folding expects two,
    so ``İ`` and ``ı`` read as a plain ``i``: ``istanbul`` finds ``İstanbul``
    and ``KIZIL`` finds ``Kızıl``. Every other mark stays, so ``Rauber`` does
    not find ``Räuber``. The invisible marks spelling uses fold away, so a
    title spelled with one is found by its plain spelling (#2554).
    """
    folded = unicodedata.normalize("NFD", without_spelling_marks(value)).casefold()
    return unicodedata.normalize("NFC", _TURKISH_I.sub("i", folded))
