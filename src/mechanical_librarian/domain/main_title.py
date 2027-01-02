"""Whether a book and a record found by its own ISBN have one main title (#3075).

Sources write one book's title with different text around it: a subtitle, a
series in brackets, "A Novel", sales text, an ISBN. Once the book's own ISBN has
found a record, that text decides nothing unless it says the two are different
books. `main_titles_agree` sets it aside on both sides, compares the names that
are left, and then reads the text only one side carries for what would make it
another book: a part, a volume, a collection, a guide to the book, an
adaptation. It compares words exactly; nothing here is fuzzy, and it says
nothing about authors or about where the ISBN stood.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import product
from typing import Final

from mechanical_librarian.domain.dropped_volume import (
    labels_number_two_volumes,
    only_numbers_a_volume,
    stated_number,
    volume_numbers_and_name,
)
from mechanical_librarian.domain.evidence_bounds import without_spelling_marks
from mechanical_librarian.domain.field_value_comparison import marketing_copy
from mechanical_librarian.domain.letter_case import roman_numeral
from mechanical_librarian.domain.work_identity import (
    WorkTitleTransformationFamily,
    direct_work_title_election_matches,
    election_series_prefix,
    work_title_has_variant_marker,
)
from mechanical_librarian.domain.written_form import (
    GENERIC_SUBTITLES,
    edition_named,
    title_key,
)

# The series names a record states, each with its position or None.
Memberships = tuple[tuple[str, str | None], ...]

_NUMBER_WORD: Final = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve"
    r"|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)"
)
_CARDINAL: Final = re.compile(_NUMBER_WORD)
# The closed words by which text beside a title names a piece of the book, a set
# of books, or a book about it or made from it.
_ANOTHER_BOOK: Final = re.compile(
    r"\b(?:prologue|epilogue|excerpts?|extracts?|samples?|samplers?|teasers?"
    r"|previews?|sneak peeks?|(?:free|bonus) (?:chapters?|content|scenes?)"
    r"|leseprobe|parts?|episodes?|chapters?"
    r"|omnibus|anthology|collections?|compendium|books|volumes|box(?:ed)?[ -]?sets?"
    rf"|bundles?|(?:{_NUMBER_WORD}|[0-9]+) (?:[\w'\-]+ ){{0,3}}(?:novels|novellas"
    r"|stories)|(?:and|other) (?:other )?(?:novellas|stories)"
    r"|short story|novelettes?|summary|summaries|analysis of|key takeaways"
    r"|(?:study|reading|readers?'?s?|teachers?'?s?|teaching|discussion|unofficial"
    r"|official|visual|series) guide|guide to the (?:book|novel|series|world)"
    r"|workbook|notebook|cookbook|sparknotes|cliffs ?notes"
    r"|companion(?! (?:novel|book|story)\b)|quiz|trivia|colou?ring|activity book"
    r"|lesson plans?|making of|graphic|comics?|manga|screenplay|playscript|script"
    r"|dramati[sz]ed|dramati[sz]ation|retold|retelling|simplified|condensed|digest"
    r"|young readers?|abridged|abridge?ment|adaptation|adapted"
    rf"|double (?:feature|bill)|(?:{_NUMBER_WORD}|[0-9]+)[ -]in[ -](?:1|one)"
    rf"|seasons? (?:{_NUMBER_WORD}|[0-9]+)|(?:the|a) (?:sequel|prequel)(?! (?:to|of)\b)"
    r")\b"
    # Several positions, as a set of volumes gives them: "3 & 4", "1-3".
    r"|(?<![\w.])#?[0-9]{1,3}(?:st|nd|rd|th)?\s*(?:[&+,;/\-\u2010-\u2015\u2212]"
    r"|(?:and|to)\b)\s*#?[0-9]{1,3}(?:st|nd|rd|th)?(?!\w)(?!\s+ed(?:ition|\.)?\b)",
    re.IGNORECASE,
)
# Words that name several works on their own, but only a series beside a volume
# number: "The Collected Tales", "Coast Tales Book 2", "Tide Trilogy, #1".
_SEVERAL_WORKS: Final = re.compile(
    r"\b(?:stories|tales|novellas|collected|duet|duology|trilogy|quartet|tetralogy"
    rf"|(?:{_NUMBER_WORD}|[0-9]+) (?:[\w'\-]+ ){{0,3}}(?:thrillers|mysteries|romances"
    r"|adventures|memoirs|fantasies|westerns|classics|plays|works|titles)"
    r"|complete(?! (?:guide|course|history|introduction|reference|story)\b))\b",
    re.IGNORECASE,
)
# A series and one volume of it: "Tide Cycle, Book 2", "Tide Cycle #2", "Tide
# Cycle 2", and "Book Two of the Tide Cycle".
_ONE_NUMBER: Final = rf"(?:[0-9]{{1,3}}(?:\.[0-9]{{1,2}})?|[ivx]+|{_NUMBER_WORD})"
_VOLUME_WORD: Final = r"(?:book|bk|volume|vol|no|nr|number|band)\b\.?"
_SERIES_THEN_NUMBER: Final = re.compile(
    rf"(?P<series>.*?\w)(?:[\s,;:\-\u2013]+(?P<marker>{_VOLUME_WORD}\s*#?|#)"
    rf"|[\s,;:\-\u2013]+)\s*{_ONE_NUMBER}",
    re.IGNORECASE,
)
_NUMBER_THEN_SERIES: Final = re.compile(
    rf"(?P<marker>{_VOLUME_WORD})\s*#?{_ONE_NUMBER}\s*(?:(?:of|in)\b|[,:\-\u2013])"
    r"\s*(?P<series>.*\w)\W*",
    re.IGNORECASE,
)
# "Complete" and "Unabridged" together describe the text, not a set of books.
_WHOLE_TEXT: Final = re.compile(
    r"\bcomplete(?: (?:and|&) |, )(?:unabridged|uncut)\b", re.IGNORECASE
)
_BRACKET: Final = re.compile(r"(?:(?<=\S)\s+|(?<=[)\]]))[(\[]([^()\[\]]*)[)\]]")
# "A Novel", "A Gripping Thriller", "The First Tide Cycle Novel": text that
# only says what kind of book it is.
_KIND_OF_BOOK: Final = re.compile(
    r"(?:an?|the) (?:[\w'\u2019\-]+ ){0,4}(?:novel|novella|thriller|mystery"
    r"|romance|memoir|adventure|fantasy)",
    re.IGNORECASE,
)
# The words of such text that name no series and no story: "A Gripping
# Historical Thriller". Any other word may ("A Tide Cycle Novel").
_KIND_OF_BOOK_NAMED: Final = re.compile(
    r"(?:an?|the) (?P<name>(?:[\w'\u2019\-]+ )*)"
    r"(?:novel|novella|thriller|mystery|romance|memoir|adventure|fantasy)",
    re.IGNORECASE,
)
_SALES_WORDS: Final = frozenset(
    "absolutely acclaimed addictive award best bestselling biographical chilling"
    " compelling contemporary cosy cozy crime critically dark debut detective epic"
    " fantasy fast gothic gripping heartwarming historical international literary"
    " magical military murder mystery new nail biting number one paced page"
    " paranormal powerful prize psychological romance romantic selling sensational"
    " spy stunning sunday supernatural suspense thrilling times totally turning"
    " unputdownable urban winning york young adult".split()
)
# Beside the editions `edition_named` knows: another printing, another language's
# word for an edition, and a stage version.
_ANOTHER_FORM: Final = re.compile(
    r"\b(?:large(?:r)? (?:print|type)|annotated|edici[o\u00f3]n|edi[c\u00e7][a\u00e3]o"
    r"|edizione|[e\u00e9]dition|ausgabe|editie|bilingual|the (?:stage )?play)\b",
    re.IGNORECASE,
)
# Words `_another_book` refuses that a plain subtitle also uses: "A Practical
# Cookbook", "Collected Poems", "Stories from the Coast". "The Complete
# Collection", "The Collected Works" and "The Graphic Novel" stay another book.
_A_SET: Final = (
    r"(?= (?:[\w'\-]+ ){0,3}(?:collections?|series|saga|works|novels|books|trilogy"
    r"|set|editions?)\b)"
)
_PLAIN_SUBTITLE: Final = re.compile(
    r"\b(?:cookbook|notebook|anthology|compendium|visual guide"
    r"|making of(?! the (?:film|movie|series|show)\b)"
    r"|graphic(?! (?:novel|adaptation|edition)s?\b)"
    r"|(?:and )?(?:other )?(?:short )?(?:stories|tales)"
    rf"|(?:complete|collected)(?!{_A_SET})|collections?)\b",
    re.IGNORECASE,
)
# A collection that says it is a set: "Three Book Collection", "The Complete
# Tide Collection".
_COUNTED_SET: Final = re.compile(
    rf"\b(?:{_NUMBER_WORD}|[0-9]+|books?|novels?|novellas?|volumes?|complete"
    r"|collected)(?:[\s\-]+[\w']+){0,3}?[\s\-]+(?:collections?|anthology"
    r"|compendium)\b",
    re.IGNORECASE,
)
# "The Complete Tide Cycle": every volume of the series it names.
_WHOLE_SERIES: Final = re.compile(
    r"(?:the )?(?:complete|collected) (?P<name>.+)", re.IGNORECASE
)
# One volume's number, however it is marked: "Vol. 02", "Book Two",
# "Volume II", "#2". "No One" holds no number.
_MARKED_NUMBER: Final = re.compile(
    r"(?:\b(?:volume|vol|book|bk|no(?=[\s.#]*[0-9]))\b\.?\s*#?|#)\s*"
    rf"(?P<number>[0-9]{{1,3}}|[ivx]+|{_NUMBER_WORD})\b",
    re.IGNORECASE,
)
# "Glass Harbour, The", as catalogues file a title.
_FILED_ARTICLE: Final = re.compile(
    r"(?P<name>[^:(\[]+?),\s*(?P<article>the|an?)(?=\s*(?:$|[:(\[]))", re.IGNORECASE
)
# An ISBN, a year or a file's own tag, which name no book and no series.
_BARE_TAG: Final = re.compile(
    r"(?:e?isbn(?:-?1[03])?[: ]*)?[0-9][0-9 \-]{8,16}[0-9x]|(?:1[5-9]|20)[0-9]{2}"
    r"|retail|e-?book|epub|mobi|azw3|kindle(?: edition)?",
    re.IGNORECASE,
)
# A place given in words, which `_numbered` writes as a number: "Book the
# Second", "The Second Book", "The Second Tide Cycle Novel".
_ORDINALS: Final = {
    word: str(place)
    for place, word in enumerate(
        "first second third fourth fifth sixth seventh eighth ninth tenth eleventh"
        " twelfth".split(),
        1,
    )
}
_ORDINAL: Final = rf"(?P<place>{'|'.join(_ORDINALS)}|[0-9]{{1,2}}(?:st|nd|rd|th))"
_KIND_OF_VOLUME: Final = (
    r"(?:book|volume|novel|novella|instal?lment|adventure|mystery|thriller)"
)
_BOOK_THE_SECOND: Final = re.compile(
    rf"(?:book|volume) the {_ORDINAL}\b", re.IGNORECASE
)
_SECOND_BOOK: Final = re.compile(
    rf"(?:the )?{_ORDINAL} (?:and (?:final|last) )?{_KIND_OF_VOLUME}\b", re.IGNORECASE
)
_SECOND_SERIES_BOOK: Final = re.compile(
    rf"(?:the )?{_ORDINAL} (?P<series>(?:[\w'\u2019\-]+ ){{1,4}}){_KIND_OF_VOLUME}",
    re.IGNORECASE,
)
# Sales text that also places the book: "Book 2 in the Bestselling Tide Cycle
# Series". "The #1 Bestseller" and "Now a Netflix Series" place nothing.
_RANK_OR_SCREEN: Final = re.compile(
    r"\b(?:tv|television|netflix|hulu|max|bbc|video|original|drama|limited|hit)"
    r"\W+series\b|(?:#|\b(?:no\b\.?|number))\s*(?:1|one)\b(?=.*\bbest)",
    re.IGNORECASE,
)
_PLACED_IN_A_SERIES: Final = re.compile(
    rf"\b{_VOLUME_WORD}\s*#?\s*{_ONE_NUMBER}\b|\bpart\s+{_ONE_NUMBER}\b"
    r"|#[0-9]|\b(?:series|sagas?|cycle|chronicles?|sequence|novels|mysteries|last|final|finale"
    rf"|conclusion|{_ORDINAL})\b",
    re.IGNORECASE,
)
# Words that make a longer subtitle a later book's: "The Lost Year Returns",
# "The Lost Year II". A year number is not one ("A Life, 1850-1900").
_LATER_BOOK: Final = re.compile(
    rf"[0-9]{{1,3}}|[ivx]{{2,}}|[vx]|{_NUMBER_WORD}|{'|'.join(_ORDINALS)}"
    r"|[0-9]+(?:st|nd|rd|th)|returns?|again|continues|continued|sequel|prequel|next"
    r"|revisited"
)
_KIND_WORDS: Final = frozenset(
    "adventures mysteries mystery novel novels thriller thrillers".split()
)
_ARTICLES: Final = frozenset({"a", "an", "the"})
# The most labels one title may carry, as for ADR-0070's decorated title.
_MAX_LABELS: Final = 4


@dataclass(frozen=True, slots=True)
class Label:
    """Text beside a main title, and whether it stood in brackets or in front."""

    text: str
    bracket: bool

    @property
    def key(self) -> str:
        return _key(self.text)


@dataclass(frozen=True, slots=True)
class TitleReading:
    """A title's own name and the text around it."""

    main: tuple[str, ...]
    article: str | None
    labels: tuple[Label, ...]
    whole: str
    # Whether an ISBN or a source's tag was taken off its end.
    tagged: bool


