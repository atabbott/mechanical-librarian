"""Differences that say nothing about a book change nothing Automatic decides.

Each test draws made-up books from fixed seeds, changes one thing that should
not matter, and decides again through the real source adapters. The seeds are
books that an earlier build decided differently, or that are one independent
source short of a write.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Callable
from dataclasses import fields, replace
from functools import cache
from pathlib import Path
from typing import Any, cast

import pytest

from tests.support.decision_books import (
    Book,
    Connection,
    Decided,
    Record,
    Value,
    decide,
    generated_book,
    policy_profile,
    report_for,
)
from tests.support.owner_values import OwnerStore

AUDIOBOOKS = (5, 34, 41, 80, 140, 418, 459, 471, 495, 496, 583, 816, 883, 1598)
EBOOKS = (
    *(0, 3, 14, 289, 346, 455, 1202, 2654, 2670, 2881, 3176, 4035, 4737, 7316),
    *(7633, 7945, 8809, 9031),
)
# Books that hold an apostrophe and decided otherwise beside the other one.
APOSTROPHES = (
    *(("audiobook", seed) for seed in (1, 9, 27, 29, 39, 43)),
    *(("ebook", seed) for seed in (18, 31, 84, 89, 2881, 7945, 8809, 9031)),
)
BOOKS = tuple(
    pytest.param(media, seed, id=f"{media}-{seed}")
    for media, seeds in (("audiobook", AUDIOBOOKS), ("ebook", EBOOKS))
    for seed in seeds
)
WRITTEN = (
    ("audiobook", 459),
    ("audiobook", 496),
    ("ebook", 0),
    ("ebook", 14),
)


# Not prose: no library or source spells these with other accents or spaces.
_EXACT = {"number", "date", "first_published", "isbn", "asin", "minutes", "language"}
_EXACT_FIELDS = {"publishedDate", "publishedYear", "isbn", "asin", "language"}


def _text(name: str, value: Any, change: Callable[[str], str]) -> Any:
    """The field `name` with `change` made to its text, a series' position aside."""
    if name in _EXACT or name in _EXACT_FIELDS or value is None:
        return value
    if isinstance(value, str):
        return change(value)
    if name == "series":
        return tuple((change(series), position) for series, position in value)
    return tuple(change(member) for member in value)


def _in_library(change: Callable[[str], str]) -> Callable[[Book], Book]:
    return lambda book: replace(
        book,
        current=tuple(
            (name, _text(name, value, change)) for name, value in book.current
        ),
    )


def _records(book: Book, change: Callable[[Connection], Connection]) -> Book:
    return replace(book, sources=tuple(change(source) for source in book.sources))


def _at_sources(change: Callable[[str], str]) -> Callable[[Book], Book]:
    def respelt(record: Record) -> Record:
        return replace(
            record,
            **{
                item.name: _text(item.name, getattr(record, item.name), change)
                for item in fields(record)
            },
        )

    return lambda book: _records(
        book,
        lambda source: replace(source, records=tuple(map(respelt, source.records))),
    )


def _in_file(change: Callable[[str], str]) -> Callable[[Book], Book]:
    return lambda book: replace(
        book,
        stated=tuple((kind, change(text), role) for kind, text, role in book.stated),
    )


def _separate_accents(text: str) -> str:
    return unicodedata.normalize("NFD", text)


def _doubled_spaces(text: str) -> str:
    return text.replace(" ", "  ")


def _no_break_spaces(text: str) -> str:
    return text.replace(" ", "\u00a0")


def _spaces_around(text: str) -> str:
    return f" {text}\u00a0"


def _curly_apostrophes(text: str) -> str:
    return text.replace("'", "\u2019")


def _straight_apostrophes(text: str) -> str:
    return text.replace("\u2019", "'")


def _reversed_sources(book: Book) -> Book:
    return replace(book, sources=book.sources[::-1])


def _reversed_records(book: Book) -> Book:
    return _records(book, lambda source: replace(source, records=source.records[::-1]))


def _renamed_sources(book: Book) -> Book:
    names = [f"source_{index}" for index in range(len(book.sources), 0, -1)]
    return replace(
        book,
        sources=tuple(
            replace(source, name=name)
            for source, name in zip(book.sources, names, strict=True)
        ),
    )


