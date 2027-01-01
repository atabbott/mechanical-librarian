"""Read the volume number a shorter title would drop from the current one.

"Stone Saga, Book 2" goes on from "Stone Saga" with a volume number, so the
shorter title may name only the series. "Stormfall (Stone Saga, Book 2)" goes
on from "Stormfall" with a label, so the shorter title is the book's own.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Iterator
from typing import Final

from mechanical_librarian.domain.evidence_bounds import (
    spelling_marks_as_spaces,
    without_spelling_marks,
)
from mechanical_librarian.domain.letter_case import roman_numeral
from mechanical_librarian.domain.work_identity import (
    NUMBER_WORDS,
    OTHER_LANGUAGE_VOLUME_WORDS,
    _relation_tokens,
)

_LEADING_MARKS: Final = re.compile(r"\A[^\w#]+")
# Text after a number that names the series the number belongs to: "of the
# Stormfall Saga", "(Stone Saga)". After a colon, "in" and "der" open a name.
_BELONGS_TO: Final = re.compile(
    r"\s*(?:of|in|from|von|der|des|van|de|du|di|del|della)\b"
)
_SERIES_LABEL: Final = re.compile(rf"\W*[(\[【「『《〈«]|{_BELONGS_TO.pattern}")


def _either(words: Iterable[str]) -> str:
    return "|".join(sorted(map(re.escape, words), key=lambda word: (-len(word), word)))


_WORD = rf"(?:{_either(OTHER_LANGUAGE_VOLUME_WORDS)})"
_MARKER = rf"(?:(?:books?|bk|volumes?|vols?|parts?|no|nr|{_WORD})\b\.? ?#?|#)"
_COUNT = r"[0-9]{1,3}(?:[.,][0-9]{1,2})?"
_CJK_NUMBER = r"(?:[0-9]{1,3}|[一二三四五六七八九十百〇零两]{1,4})"
_COUNT_WORD = _either(
    NUMBER_WORDS
    | {"eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen"}
    | {"seventeen", "eighteen", "nineteen", "twenty"}
)
_MARKED_VOLUME = rf"{_MARKER} ?(?:{_COUNT}[a-z]?|[ivxl]{{1,7}}|{_COUNT_WORD})(?!\w)"
# One volume number at the start of a title's remaining text, in its comparison
# form: "book 2", "book 2a", "book 2 of 3", "books 1-3", "#2", "band ii", "part two", "t. 2",
# "2. kötet", "第2巻", "上", "2" or "ii". Four digits are a year.
_VOLUME: Final = re.compile(
    rf"(?:{_MARKED_VOLUME}"
    rf"|[tv]\.? ?{_COUNT}[a-z]?(?!\w)"
    rf"|{_COUNT}\.? {_WORD}(?!\w)"
    rf"|(?:第|제) ?{_CJK_NUMBER} ?[巻卷部册冊集話话章篇權권부편]"
    rf"|{_CJK_NUMBER} ?[巻卷册冊권]"
    r"|[上中下][巻卷册冊]?(?!\w)"
    rf"|{_COUNT}(?!\w)|[ivxl]{{1,7}}(?!\w))"
    r"(?:(?: (?:of|von|van|de|di) |/| ?[-–&] ?)[0-9]{1,3}(?!\w))?"
)
# One anywhere in a label. Chinese, Japanese and Korean set it against a name.
_LABELLED_VOLUME: Final = re.compile(
    rf"(?<![^\W\u3000-\u9fff\uac00-\ud7af])(?:{_VOLUME.pattern})"
)
# What follows a roman numeral that is a number: "Harbour Saga II", not "Liv's".
_AFTER_ROMAN: Final = re.compile(r"\s*(?:\Z|[^\w\s'\u2019])")
# A closing number that no mark sets apart: "The Glass Harbour Book 3".
_CLOSING_VOLUME: Final = re.compile(
    rf"{_MARKED_VOLUME}(?=\W*\Z|\W*[(\[]|{_BELONGS_TO.pattern})"
)
_LABEL_START: Final = re.compile(
    r"\s*[:;,(\[\u2014\uff08\uff1a]\s*|\s[-\u2010-\u2013]\s"
)
# Closing words that only say a name is a series, in the languages of the volume
# words and as `_loose` reads them.
_SERIES_WORDS: Final = frozenset(
    "series serie serien seria serija serijal serisi dizisi reihe reeks sarja "
    "sorozat серия серии серія поредица σειρα סדרה הסדרה سلسلة السلسلة "
    "cycle ciclo cyclus cyklus zyklus cykl ciklus цикл "
    "trilogy trilogie trilogien trilogin trilogia trilogija trylogia uclemesi "
    "трилогия τριλογια".split()
)
_SERIES_WORD: Final = re.compile(r"\W*(?:(シリーズ|系列|시리즈)|([^\W\d]+))")
# What parts a title's own name from a label, a subtitle or a series beside it.
# A full stop does so before a space, but not after an initial, "Dr" or "Mrs".
_TITLE_PARTS: Final = re.compile(
    r"[:;,()\[\]{}<>|/~\"\u2013\u2014\u2015\u2018\u201c\u201d\u201e\u2022\u2039\u203a]"
    r"|[\u00ab\u00b7\u00bb\u27e8\u27e9\u3008-\u3011\u3014-\u301c]|\s-|-\s"
    r"|(?<!\b\w)(?<!\b\w\w)(?<!\bmrs)[.!?]\s"
)
# "Harbour's End" holds "Harbour", and "L'int\u00e9grale" opens with an article.
_POSSESSIVE: Final = re.compile(r"['\u2019]s\b|\b[ld]['\u2019](?=\w)", re.IGNORECASE)
# Words that only say what a book is beside a series name: "The Glass Harbour a
# Tide Cycle Novel", "A Tale of the Tide Cycle".
_BOOK_WORDS: Final = frozenset(
    "adventure book books krimi mystery novel novela novella novelle novels roman "
    "romance saga short stories story tale tales thriller".split()
)
# Words that with a series name only name the whole of it, a set of its books or
# any one of them: "The Complete Tide Cycle", "Die Tide Cycle Gesamtausgabe", "A
# Tide Cycle Novel".
_SET_WORDS: Final = frozenset(
    "a an and of the all book books box boxed boxset bundle chronicles collected "
    "collection compendium complete edition entire full novel novella novellas "
    "novels omnibus romance saga set sets short stories story tale tales volumes "
    "whole das de del della den der des die du e el et gli i il l la las le les "
    "lo los und y completa completo coffret gesamtausgabe integral integrale "
    "integrales komplett komplette krimi novela novelle roman sammelband".split()
)
_ARTICLES: Final = frozenset({"a", "an", "the"})
# Words in a label that name no series.
_LABEL_WORDS: Final = (
    _SERIES_WORDS
    | _SET_WORDS
    | {"in", "from", "abridged", "unabridged", "audiobook", "ebook", "kindle"}
)
_SEASON_WORDS: Final = frozenset({"episode", "saison", "season", "staffel"})
# The number inside one, and the forms of a first volume's.
_NUMBER: Final = re.compile(
    rf"[0-9]+(?:[.,][0-9]+)?[a-z]?(?: ?[-–&] ?[0-9]+)?|\b(?:[ivxl]+|{_COUNT_WORD})\b"
    r"|[一二三四五六七八九十百〇零两]+|上"
)
_FIRST: Final = frozenset({"1", "i", "one", "一", "上"})
_NUMBER_WORDS: Final = {
    word: index
    for words in (
        (
            "one two three four five six seven eight nine ten eleven twelve"
            " thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty"
        ),
        "first second third fourth fifth sixth seventh eighth ninth tenth",
    )
    for index, word in enumerate(words.split(), 1)
}
_ROMAN: Final = {"i": 1, "v": 5, "x": 10, "l": 50, "c": 100, "d": 500, "m": 1000}


def _comparable(title: str) -> str:
    """A title in small letters with every digit written 0 to 9: NFKC turns "２"
    and "Ⅱ" into "2" and "II", and the Arabic "٢" is a decimal digit too. A file
    name's underscores are spaces."""
    text = unicodedata.normalize("NFKC", title.replace("_", " ")).casefold()
    return " ".join(
        "".join(
            str(unicodedata.decimal(character)) if character.isdecimal() else character
            for character in text
        ).split()
    )