@lru_cache(maxsize=1024)
def _key(text: str) -> str:
    return " ".join(re.findall(r"\w+", title_key(text)))


def _numbered(label: str) -> str:
    """A label with a place it gives in words written as a number."""

    def number(found: re.Match[str]) -> str:
        place = found["place"].lower()
        return _ORDINALS.get(place) or re.sub(r"\D", "", place)

    if (found := _SECOND_SERIES_BOOK.fullmatch(label)) is not None:
        return f"{found['series'].strip()}, Book {number(found)}"
    for form in (_BOOK_THE_SECOND, _SECOND_BOOK):
        if (found := form.match(label)) is not None:
            return f"Book {number(found)}{label[found.end() :]}"
    return label


@lru_cache(maxsize=1024)
def series_key(name: str) -> str:
    """A series name's words, without a leading "The" or a closing "Series" or
    "Trilogy", as series values are compared."""
    words = _key(name).split()
    if words[1:] and words[0] == "the":
        words = words[1:]
    if words[1:] and words[-1] in {"series", "trilogy"}:
        words = words[:-1]
    return " ".join(words)


def name_key(name: str) -> str:
    """A series name's words, also without a closing kind of book: "Tide Cycle"
    for "The Tide Cycle Mysteries"."""
    words = series_key(name).split()
    return " ".join(words[:-1] if words[1:] and words[-1] in _KIND_WORDS else words)