HARMLESS = {
    "sources_reversed": _reversed_sources,
    "records_reversed": _reversed_records,
    "sources_renamed": _renamed_sources,
    "library_separate_accents": _in_library(_separate_accents),
    "library_doubled_spaces": _in_library(_doubled_spaces),
    "library_no_break_spaces": _in_library(_no_break_spaces),
    "source_separate_accents": _at_sources(_separate_accents),
    "source_doubled_spaces": _at_sources(_doubled_spaces),
    "source_no_break_spaces": _at_sources(_no_break_spaces),
    "source_spaces_around": _at_sources(_spaces_around),
    "file_separate_accents": _in_file(_separate_accents),
}


@cache
def _decided(media: str, seed: int) -> tuple[Book, Decided]:
    book = generated_book(seed, media)
    return book, decide(book)


def _after(book: Book, written: dict[str, object]) -> Book:
    """The book once Audiobookshelf holds what was written."""
    current = dict(book.current)
    for name, value in written.items():
        if name == "series":
            current[name] = tuple(
                (item["name"], item["sequence"])
                for item in cast("list[dict[str, Any]]", value)
            )
        else:
            current[name] = cast(
                "Value", tuple(value) if isinstance(value, list) else value
            )
    return replace(book, current=tuple(current.items()))


def test_every_book_has_something_written() -> None:
    """A book nothing is written to would pass most tests here."""
    assert all(_decided(*book.values)[1].written() for book in BOOKS)


@pytest.mark.parametrize("change", HARMLESS.values(), ids=HARMLESS.keys())
@pytest.mark.parametrize(("media", "seed"), BOOKS)
def test_a_harmless_difference_changes_no_decision(
    media: str, seed: int, change: Callable[[Book], Book]
) -> None:
    book, decided = _decided(media, seed)

    assert decide(change(book)).fields == decided.fields


def _whichever_apostrophe(decided: Decided) -> dict[str, tuple[object, ...]]:
    """What is decided, with every apostrophe straight: an empty field takes
    the form its source states."""
    return {
        name: (
            field.disposition,
            field.destination,
            field.reason,
            field.writes,
            _straight_apostrophes(json.dumps(field.value, ensure_ascii=False)),
        )
        for name, field in decided.fields.items()
    }


@pytest.mark.parametrize("change", [_curly_apostrophes, _straight_apostrophes])
@pytest.mark.parametrize("where", [_in_library, _at_sources, _in_file])
@pytest.mark.parametrize(("media", "seed"), APOSTROPHES)
def test_the_other_apostrophe_changes_no_decision(
    media: str,
    seed: int,
    where: Callable[[Callable[[str], str]], Callable[[Book], Book]],
    change: Callable[[str], str],
) -> None:
    book, decided = _decided(media, seed)

    assert _whichever_apostrophe(decide(where(change)(book))) == _whichever_apostrophe(
        decided
    )


@pytest.mark.parametrize(("media", "seed"), BOOKS)
def test_the_same_source_connected_twice_adds_no_support(media: str, seed: int) -> None:
    book, decided = _decided(media, seed)
    first = next(source for source in book.sources if source.records)
    twice = replace(
        book, sources=(*book.sources, replace(first, name=f"{first.name}_again"))
    )

    assert decide(twice).fields == decided.fields


@pytest.mark.parametrize(("media", "seed"), BOOKS)
def test_what_was_written_is_not_written_again(media: str, seed: int) -> None:
    """Another field may follow from what was written; the same one may not."""
    book, decided = _decided(media, seed)
    written = decided.written()
    again = decide(_after(book, written)).written()

    assert not again.keys() & written.keys()


def _about_to_write(store: OwnerStore) -> set[str]:
    """The fields Automatic has a write waiting for on the current case."""
    return {
        str(document["destination"])
        for document in map(
            json.loads,
            store.repository.pending_field_effect_case_decision_documents(
                store.case.review_case_id
            ),
        )
        if str(document.get("schema_version", "")).startswith("automatic")
        and document["outcome"] == "candidate"
    }


@pytest.mark.parametrize(("media", "seed"), WRITTEN)
def test_a_value_the_owner_kept_is_never_written_over(
    tmp_path: Path, media: str, seed: int
) -> None:
    """The answer holds though Automatic was about to write, and whatever the
    sources state later."""
    book, decided = _decided(media, seed)
    store = OwnerStore(tmp_path, None)
    store.activate(policy_profile(book), decided.report.target.library)
    store.publish(decided.report)
    kept = _about_to_write(store)
    assert kept, "Automatic has nothing to write, so the answer proves nothing"
    for name in sorted(kept):
        store.decide("keep_current", destination=name)
    assert not _about_to_write(store) & kept

    for later in (
        _at_sources(lambda text: f"{text} Revised")(book),
        replace(book, sources=book.sources[:-1]),
    ):
        store.publish(report_for(later))
        assert not _about_to_write(store) & kept