def _letters(character: str) -> str:
    """What one character adds to a name read loosely; a space parts words."""
    if character == "&":
        return " and "
    if character in "'‘’`":
        return ""
    plain = "".join(
        part
        for part in unicodedata.normalize("NFKD", character)
        if not unicodedata.combining(part)
    )
    return re.sub(r"[\W_]", " ", unicodedata.normalize("NFC", plain).casefold())


def _rests_after(title: str, name: str) -> Iterator[str]:
    """What a title in its comparison form says after a name it opens with as
    whole words. The name is read loosely, so "stone-saga 2" opens with "Stone
    Saga"; an article after it may belong to it or not."""
    words = [
        word
        for word in "".join(map(_letters, _comparable(name))).split()
        if word not in ("the", "a", "an")
    ]
    if not words:
        return
    letters = [_letters(character) for character in title]
    # Where each loose letter's character ends in the title.
    ends = [end for end, added in enumerate(letters, 1) for _ in added]
    loose = "".join(letters)
    article = r"(?:(?:the|a|an) +)*"
    opened = re.match(
        f" *{article}" + f" +{article}".join(map(re.escape, words)), loose
    )
    if opened is None:
        return
    with_article = re.compile(r"(?: +(?:the|a|an)(?!\w))+").match(loose, opened.end())
    for found in (opened, with_article):
        if found is None:
            continue
        end = ends[found.end() - 1]
        if ends[found.end() : found.end() + 1] == [end]:
            continue
        while end < len(title) and unicodedata.category(title[end])[0] == "M":
            end += 1
        before, after = title[:end], title[end:]
        # Japanese and Chinese write the number against the title, "塔の物語2";
        # in other scripts a letter here continues the name's last word.
        if not (
            (after[:1].isalpha() and after[0].isascii())
            or (before[-1].isdigit() and after[:1].isdigit())
        ):
            yield after