def titled_series_first(title: str, other: str, series: frozenset[str]) -> bool:
    """Whether a title is only a known series' name and then the other title:
    "Tide Cycle: The Salt Road" beside "The Salt Road (Tide Cycle)"."""
    one, two = read_title(title), read_title(other)
    return (
        len(one.labels) == 1
        and name_key(" ".join(one.main)) in series
        and series_key(one.labels[0].text) == series_key(" ".join(two.main))
        and all(
            label.bracket and name_key(label.text) in series for label in two.labels
        )
    )


@lru_cache(maxsize=256)
def read_title(title: str, subtitles: tuple[str, ...] = ()) -> TitleReading:
    """Part a title into its own name and the labels around it.

    A label is a series and number in front ("Tide Cycle 02 - "), text in
    brackets, text after a colon, an ISBN or source tag at the end, or a
    subtitle held in its own field.
    """
    whole = without_spelling_marks(title)
    text, labels, tagged = whole, [], False
    for match in direct_work_title_election_matches(text, ()):
        if match.family in {
            WorkTitleTransformationFamily.EXPLICIT_IDENTIFIER,
            WorkTitleTransformationFamily.BRACKET_SOURCE_TAG,
        }:
            text, tagged = match.clean_title, True
            break
    prefix = election_series_prefix(text)
    if prefix is not None:
        rest = prefix[1]
        labels.append(
            Label(text[: len(text) - len(rest)].strip(" -\u2013\u2014"), True)
        )
        text = rest
    labels.extend(Label(found, True) for found in _BRACKET.findall(text) if _key(found))
    head, *tails = _BRACKET.sub("", text).split(":")
    labels.extend(Label(tail.strip(), False) for tail in tails if _key(tail))
    labels.extend(Label(value.strip(), False) for value in subtitles if _key(value))
    # A source may repeat its subtitle in the title.
    once = {label.key: label for label in reversed(labels)}
    labels = [
        Label(_numbered(label.text), label.bracket) for label in reversed(once.values())
    ]
    words = _key(head).split()
    article = words[0] if words[1:] and words[0] in _ARTICLES else None
    return TitleReading(
        tuple(words[1:] if article else words), article, tuple(labels), whole, tagged
    )


