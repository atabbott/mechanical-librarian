"""Differences that say nothing about a book change nothing Automatic decides.

Each test draws made-up books from fixed seeds, changes one thing that should
not matter, and decides again through the real source adapters. The seeds are
books that an earlier build decided differently, and a few that write a lot.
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

from mechanical_librarian.domain.field_value_comparison import values_match
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    TargetDestination,
    TargetFieldState,
    TargetSeries,
)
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

AUDIOBOOKS = (34, 41, 140, 418, 459, 471, 495, 496, 583, 816, 883, 1598)
EBOOKS = (0, 3, 14, 346, 455, 1202, 2654, 2670, 3176, 4035, 4737, 7316)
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


def _text(value: Any, change: Callable[[str], str]) -> Any:
    """`value` with `change` made to every text in it, series numbers aside."""
    if isinstance(value, str):
        return change(value)
    if isinstance(value, tuple):
        if len(value) == 2 and (
            value[1] is None or (isinstance(value[1], str) and value[1].isdigit())
        ):
            return change(value[0]), value[1]
        return tuple(_text(member, change) for member in value)
    return value


# Identifiers and dates are not prose: no library or source spells them so.
_EXACT = {"number", "date", "first_published", "isbn", "asin", "minutes"}
_EXACT_FIELDS = {"publishedDate", "publishedYear", "isbn", "asin"}


def _in_library(change: Callable[[str], str]) -> Callable[[Book], Book]:
    return lambda book: replace(
        book,
        current=tuple(
            (name, value if name in _EXACT_FIELDS else _text(value, change))
            for name, value in book.current
        ),
    )


def _records(book: Book, change: Callable[[Connection], Connection]) -> Book:
    return replace(book, sources=tuple(change(source) for source in book.sources))


def _at_sources(change: Callable[[str], str]) -> Callable[[Book], Book]:
    def respelt(record: Record) -> Record:
        return replace(
            record,
            **{
                item.name: _text(getattr(record, item.name), change)
                for item in fields(record)
                if item.name not in _EXACT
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


def _typed(name: str, value: Any) -> Any:
    if name == "series":
        return tuple(TargetSeries(item["name"], item["sequence"]) for item in value)
    return tuple(value) if isinstance(value, list) else value


def _written(decided: Decided) -> dict[str, object]:
    """Each value Automatic writes; one equal to the library's changes nothing."""
    current = {
        item.destination.value: item.value
        for item in decided.report.target.fields
        if item.state is TargetFieldState.VALUE
    }
    return {
        name: value
        for name, value in decided.written().items()
        if name not in current
        or not values_match(TargetDestination(name), current[name], _typed(name, value))
    }


def _after(book: Book, written: dict[str, object]) -> Book:
    """The book once Audiobookshelf holds what was written."""
    current = dict(book.current)
    for name, value in written.items():
        if name == "series":
            members = tuple(
                (item["name"], item["sequence"])
                for item in cast("list[dict[str, Any]]", value)
            )
            # Audiobookshelf keeps one series for an ebook.
            current[name] = members[:1] if book.media == "ebook" else members
        else:
            current[name] = cast(
                "Value", tuple(value) if isinstance(value, list) else value
            )
    return replace(book, current=tuple(current.items()))


def test_most_of_the_books_have_something_written() -> None:
    """Books nothing is written to would pass every test here."""
    written = [bool(_written(_decided(*book.values)[1])) for book in BOOKS]

    assert sum(written) >= 20


@pytest.mark.parametrize("change", HARMLESS.values(), ids=HARMLESS.keys())
@pytest.mark.parametrize(("media", "seed"), BOOKS)
def test_a_harmless_difference_changes_nothing_written(
    media: str, seed: int, change: Callable[[Book], Book]
) -> None:
    book, decided = _decided(media, seed)

    assert _written(decide(change(book))) == _written(decided)


@pytest.mark.parametrize(("media", "seed"), BOOKS)
def test_the_same_source_connected_twice_adds_no_support(media: str, seed: int) -> None:
    book, decided = _decided(media, seed)
    first = book.sources[0]
    twice = replace(
        book, sources=(*book.sources, replace(first, name=f"{first.name}_again"))
    )

    assert _written(decide(twice)).items() <= _written(decided).items()


@pytest.mark.parametrize(("media", "seed"), BOOKS)
def test_what_was_written_is_not_written_again(media: str, seed: int) -> None:
    """Another field may follow from what was written; the same one may not."""
    book, decided = _decided(media, seed)
    written = _written(decided)
    again = _written(decide(_after(book, written)))

    assert not again.keys() & written.keys()


def _automatic_store(root: Path, book: Book, decided: Decided) -> OwnerStore:
    """The real store under the book's own policy, with automatic writes on."""
    store = OwnerStore(root, None)
    profile, library = policy_profile(book), decided.report.target.library
    store.resolved = resolve_policy(profile, library)
    store.repository.enter_shadow_preview(1, ())
    store.repository.create_metadata_policy_draft(profile.canonical_json)
    store.repository.activate_metadata_policy(
        profile.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        ((library, store.resolved.resolved_id, store.resolved.canonical_json),),
        2,
        expected_active_generation=1,
    )
    store.repository.activate_qualified_automatic(3)
    return store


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
    store = _automatic_store(tmp_path, book, decided)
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
