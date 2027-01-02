"""One series the evidence agrees on, for an empty series field (#1746, #1748).

The proposal set offers whole lists of series, and leaves the choice to the
owner when the lists differ or when the title already holds the series name.
This module looks at the single series inside the lists instead. It names one
when independent sources agree on its name and number, or when one source gives
it and the book's own title names it (ADR-0097, the agreed series amendment).

It chooses a series and never writes one: the rich preview fills the field
with an offered list that starts with it. The records that may count, and every
refusal of a collection, a part, a translation or an author's grouping, are
`domain/proven_record.py`'s.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from math import isfinite
from typing import Final, Literal

from mechanical_librarian.domain.dropped_volume import stated_number
from mechanical_librarian.domain.edition_words import DRAMATIZED, edition_kind
from mechanical_librarian.domain.field_value_comparison import (
    without_format_characters,
)
from mechanical_librarian.domain.letter_case import roman_numeral
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    TargetDestination,
    TargetFieldState,
    TargetSeries,
    field_evidence_providers,
)
from mechanical_librarian.domain.proposal_set import (
    ONE_WITNESS,
    LevelEvidence,
    bibliographic_tokens,
    series_from_claims,
    series_name_equivalence_key,
)
from mechanical_librarian.domain.proven_record import (
    Record,
    book_titles,
    names_collection,
    proven_record_refusal,
    record_contradicts_book,
    says_several_books,
)

_APOSTROPHES: Final = str.maketrans("", "", "'\u2018\u2019\u02bc`")
_WHOLE_NUMBER: Final = re.compile(r"[0-9]{1,4}(?:\.0{1,2})?")
# What parts a title's own name from the words beside it.
_TITLE_PARTS: Final = re.compile(r"[:()\[\]]|\s[-\u2013\u2014]\s")
# The words a title puts between a series name and its number.
_POSITION_WORDS: Final = frozenset(
    "book no number part saga series the trilogy vol volume".split()
)
# Number words `stated_number` does not read, and a number that is not whole.
_OTHER_NUMBER: Final = re.compile(
    r"(?:(?:thir|four|fif|six|seven|eigh|nine)teenth|eleventh|twel(?:f|v)th"
    r"|(?:twen|thir|for|fif|six|seven|eigh|nine)t(?:y|ieth)"
    r"|hundred|thousand|zero)"
)
_NOT_WHOLE: Final = re.compile(
    r"[0-9]\s*[.,/\u2044]\s*(?!0+(?![0-9]))[0-9]|\band\s+a\s+(?:half|quarter)\b",
    re.IGNORECASE,
)
# A year a title gives, as an award does; no series number reaches it.
_YEAR: Final = re.compile(r"(?:1[5-9]|20)[0-9]{2}")
_ORDINAL: Final = re.compile(r"([0-9]{1,4})(?:st|nd|rd|th)")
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
_AUTHOR_UNIVERSE: Final = re.compile(r"(?:verse|universe)$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class AgreedSeries:
    """The series, what makes it stand out, and the records that give it."""

    key: str
    number: Decimal
    basis: Literal["sources_agree", "title_names_series"]
    records: tuple[Record, ...]

    def references(self) -> tuple[str, ...]:
        """The series claims of every record that gives it."""
        return tuple(
            sorted(
                {
                    claim.reference
                    for _, candidate in self.records
                    for claim in _series_claims(candidate)
                }
            )
        )

    def leads(self, offered: tuple[TargetSeries, ...]) -> bool:
        """Whether a list starts with this series at this number."""
        return (
            bool(offered)
            and _key(offered[0].name) == self.key
            and _number(offered[0].sequence) == self.number
        )


def agreed_series(
    report: MetadataReport,
    level: LevelEvidence | None = None,
    *,
    main_title: bool = True,
) -> AgreedSeries | None:
    """The one series the report's evidence agrees on, or None.

    A source counts once however many of its records give the series. A record
    that contradicts the book, and that the book's own identifier did not find,
    is no witness; giving this very series and number, it refuses the fill
    (ADR-0070, amendment 1). Without ``main_title`` no record is proven only by
    its main title and authors (#3075).
    """
    given: dict[str, list[tuple[str, TargetSeries, Record]]] = {}
    contradicted: list[tuple[TargetSeries, Record]] = []
    for witness, record, listed, counts in _listed(report, level):
        for series in listed:
            if counts:
                given.setdefault(_key(series.name), []).append(
                    (witness, series, record)
                )
            else:
                contradicted.append((series, record))
    # The book's own titles say its number. While the owner's link stands that
    # is the linked work's, and the file's title, which may name another book,
    # counts only where it says the same (ADR-0104, #2893).
    own = book_titles(report)
    title = _target_text(report, TargetDestination.TITLE)
    link = report.owner_link
    naming = (title, *own) if link is not None and link.stands else (title,)
    witnesses = {key: {row[0] for row in rows} for key, rows in given.items()}
    named: list[AgreedSeries] = []
    for key, rows in given.items():
        number = _one_number(series for _, series, _ in rows)
        names = frozenset(
            _bare_name(bibliographic_tokens(_plain(series.name)))
            for _, series, _ in rows
        )
        if (
            number is None
            or any(_read_title(text, names).numbers - {number} for text in own)
            or any(
                _key(series.name) == key and _number(series.sequence) == number
                for series, _ in contradicted
            )
        ):
            continue
        numbered = tuple(row for row in rows if row[1].sequence is not None)
        records = tuple(dict.fromkeys(record for *_, record in numbered))
        if _refused(report, records, numbered[0][1], level, main_title):
            continue
        if len({witness for witness, *_ in numbered}) >= 2 and all(
            len(witnesses[key]) > len(others)
            for other, others in witnesses.items()
            if other != key
        ):
            return AgreedSeries(key, number, "sources_agree", records)
        if any(
            read.beside and not read.numbers - {number}
            for read in (_read_title(text, names) for text in naming)
        ):
            named.append(AgreedSeries(key, number, "title_names_series", records))
    return named[0] if len(named) == 1 else None


def title_gives_another_number(report: MetadataReport, series: TargetSeries) -> bool:
    """Whether the book's own title names this series with another number.

    Its own title is the linked work's while the owner's link stands.
    """
    if not (series.sequence or "").strip():
        return False
    names = frozenset({_bare_name(bibliographic_tokens(_plain(series.name)))})
    return any(
        _read_title(text, names).numbers - {_number(series.sequence)}
        for text in book_titles(report)
    )


def source_title_gives_another_number(
    report: MetadataReport,
    offered: tuple[TargetSeries, ...],
    level: LevelEvidence | None,
) -> bool:
    """Whether a record that may be this book names an offered series with
    another number in its title, as "Glass Harbour (Tide Cycle Book 3)" does
    beside Tide Cycle #2 (#3097). It need not list the series itself."""
    titles = [
        text
        for provider in field_evidence_providers(report)
        for candidate in (
            provider.candidates if level is None else level.candidates(provider)
        )
        if not record_contradicts_book(report, provider, candidate, level)
        for text in _titles(candidate)
    ]
    return any(
        _read_title(
            text,
            frozenset({_bare_name(bibliographic_tokens(_plain(series.name)))}),
        ).numbers
        - {_number(series.sequence)}
        for series in offered
        if (series.sequence or "").strip()
        for text in titles
    )


def title_hides_another_book(report: MetadataReport, current: str, new: str) -> bool:
    """Whether a new title drops the words that leave the series to the owner:
    those of a volume of several books, or of an ebook's other edition (#3097).

    They matter while the series is empty and a source gives one: once the title
    is written nothing else says that the series may be another book's.
    """
    return (
        any(
            field.destination is TargetDestination.SERIES
            and field.state is not TargetFieldState.VALUE
            for field in report.target.fields
        )
        and any(
            _series_claims(candidate)
            for provider in field_evidence_providers(report)
            for candidate in provider.candidates
        )
        and any(
            says(current) and not says(new)
            for says in (
                says_several_books,
                *(() if report.audio is not None else (names_other_edition,)),
            )
        )
    )


def names_other_edition(name: str) -> bool:
    """Whether a series name says it lists a dramatised, adapted or split
    edition of the books, by closed words alone (ADR-0119, #3074)."""
    return _DRAMATISED.search(name) is not None or any(
        _EDITION_LABEL.search(label) is not None or edition_kind(label) == DRAMATIZED
        for label in _LABEL_PARTS.split(name)[1:]
    )


def numbers_book_within_itself(
    report: MetadataReport, offered: tuple[TargetSeries, ...]
) -> bool:
    """Whether a list of several makes the book number 1 of a series with the
    book's own name (ADR-0119, #3074).

    That is the first book of a series named after it, or a volume of several
    parts numbered as its first part. Nothing in a list tells them apart.
    """
    own = {
        _key(name)
        for title in book_titles(report)
        for name in (title, _TITLE_PARTS.split(title)[0])
        # A title may open with a bracket: "(Un)Spoken".
        if name.strip()
    }
    return any(
        _number(series.sequence) == 1 and _key(series.name) in own for series in offered
    )


def lists_numbered_apart(
    records: tuple[Record, ...], offered: tuple[TargetSeries, ...]
) -> bool:
    """Whether a cited record gives a series of the list, by its full name,
    another number than the list does (ADR-0119, #3074).

    Two records' lists are read as one where their names differ by "Trilogy"
    or "Series" alone, so a list that holds both names can join two records
    that number them the other way round.
    """
    given = {(_full(item.name), item.sequence) for item in offered}
    return len({_key(item.name) for item in offered}) < len(offered) and any(
        (_full(item.name), item.sequence) not in given
        for _, candidate in records
        for item in series_from_claims(_series_claims(candidate)) or ()
    )


def _full(name: str) -> tuple[str, ...]:
    """A name's words, "Trilogy" and "Series" kept, a leading "The" not."""
    words = bibliographic_tokens(_plain(name))
    return words[1:] if len(words) > 1 and words[0] == "the" else words


def _listed(
    report: MetadataReport, level: LevelEvidence | None
) -> Iterable[tuple[str, Record, tuple[TargetSeries, ...], bool]]:
    """Each record's source, the series it lists, and whether it may be this book."""
    for provider in field_evidence_providers(report):
        authority = provider.authority or "unknown"
        for candidate in (
            provider.candidates if level is None else level.candidates(provider)
        ):
            listed = series_from_claims(_series_claims(candidate))
            if listed:
                yield (
                    ONE_WITNESS.get(authority, authority),
                    (provider, candidate),
                    listed,
                    not record_contradicts_book(report, provider, candidate, level),
                )


def _series_claims(candidate: ProviderCandidate) -> tuple[ProviderClaim, ...]:
    return tuple(
        claim
        for claim in candidate.claims
        if claim.scope is ClaimScope.WORK
        and claim.kind in {ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE}
    )


def _refused(
    report: MetadataReport,
    records: tuple[Record, ...],
    series: TargetSeries,
    level: LevelEvidence | None,
    main_title: bool,
) -> bool:
    return (
        _AUTHOR_UNIVERSE.search(series.name) is not None
        or any(
            names_collection(text)
            for _, candidate in records
            for text in _titles(candidate)
        )
        or proven_record_refusal(
            report,
            records,
            "series",
            level=level,
            offered=(series,),
            main_title=main_title,
        )
        is not None
    )


def _target_text(report: MetadataReport, destination: TargetDestination) -> str:
    return next(
        (
            field.value
            for field in report.target.fields
            if field.destination is destination
            and field.state is TargetFieldState.VALUE
            and type(field.value) is str
        ),
        "",
    )


def _titles(candidate: ProviderCandidate) -> tuple[str, ...]:
    return tuple(
        claim.value
        for claim in candidate.claims
        if claim.kind in {ClaimKind.TITLE, ClaimKind.SUBTITLE}
        and claim.state is FieldState.VALID
        and type(claim.value) is str
    )


def _plain(name: str) -> str:
    """The name without its apostrophes, unless it is nothing but them."""
    return name.translate(_APOSTROPHES).strip() or name


def _key(name: str) -> str:
    return series_name_equivalence_key(_plain(name))


def _number(sequence: str | None) -> Decimal | None:
    """A whole number by value; None for no number and for any other text."""
    text = (sequence or "").strip()
    return Decimal(text) if _WHOLE_NUMBER.fullmatch(text) else None


def _one_number(given: Iterable[TargetSeries]) -> Decimal | None:
    """The one whole number a series is given; a missing number is no vote."""
    stated = {
        _number(series.sequence) for series in given if (series.sequence or "").strip()
    }
    return stated.pop() if len(stated) == 1 else None


@dataclass(frozen=True, slots=True)
class _TitleReading:
    """What a title says of a series: whether it names it beside the book's own
    title, and every number it puts by it (None for one that cannot be read)."""

    beside: bool = False
    numbers: frozenset[Decimal | None] = frozenset()


def _read_title(title: str, names: frozenset[tuple[str, ...]]) -> _TitleReading:
    """Read one title for a series, by any of its spellings.

    The first part is the book's own title. It names the series beside itself
    only as "Saga 3: Own Title"; a series name inside the own title does not.
    Numbers count in every part that is not the plain own title, so one the
    title may mean for something else also leaves the series to the owner.
    """
    parts = tuple(
        part
        for part in _TITLE_PARTS.split(title.translate(_APOSTROPHES))
        # A direction mark left after a bracket is no part of a title.
        if without_format_characters(part).strip()
    )
    outside = tuple(_without_name(part, names) for part in parts)
    if all(words is None for words in outside):
        return _TitleReading()
    if any(words is not None for words in outside[1:]):
        own = bibliographic_tokens(parts[0])
        read = parts if outside[0] is not None else parts[1:]
        return _TitleReading(_bare_name(own) not in names, _numbers(read, names))
    lead = tuple(word for word in outside[0] or () if word)
    return _TitleReading(
        len(parts) > 1
        and any(_is_number(word) for word in lead)
        and all(_is_number(word) or word in _POSITION_WORDS for word in lead),
        _numbers(parts, names),
    )


def _bare_name(words: tuple[str, ...]) -> tuple[str, ...]:
    """A name's words without the decorations `series_name_equivalence_key` drops."""
    words = words[1:] if len(words) > 1 and words[0] == "the" else words
    return (
        words[:-1] if len(words) > 1 and words[-1] in {"series", "trilogy"} else words
    )


def _without_name(
    part: str, names: frozenset[tuple[str, ...]]
) -> tuple[str, ...] | None:
    """The part's words with the series name marked "", or None without it."""
    words = bibliographic_tokens(part)
    return next(
        (
            (*words[:index], "", *words[index + len(name) :])
            for name in sorted(names, key=len, reverse=True)
            for index in range(len(words) - len(name) + 1)
            if name and words[index : index + len(name)] == name
        ),
        None,
    )


def _numbers(
    parts: tuple[str, ...], names: frozenset[tuple[str, ...]]
) -> frozenset[Decimal | None]:
    found: set[Decimal | None] = set()
    for part in parts:
        if _NOT_WHOLE.search(part) is not None:
            found.add(None)
        words = _without_name(part, names) or bibliographic_tokens(part)
        for before, word in zip(("", *words), words, strict=False):
            # One letter is a numeral only where a number is expected.
            if (
                len(word) == 1
                and word.isalpha()
                and before not in _POSITION_WORDS | {""}
            ):
                continue
            if _is_number(word) and _YEAR.fullmatch(word) is None:
                found.add(_word_number(word))
    return frozenset(found)


def _is_number(word: str) -> bool:
    if any(letter.isnumeric() for letter in word) or _OTHER_NUMBER.fullmatch(word):
        return True
    # `stated_number` reads any run of the letters i, v, x, l, c, d and m.
    return stated_number(word) is not None and (
        roman_numeral(word.upper()) or not set(word) <= set("ivxlcdm")
    )


def _word_number(word: str) -> Decimal | None:
    ordinal = _ORDINAL.fullmatch(word)
    stated = stated_number(word if ordinal is None else ordinal[1])
    # A run of digits past a float's range is no number a series has.
    return Decimal(int(stated)) if stated is not None and isfinite(stated) else None


__all__ = [
    "AgreedSeries",
    "agreed_series",
    "source_title_gives_another_number",
    "title_gives_another_number",
    "title_hides_another_book",
]