def main_titles_agree(
    book: TitleReading,
    record: TitleReading,
    *,
    memberships: Memberships,
    series_names: Iterable[str],
    book_subtitle_needed: bool,
    for_series: bool,
) -> bool:
    """Whether the two titles are one book's, the ISBN being that book's own.

    `memberships` are the series the record states, `series_names` every
    series name the evidence gives this book. `book_subtitle_needed` refuses
    text only the record gives that may be a later book's, for an ISBN read off
    a printed page: "Harbour" beside "Harbour: The Lost Year". Only "A Novel", a
    series the evidence names, an edition, sales text or a tag may stand there.
    `for_series` refuses a title that names a series the record, stating
    others, does not: the title speaks against the record's list.
    """
    if (
        not book.main
        or book.main != record.main
        or (book.article and record.article and book.article != record.article)
        or max(len(book.labels), len(record.labels)) > _MAX_LABELS
        or work_title_has_variant_marker(book.whole)
        or work_title_has_variant_marker(record.whole)
    ):
        return False
    own, theirs = _only_on(book, record), _only_on(record, book)
    stated = frozenset(name_key(name) for name, _ in memberships)
    listed = frozenset(map(name_key, series_names)) | stated
    known = listed | _label_series(book) | _label_series(record)
    main = name_key(" ".join(book.main))
    if any(
        _numbers_change_places(left.text, right.text)
        for left in own
        for right in theirs
    ) or any(
        _another_book(label.text, main)
        for label in (*own, *theirs)
        if not (label.bracket and _a_volumes_series(label.text, memberships))
    ):
        return False
    if any(
        labels_number_two_volumes(label.text, f"{name}, Book {position}")
        for label in (*own, *theirs)
        for name, position in memberships
        if position is not None
    ) or any(
        labels_number_two_volumes(left.text, right.text)
        for left in own
        for right in record.labels
    ):
        return False
    subtitles = [_subtitles(labels, known) for labels in (own, theirs)]
    brackets = [_brackets(labels, listed) for labels in (own, theirs)]
    if (
        any(not _one_name(*pair) for pair in product(*subtitles))
        or any(not _one_name(*pair) for pair in product(*brackets))
        or (
            book_subtitle_needed
            and not all(
                _names_no_later_book(label, listed - {main}) for label in theirs
            )
        )
    ):
        return False
    if main in known and any((*subtitles, *brackets)):
        # "Tide Cycle" beside "Tide Cycle: The Salt Road" is the series, or its
        # first book, and not the book the longer title names.
        return False
    return not (
        for_series
        and stated
        and any(_names_a_series(label, known) - stated for label in own)
    )


