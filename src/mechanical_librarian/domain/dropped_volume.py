"""Read the volume number a shorter title would drop from the current one.

"Stone Saga, Book 2" goes on from "Stone Saga" with a volume number, so the
shorter title may name only the series. "Stormfall (Stone Saga, Book 2)" goes
on from "Stormfall" with a label, so the shorter title is the book's own.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Final

from mechanical_librarian.domain.field_value_comparison import title_article_key
from mechanical_librarian.domain.work_identity import (
    NUMBER_WORDS,
    OTHER_LANGUAGE_VOLUME_WORDS,
    _relation_tokens,
)

_OPENERS: Final = " .,:;-–—([【・"
_CLOSERS: Final = " .,:;-–—)]】"


def _either(words: Iterable[str]) -> str:
    return "|".join(sorted(map(re.escape, words), key=lambda word: (-len(word), word)))


_WORD = rf"(?:{_either(OTHER_LANGUAGE_VOLUME_WORDS)})"
_MARKER = rf"(?:(?:book|bk|volume|vol|part|no|{_WORD})\b\.? ?#?|#)"
_COUNT = r"[0-9]{1,3}(?:[.,][0-9]{1,2})?"
_CJK_NUMBER = r"(?:[0-9]{1,3}|[一二三四五六七八九十百〇零两]{1,4})"
_COUNT_WORD = _either(
    NUMBER_WORDS
    | {"eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen"}
    | {"seventeen", "eighteen", "nineteen", "twenty"}
)
# One volume number at the start of a title's remaining text, in its comparison
# form: "book 2", "book 2 of 3", "#2", "band ii", "part two", "t. 2",
# "2. kötet", "第2巻", "上", "2" or "ii". Four digits are a year.
_VOLUME: Final = re.compile(
    rf"(?:{_MARKER} ?(?:{_COUNT}|[ivxl]{{1,7}}|{_COUNT_WORD})"
    rf"|[tv]\.? ?{_COUNT}"
    rf"|{_COUNT}\.? {_WORD}"
    rf"|(?:第|제) ?{_CJK_NUMBER} ?[巻卷部册冊集話话章篇權권부편]"
    rf"|{_CJK_NUMBER} ?[巻卷册冊권]"
    r"|[上中下][巻卷册冊]?(?!\w)"
    rf"|{_COUNT}(?!\w)|[ivxl]{{1,7}}(?!\w))"
    r"(?:(?: (?:of|von|van|de|di) |/)[0-9]{1,3}(?!\w))?"
)


def _after_title(current: str, candidate: str) -> str:
    """What the current title says after the candidate, or nothing when it does
    not open with the candidate as whole words."""
    # Full-width "２" and "（", and the one-character "Ⅱ", read as "2", "(", "II".
    ours, theirs = (
        title_article_key(unicodedata.normalize("NFKC", value))
        for value in (current, candidate)
    )
    if not theirs or not ours.startswith(theirs):
        return ""
    after = ours[len(theirs) :]
    if theirs[-1:].isdigit() and after[:1].isdigit():
        return ""
    # Japanese and Chinese write the number against the title, "塔の物語2"; in
    # other scripts a letter here continues the candidate's last word.
    if after[:1].isalpha() and after[0].isascii():
        return ""
    return after


def text_after_dropped_volume(current: str, candidate: str) -> str | None:
    """The rest of the current title, in its comparison form, after a candidate
    it opens with and the volume number that follows; None when no number does."""
    after = _after_title(current, candidate).lstrip(_OPENERS)
    volume = _VOLUME.match(after)
    return None if volume is None else after[volume.end() :].strip(_CLOSERS)


def _loose(name: str) -> str:
    """A name's words without case, accents, punctuation or an article."""
    return unicodedata.normalize("NFC", " ".join(_relation_tokens(name)))


def named_within(name: str, text: str) -> bool:
    """Whether a text holds a name as whole words, read loosely: "Turmsaga" in
    "Die Turmsaga", never "Earth" in "Earthfall". Japanese, Chinese and Korean
    set no space between words, so there any place counts."""
    inner = _loose(name)
    if not inner:
        return False
    start = "" if inner[0] >= "\u3040" else r"(?<!\w)"
    end = "" if inner[-1] >= "\u3040" else r"(?!\w)"
    return re.search(start + re.escape(inner) + end, _loose(text)) is not None


__all__ = ["named_within", "text_after_dropped_volume"]