def _volume_first(text: str) -> tuple[str, str] | None:
    """The volume number a text starts with, and what follows it."""
    text = _LEADING_MARKS.sub("", text, count=1)
    volume = _VOLUME.match(text)
    if volume is None:
        return None
    rest = text[volume.end() :]
    return volume[0], rest if re.search(r"\w", rest) else ""


def tail_numbers_a_volume(tail: str) -> bool:
    """Whether text after a title's colon numbers a volume of that title:
    "Book Eleven", "Part II of the Saga", "2" and "2: Return", but not the
    subtitle "12 Rules for Life", where the number counts its own words."""
    found = _volume_first(_comparable(tail))
    if found is None:
        return False
    volume, rest = found
    return re.fullmatch(r"\w+", volume) is None or re.match(r" \w", rest) is None


def _article_apart(title: str, name: str) -> bool:
    """Whether only "the", "a" or "an" before one of them sets a title and a
    series name apart: a series named after its first book, "The Tidewalker"."""
    shorter, longer = sorted(
        (_comparable(text).split() for text in (title, name)), key=len
    )
    return bool(shorter) and longer[1:] == shorter and longer[0] in _ARTICLES


def series_name_in_own_title(title: str, name: str) -> bool:
    """Whether a title's own name holds a series name as part of it (#3000).

    "Tide Cycle and the Glass Harbour" does. A label does not: the name in
    brackets or after a colon, comma, dash or full stop, the name alone, the
    name with a volume number, or the name beside a word such as "Novel". Nor
    does a set, such as "The Complete Tide Cycle". A name cut short ("The Tide
    That ...") is no name at all.
    """
    if name.rstrip().endswith(("...", "\u2026")):
        return False
    if _article_apart(title, name):
        return True
    title, name = (_POSSESSIVE.sub("", text) for text in (title, name))
    own = next(
        (part for part in _TITLE_PARTS.split(_comparable(title)) if _loose(part)), ""
    )
    words, inner = _loose(own).split(), _loose(name).split()
    if not inner or leaves_only_the_series(title, name, (name,)):
        return False
    for index in range(len(words) - len(inner) + 1):
        if words[index : index + len(inner)] != inner:
            continue
        before, after = words[:index], words[index + len(inner) :]
        lead = [word for word in before if word not in {"a", "an", "the"}]
        return (
            not set(before + after) <= _SERIES_WORDS | _SET_WORDS
            and _volume_first(" ".join(after)) is None
            and not (after and after[0] in _SEASON_WORDS)
            and not (before and after and set(after) <= _BOOK_WORDS | _SERIES_WORDS)
            and not (lead[-1:] == ["of"] and set(lead[-2:-1]) & _BOOK_WORDS)
        )
    return False