def edition_title_agrees(
    title: str,
    edition: str,
    *,
    subtitles: tuple[str, ...] = (),
    memberships: Memberships,
    series_names: tuple[str, ...],
) -> bool:
    """Whether a source's title for an edition is this title, however it is
    written and whatever plain text stands around it (#3084).

    `main_titles_agree` grants proof, so it refuses where it cannot tell. Here
    a refusal says the edition is another book, so more is read as one title:
    an article filed last, a dash for a colon, a known series in front, a volume
    written "Vol. 2" or "2", and the words of a plain subtitle
    (`_PLAIN_SUBTITLE`). An omnibus, another volume, a study guide or a story
    told apart only by its subtitle is still another book.
    """
    if _every_word(title) == _every_word(edition):
        return True
    known = frozenset(
        map(name_key, (*series_names, *(name for name, _ in memberships)))
    )
    return any(
        main_titles_agree(
            _without_plain_subtitles(read_title(one, subtitles), known, memberships),
            _without_plain_subtitles(read_title(other), known, memberships),
            memberships=memberships,
            series_names=series_names,
            book_subtitle_needed=False,
            for_series=False,
        )
        for one, other in product(
            _ways_written(title, known), _ways_written(edition, known)
        )
    )


def _every_word(title: str) -> tuple[str, ...]:
    """Every word of a title in order but its article, in front or filed last,
    with a volume's number alone: "tide cycle 2" for "Tide Cycle, Vol. 02"."""
    words = _numbers_by_value(
        _MARKED_NUMBER.sub(r" \g<number> ", _article_first(title))
    )
    return tuple(words[1:] if words[1:] and words[0] in _ARTICLES else words)


