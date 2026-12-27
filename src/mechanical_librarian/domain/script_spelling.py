"""Spellings of one title or name that its own script treats as the same.

An older catalogue writes "Die Raeuber" for "Die Räuber", a Russian one
"Полет" for "Полёт". These forms only decide that two values are one title or
name (ADR-0018, #2790). They are never shown, stored or written.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Final

from mechanical_librarian.domain.evidence_bounds import without_spelling_marks

# A letter and the letters a catalogue without it types in its place. The
# casefold before this one already reads "ß" as "ss".
_SPELLED_OUT: Final = str.maketrans(
    {
        "ä": "ae",
        "ö": "oe",
        "ü": "ue",
        "æ": "ae",
        "œ": "oe",
        "ø": "o",
        "ł": "l",
        "ё": "е",
    }
)
# Letters whose mark Unicode does not split off, and what is typed without it.
PLAIN_LETTERS: Final = {
    "ł": "l",
    "ø": "o",
    "đ": "d",
    "ı": "i",
    "ħ": "h",
    "ŧ": "t",
    "ß": "ss",
    "ẞ": "ss",
    "æ": "ae",
    "œ": "oe",
}
# Arabic vowel marks and the tatweel, and Hebrew points and cantillation: a
# text is usually written without them. The Hebrew punctuation between the
# points (maqaf, paseq, sof pasuq, nun hafukha) stays.
OPTIONAL_MARKS: Final = dict.fromkeys(
    (
        0x0640,
        *range(0x064B, 0x0653),
        0x0670,
        *(
            point
            for point in range(0x0591, 0x05C8)
            if unicodedata.category(chr(point)) == "Mn"
        ),
    )
)
# Full-width ASCII, half-width katakana and its marks, and the wide space.
_WIDTH_FORMS: Final = re.compile(r"[\uff01-\uff5e\uff61-\uff9f\u3000]+")


def _pair(opening: str, closing: str) -> re.Pattern[str]:
    # French sets a space inside its marks.
    return re.compile(f"{opening}\\s*([^{opening}{closing}]*?)\\s*{closing}")


# One pair of quotation marks per style, and the straight mark it stands for.
_QUOTATIONS: Final = tuple(
    (_pair(opening, closing), mark)
    for opening, closing, mark in (
        ("„", "“", '"'),
        ("„", "”", '"'),
        ("“", "”", '"'),
        ("《", "》", '"'),
        ("「", "」", '"'),
        ("『", "』", '"'),
        ("‚", "‘", "'"),
    )
)
# French opens with the mark that closes a German quotation, so the first one
# in the text says which way round they are.
_ANGLED: Final = tuple(
    (left, right, _pair(left, right), _pair(right, left), mark)
    for left, right, mark in (("«", "»", '"'), ("‹", "›", "'"))
)
# The marks Chinese and Japanese set around the whole name of a book.
_WHOLE_TITLE: Final = re.compile(r"《([^《》]+)》|『([^『』]+)』")
_INVERTED_MARKS: Final = str.maketrans(dict.fromkeys("¿¡"))
_LETTERS_OF_NAMES_WITHOUT_SPACES: Final = re.compile(
    r"[\u3005-\u3007\u3041-\u3096\u30a1-\u30fa\u30fc-\u30fe"
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0003ffff]+"
)
# The articles a catalogue moves behind the title: English, German, French,
# Spanish, Italian, Portuguese, Dutch, Swedish, Danish and Norwegian.
_ARTICLES: Final = frozenset(
    "the a an der die das ein eine le la les l' un une el los las una il lo i "
    "gli uno o os as um uma de het een den det en ett et".split()
)


def _plain(value: str) -> str:
    composed = unicodedata.normalize("NFC", without_spelling_marks(value))
    return " ".join(composed.split()).casefold()


def _spelled(value: str) -> str:
    text = unicodedata.normalize("NFC", _plain(value)).translate(_SPELLED_OUT)
    text = text.translate(OPTIONAL_MARKS).translate(_INVERTED_MARKS)
    for pair, mark in _QUOTATIONS:
        text = pair.sub(rf"{mark}\1{mark}", text)
    for left, right, french, german, mark in _ANGLED:
        pair = french if text.find(left) < text.find(right) else german
        text = pair.sub(rf"{mark}\1{mark}", text)
    return " ".join(text.split())


def _without_name_spaces(value: str) -> str:
    joined = value.replace(" ", "")
    return joined if _LETTERS_OF_NAMES_WITHOUT_SPACES.fullmatch(joined) else value


def standard_width(value: str) -> str:
    """Full-width and half-width characters as their usual forms."""
    return _WIDTH_FORMS.sub(
        lambda found: unicodedata.normalize("NFKC", found[0]), value
    )


def _article_first(value: str) -> str:
    """ "turm, der" as "der turm": only a known article after the last comma."""
    title, comma, last = value.rpartition(",")
    article = last.strip().replace("’", "'")
    if not comma or not title.strip() or article not in _ARTICLES:
        return value
    return f"{article}{'' if article.endswith("'") else ' '}{title.strip()}"


def kept_spelling(value: str, *, name: bool) -> str:
    """The form in which a library's own spelling stands for a source's.

    Two values with one such form are one title, or one person's name when
    `name` is set, spelled two ways, so the library keeps its own.
    """
    if name:
        return _without_name_spaces(_spelled(value))
    text = _plain(value)
    whole = _WHOLE_TITLE.fullmatch(text)
    return _spelled(text if whole is None else whole[1] or whole[2])


def matched_spelling(value: str, *, name: bool) -> str:
    """The form in which a source's title or name is matched to the library's.

    It also reads full-width and half-width characters as their usual forms,
    and a title's article wherever it stands. A library may well want either
    corrected, so neither is part of `kept_spelling`.
    """
    form = kept_spelling(standard_width(value), name=name)
    return form if name else _article_first(form)


def library_spelling_stands(held: str, stated: str, *, name: bool) -> bool:
    """Whether a source states the library's own title or name another way.

    A source may set the article behind the title, or use full-width letters,
    where the library does not. One that puts either right does not count.
    """
    forms = {
        kept_spelling(value, name=name) for value in (stated, standard_width(stated))
    }
    if not name:
        forms |= {_article_first(form) for form in forms}
    return kept_spelling(held, name=name) in forms


def article_behind(title: str, boundary: re.Pattern[str]) -> bool:
    """Whether a title is stated with its article behind it, as "Turm, Der".

    A subtitle or label may follow the article, as in "Turm, Der: Roman", so
    the title is also read as far as each `boundary` between its parts.
    """
    plain = _plain(standard_width(title))
    ends = (*(found.start() for found in boundary.finditer(plain)), len(plain))
    return any(_article_first(plain[:end]) != plain[:end] for end in ends)


__all__ = [
    "OPTIONAL_MARKS",
    "PLAIN_LETTERS",
    "article_behind",
    "kept_spelling",
    "library_spelling_stands",
    "matched_spelling",
    "standard_width",
]