def stated_number(text: str) -> float | None:
    """The number a word states: digits, a number word or a roman numeral."""
    word = text.casefold()
    if word.isdecimal():
        return float(word)
    if word in _NUMBER_WORDS:
        return float(_NUMBER_WORDS[word])
    if not word or any(letter not in _ROMAN for letter in word):
        return None
    values = [_ROMAN[letter] for letter in word]
    return float(
        sum(
            -value if index + 1 < len(values) and value < values[index + 1] else value
            for index, value in enumerate(values)
        )
    )


def _value(number: str) -> str:
    """A number by value: "2" for "02", "2.0", "ii" and "two"."""
    if re.fullmatch(r"[0-9]+[.,][0-9]+", number):
        return f"{float(number.replace(',', '.')):g}"
    stated = stated_number(number)
    return number if stated is None else f"{stated:g}"


def label_numbers(label: str) -> frozenset[str]:
    """Every number a series label holds, by value: "2" for "Harbour Saga, #02"
    and for "Book Two of the Harbour Saga"."""
    return frozenset(map(_value, _NUMBER.findall(_comparable(label))))


def volume_labels(title: str) -> Iterator[tuple[str, str]]:
    """Each label beside a title that holds a volume number, with the title
    without it: "The Glass Harbour, Book 3" and "Harbour Saga 3: The Glass
    Harbour"."""
    for divider in _LABEL_START.finditer(title):
        before, after = title[: divider.start()], title[divider.end() :]
        if volume_numbers_and_name(after)[0]:
            yield after, before
        if ":" in divider[0] and volume_numbers_and_name(before)[0]:
            yield before, after
    for space in re.finditer(r"\s+", title):
        before, after = title[: space.start()], title[space.end() :]
        if _CLOSING_VOLUME.match(_comparable(after)):
            yield after, before


def labels_number_two_volumes(one: str, other: str) -> bool:
    """Whether two labels give different volume numbers in one series.

    "Harbour Saga, #2" and "Book 3" do. "Harbour Saga, #2" and "Tide Cycle,
    #3" name two series, and one book can be in both. So does a label that
    names a series inside another: "A Discworld Novel, Death Book 1".
    """
    volumes, names = volume_numbers_and_name(one)
    others, other_names = volume_numbers_and_name(other)
    return bool(volumes - others and others - volumes) and (
        not names or not other_names or names == other_names
    )


def volume_numbers_and_name(label: str) -> tuple[frozenset[str], frozenset[str]]:
    """The volume numbers a label holds, "2" for "Book 2 of 5", and the words
    of the series it names, none for "Book 2"."""
    label = _comparable(label)
    volumes: set[str] = set()
    names: list[str] = []
    end = 0
    for volume in _LABELLED_VOLUME.finditer(label):
        if re.fullmatch(r"[ivxl]+", volume[0]) is not None and not (
            roman_numeral(volume[0]) and _AFTER_ROMAN.match(label, volume.end())
        ):
            continue
        if (number := _NUMBER.search(volume[0])) is not None:
            volumes.add(_value(number[0]))
        names.append(label[end : volume.start()])
        end = volume.end()
    names.append(label[end:])
    words = re.findall(r"[^\W\d_]+", " ".join(names))
    return frozenset(volumes), frozenset(words) - _LABEL_WORDS


def only_numbers_a_volume(label: str) -> bool:
    """Whether a label names no series: "Book 2", "#2" and "1984", but not
    "Harbour Saga 2" or "Book 2 of the Harbour Saga"."""
    label = _comparable(label)
    found = _volume_first(label)
    return re.search(r"[^\W\d_]", label) is None or (found is not None and not found[1])