def _numbers_by_value(text: str) -> list[str]:
    """The words of a text, each number as digits: "2" for "02", "two" and "II".
    An ordinal stays a word: "First Light" is not "One Light"."""
    return [
        str(int(number))
        if (
            word.isdecimal() or _CARDINAL.fullmatch(word) or roman_numeral(word.upper())
        )
        and (number := stated_number(word)) is not None
        else word
        for word in _key(text).split()
    ]


def _numbers_change_places(one: str, other: str) -> bool:
    """Whether two labels give the same words and numbers, the numbers in
    another order: "Year 2, Vol. 3" is not "Year 3, Vol. 2"."""
    words, others = _numbers_by_value(one), _numbers_by_value(other)
    return (
        words != others
        and [word for word in words if not word.isdecimal()]
        == [word for word in others if not word.isdecimal()]
        and sorted(words) == sorted(others)
    )


def _article_first(title: str) -> str:
    return _FILED_ARTICLE.sub(r"\g<article> \g<name>", title, count=1)


def _ways_written(title: str, known: frozenset[str]) -> tuple[str, ...]:
    """The title as it is, with a colon for a dash or for the mark before an
    edition or "A Novel", and with a known series or a volume's number in front
    put in brackets."""
    text = re.sub(r"\s+[-\u2013]\s+|\s*\u2014\s*", ": ", _article_first(title))
    # "The Salt Road / The Iron Gate" is two books in one volume.
    parts = re.split(r"\s*[,;/]\s*(?=[^,;/]*$)", text, maxsplit=1)
    if parts[1:] and _says_no_name(parts[1]):
        text = ": ".join(parts)
    ways = [title, text]
    front, colon, rest = text.partition(":")
    series = _names_a_series(Label(_numbered(front.strip()), True), known)
    if (
        colon
        and rest.strip()
        and (_MARKED_NUMBER.fullmatch(front.strip()) or (series and series <= known))
    ):
        ways.append(f"{rest.strip()} ({front.strip()})")
    return tuple(dict.fromkeys(ways))


def _without_plain_subtitles(
    title: TitleReading, known: frozenset[str], memberships: Memberships
) -> TitleReading:
    """The title without text `_another_book` refuses that only names a known
    series, gives the number the record gives, or is a plain subtitle. A title
    that is itself a series keeps the last:
    "Tide Cycle: Collected Tales" may be another book than "Tide Cycle"."""
    main = name_key(" ".join(title.main))
    positions = {
        volume_numbers_and_name(f"Book {position}")[0]
        for _, position in memberships
        if position is not None
    }

    def plain(label: Label) -> bool:
        if title_key(label.text) in GENERIC_SUBTITLES or (
            only_numbers_a_volume(label.text)
            and volume_numbers_and_name(label.text)[0] in positions
        ):
            return True
        whole = _WHOLE_SERIES.fullmatch(label.text.strip())
        if whole and name_key(whole["name"]) in known:
            return False
        return main not in known and (
            name_key(label.text) in known
            or (
                _another_book(label.text, main)
                and _COUNTED_SET.search(label.text) is None
                and not _another_book(_PLAIN_SUBTITLE.sub(" ", label.text), main)
            )
        )

    return replace(title, labels=tuple(x for x in title.labels if not plain(x)))


