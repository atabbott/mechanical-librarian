"""Read the volume number a shorter title would drop from the current one.

"Stone Saga, Book 2" goes on from "Stone Saga" with a volume number, so the
shorter title may name only the series. "Stormfall (Stone Saga, Book 2)" goes
on from "Stormfall" with a label, so the shorter title is the book's own.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

from mechanical_librarian.domain.field_value_comparison import title_article_key
from mechanical_librarian.domain.work_identity import (
    NUMBER_WORDS,
    OTHER_LANGUAGE_VOLUME_WORDS,
)

_OPENERS: Final = " .,:;-–—([（［【・"
_CLOSERS: Final = " .,:;-–—)]）］】"


def _either(words: Iterable[str]) -> str:
    return "|".join(sorted(map(re.escape, words), key=lambda word: (-len(word), word)))


_MARKER = rf"(?:(?:book|volume|vol|part|no|{_either(OTHER_LANGUAGE_VOLUME_WORDS)})\b\.? ?#?|#)"
_COUNT = r"[0-9]{1,3}(?:[.,][0-9]{1,2})?"
_CJK_NUMBER = r"(?:[0-9]{1,3}|[一二三四五六七八九十百〇零两]{1,4})"
# One volume number at the start of a title's remaining text, in its comparison
# form: "book 2", "#2", "band ii", "part two", "2. kötet", "第2巻", "上", "2" or
# "ii". A lone letter is never read as a Roman numeral, and four digits are a
# year.
_VOLUME: Final = re.compile(
    rf"{_MARKER} ?(?:{_COUNT}|[ivxl]{{1,7}}|{_either(NUMBER_WORDS)})(?!\w)"
    rf"|{_COUNT}\.? (?:{_either(OTHER_LANGUAGE_VOLUME_WORDS)})(?!\w)"
    rf"|(?:第|제) ?{_CJK_NUMBER} ?[巻卷部册冊集話话章篇權권부편]"
    rf"|{_CJK_NUMBER} ?[巻卷册冊권]"
    r"|[上中下][巻卷册冊]?(?!\w)"
    rf"|(?:{_COUNT}|[ivxl]{{2,7}})(?!\w)"
)


def _after_title(current: str, candidate: str) -> str:
    """What the current title says after the candidate, or nothing when it does
    not open with the candidate as whole words."""
    ours, theirs = title_article_key(current), title_article_key(candidate)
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


__all__ = ["text_after_dropped_volume"]