def _is_first(volume: str) -> bool:
    number = _NUMBER.search(volume)
    return number is not None and number[0].lstrip("0") in _FIRST


def leaves_only_the_series(
    current: str, candidate: str, series_names: Iterable[str]
) -> bool:
    """Whether a shorter title takes the volume number off the current one and
    keeps no name of the book's own (#2768).

    Invisible spelling marks are read as absent, as in every other title
    comparison (ADR-0018), and also as spaces, because a source may write a
    space where the title has a joiner. Either reading is enough to ask.
    """
    names = tuple(series_names)
    readings = (without_spelling_marks, spelling_marks_as_spaces)
    return any(
        _leaves_only_the_series(read(current), read(candidate), map(read, names))
        for read in readings
    )


def _leaves_only_the_series(
    current: str, candidate: str, series_names: Iterable[str]
) -> bool:
    """`leaves_only_the_series` for one reading of the invisible marks.

    The current title must set a volume number beside the candidate. The
    candidate is only the series when a series the evidence names holds it, or
    when the title itself says so: "Stone Saga, Book 2 (Stone Saga)". A first
    volume labelled so keeps its short title, because a series is often named
    for its first book: "Stormfall: Book 1 of the Stormfall Saga". When nothing
    names a series, a title that ends with the number is not reduced, because
    nothing says the candidate is a book's own title.
    """
    title = _comparable(current)
    names = tuple(series_names)
    series = _series_name(candidate)
    named = any(named_within(series, value) for value in names)
    for after in _rests_after(title, candidate):
        found = _volume_first(after)
        # "Stone Saga Series, Book 2" says itself that "Stone Saga" is a series.
        numbered = _after_series_word(after)
        if numbered is not None and _volume_first(numbered) is not None:
            return True
        if found is None:
            # "Stone Saga (Stone Saga, Book 2)"
            for again in _rests_after(_LEADING_MARKS.sub("", after), candidate):
                repeated = _volume_first(again)
                if repeated is not None and not _is_first(repeated[0]):
                    return True
            continue
        volume, rest = found
        if named_within(series, rest):
            return not (
                _is_first(volume)
                and _SERIES_LABEL.match(rest)
                and series == _loose(candidate)
            )
        if named or not (names or rest):
            return True
    leading = _volume_first(title)
    if leading is None:
        return False
    # "02 - Stone Saga", "Book 2 of Stone Saga" and "02 - Stone Saga Series"
    _, rest = leading
    belongs = _BELONGS_TO.match(rest)
    name = _LEADING_MARKS.sub("", rest if belongs is None else rest[belongs.end() :])
    return any(
        named or belongs is not None or _after_series_word(after) is not None
        for after in _rests_after(name, candidate)
    )


def _after_series_word(text: str) -> str | None:
    """What follows a word such as "Series" that a text starts with."""
    word = _SERIES_WORD.match(text)
    if word is None or not (word[1] or _loose(word[2]) in _SERIES_WORDS):
        return None
    return text[word.end() :]


def _loose(name: str) -> str:
    """A name's words without case, accents, punctuation or an article."""
    return unicodedata.normalize("NFC", " ".join(_relation_tokens(name)))


def _series_name(name: str) -> str:
    """A name without the word that only says it is a series: "Stone Saga" for
    "Stone Saga Series"."""
    words = _loose(name).split()
    return " ".join(words[:-1] if words[1:] and words[-1] in _SERIES_WORDS else words)


def named_within(name: str, text: str) -> bool:
    """Whether a text holds a name as whole words, read loosely: "Turmsaga" in
    "Die Turmsaga", never "Earth" in "Earthfall". Japanese and Chinese set no
    space between words, and Korean joins particles to them, so there any place
    counts."""
    inner = _loose(name)
    if not inner:
        return False
    start = "" if inner[0] >= "\u3040" else r"(?<!\w)"
    end = "" if inner[-1] >= "\u3040" else r"(?!\w)"
    return re.search(start + re.escape(inner) + end, _loose(text)) is not None


__all__ = [
    "leaves_only_the_series",
    "series_name_in_own_title",
    "tail_numbers_a_volume",
    "volume_numbers_and_name",
]