@dataclass(frozen=True, slots=True)
class AddedText:
    """What one title says beside another title of the same book (#3076)."""

    # Each series named, with the volume numbers given beside it.
    series: tuple[tuple[str, frozenset[str]], ...]
    # Text that names nothing else: neither a series, a kind of book, sales
    # text nor an ISBN. It may be a subtitle, and the title less it another
    # book's.
    own_words: tuple[str, ...]


def added_text(
    longer: str, shorter: str, series_names: tuple[str, ...]
) -> AddedText | None:
    """What `longer` adds to `shorter`, or None where that is not all that
    parts them: another name or article, an accent `shorter` leaves out, a word
    `shorter` has and `longer` lacks, an ISBN, an edition, or text that names
    another book (`main_titles_agree`).
    """
    more, less = read_title(longer), read_title(shorter)
    added = _only_on(more, less)
    if (
        more.article != less.article
        or not _accented_words(more) <= _accented_words(less)
        or _only_on(less, more)
        or (less.tagged and not more.tagged)
        or any(
            edition_named(label.text) or _ANOTHER_FORM.search(label.text)
            for label in added
        )
        or not main_titles_agree(
            more,
            less,
            memberships=(),
            series_names=series_names,
            book_subtitle_needed=False,
            for_series=False,
        )
    ):
        return None
    known = frozenset(map(name_key, series_names))
    series: list[tuple[str, frozenset[str]]] = []
    own_words: list[str] = []
    for label in added:
        if _says_no_name(label.text.strip()):
            named, story = _named_in_passing(label.text, known)
            series.extend((name, frozenset()) for name in named)
            own_words.extend([label.text] if story else ())
            continue
        names = _names_a_series(label, known)
        if names and (names <= known or _numbered_series(label.text) is not None):
            numbers = volume_numbers_and_name(label.text)[0]
            series.extend((name, numbers) for name in names)
        else:
            own_words.append(label.text)
    return AddedText(tuple(series), tuple(own_words))


def _named_in_passing(text: str, known: frozenset[str]) -> tuple[frozenset[str], bool]:
    """The known series that sales text or a kind of book names ("A Tide Cycle
    Novel"), and whether it holds other words that may be a series or a story
    ("The Last Adventure")."""
    words = f" {_key(text)} "
    named = frozenset(name for name in known if name and f" {name} " in words)
    kind = _KIND_OF_BOOK_NAMED.fullmatch(text.strip())
    if kind is None:
        sold = _RANK_OR_SCREEN.sub("", text) if marketing_copy(text) else ""
        return named, (
            _PLACED_IN_A_SERIES.search(sold) is not None
            or _numbered_series(sold.strip()) is not None
        )
    rest = f" {_key(kind['name'])} "
    for name in named:
        rest = rest.replace(f" {name} ", " ")
    return named, not _SALES_WORDS.issuperset(rest.split())


def _accented_words(title: TitleReading) -> frozenset[str]:
    """The words of the main title that carry an accent, which `main` drops."""
    return frozenset(
        word
        for word in re.findall(
            r"\w+", unicodedata.normalize("NFC", title.whole).casefold()
        )
        if word not in title.main and _key(word) in title.main
    )


def _only_on(one: TitleReading, other: TitleReading) -> tuple[Label, ...]:
    """The labels the other title does not also give."""
    given = {label.key for label in other.labels}
    return tuple(label for label in one.labels if label.key not in given)


def _one_name(one: str, other: str) -> bool:
    """Whether one text is a longer form of the other: "The Lost Year", "The
    Lost Year at Sea", but not "The Lost Year 2"."""
    shorter, longer = sorted((_key(one).split(), _key(other).split()), key=len)
    return (
        len(shorter) > 1
        and longer[: len(shorter)] == shorter
        and not any(map(_LATER_BOOK.fullmatch, longer[len(shorter) :]))
    )


def _names_no_later_book(label: Label, listed: frozenset[str]) -> bool:
    """Whether text beside a title cannot tell the author's next book from this
    one: "A Novel", a series the evidence names, an edition, sales text, a tag."""
    text = label.text.strip()
    named = _names_a_series(label, listed)
    return (
        title_key(text) in GENERIC_SUBTITLES
        or _BARE_TAG.fullmatch(text) is not None
        or edition_named(text)
        or marketing_copy(text)
        or bool(named and named <= listed)
        or (
            _KIND_OF_BOOK.fullmatch(_key(text)) is not None
            and any(name and f" {name} " in f" {_key(text)} " for name in listed)
        )
    )


def _a_volumes_series(text: str, memberships: Memberships) -> bool:
    """Whether a label is only the name of a series the record numbers this
    book in, so "(Tide Cycle Trilogy)" names no set of books."""
    return any(
        position is not None and name_key(name) == name_key(text)
        for name, position in memberships
    )


def _another_book(text: str, main: str) -> bool:
    """Whether text beside a title names another book than the title does:
    one of the closed words, or a volume number that belongs to no series but
    the title itself ("Volume One", "2", "Book 2 of the Glass Harbour")."""
    said = _WHOLE_TEXT.sub("", title_key(text))
    if _ANOTHER_BOOK.search(said) is not None:
        return True
    volumes, name = volume_numbers_and_name(text)
    if not volumes:
        return _SEVERAL_WORKS.search(said) is not None
    return (
        name <= frozenset(main.split())
        and _BARE_TAG.fullmatch(text.strip()) is None
        and not edition_named(text)
    )


def _label_series(title: TitleReading) -> frozenset[str]:
    return frozenset(
        name for label in title.labels for name in _names_a_series(label, frozenset())
    )


def _names_a_series(label: Label, known: frozenset[str]) -> frozenset[str]:
    """The series a label names: a name with a volume number, a known series'
    name, or a bare name in brackets."""
    text = label.text.strip()
    if _says_no_name(text):
        return frozenset()
    found = _numbered_series(text)
    if found is not None:
        key, marked = found
        if key and (marked or label.bracket or key in known):
            return frozenset({key})
    key = name_key(text)
    return frozenset({key}) if label.bracket or key in known else frozenset()


def _numbered_series(text: str) -> tuple[str, bool] | None:
    """The series a label numbers, and whether a word or "#" says so."""
    found = _SERIES_THEN_NUMBER.fullmatch(text) or _NUMBER_THEN_SERIES.fullmatch(text)
    if found is None:
        return None
    return name_key(found["series"]), found["marker"] is not None


@lru_cache(maxsize=256)
def _says_no_name(text: str) -> bool:
    return (
        title_key(text) in GENERIC_SUBTITLES
        or _BARE_TAG.fullmatch(text) is not None
        or edition_named(text)
        or marketing_copy(text)
        or _KIND_OF_BOOK.fullmatch(_key(text)) is not None
    )


def _subtitles(labels: tuple[Label, ...], known: frozenset[str]) -> tuple[str, ...]:
    """The labels after a colon that say more than a series or a kind of book."""
    return tuple(
        label.text
        for label in labels
        if not label.bracket
        and not _says_no_name(label.text)
        and not _names_a_series(label, known)
    )


def _brackets(labels: tuple[Label, ...], known: frozenset[str]) -> tuple[str, ...]:
    """The bracketed labels that name no known series and give no number."""
    return tuple(
        label.text
        for label in labels
        if label.bracket
        and not _says_no_name(label.text)
        and name_key(label.text) not in known
        and not volume_numbers_and_name(label.text)[0]
    )


__all__ = [
    "AddedText",
    "Label",
    "Memberships",
    "TitleReading",
    "added_text",
    "main_titles_agree",
    "name_key",
    "read_title",
    "series_key",
    "titled_series_first",
]
