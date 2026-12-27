"""All provider title ingresses retain the same claim-local rejection precedence."""

from __future__ import annotations

import unicodedata
from collections.abc import Callable
from itertools import permutations
from typing import Any

import pytest

from mechanical_librarian.adapters.providers import (
    audible_catalog_metadata,
    audiosilo_metadata,
    audnexus_metadata,
    google_books_metadata,
    hardcover_metadata,
    inventaire_metadata,
    itunes_search_metadata,
    open_library_metadata,
)
from mechanical_librarian.adapters.providers.visible_text import projected_description
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
)

ADAPTER_FIELDS = (
    google_books_metadata._field,
    open_library_metadata._field,
    hardcover_metadata._field,
    inventaire_metadata._field,
    audnexus_metadata._field,
    audible_catalog_metadata._field,
    audiosilo_metadata._field,
    itunes_search_metadata._field,
)


@pytest.mark.parametrize("field", ADAPTER_FIELDS)
@pytest.mark.parametrize("kind", [ClaimKind.TITLE, ClaimKind.SUBTITLE])
@pytest.mark.parametrize(
    "value,state",
    [
        (None, FieldState.ABSENT),
        (123, FieldState.MALFORMED),
        ("", FieldState.MALFORMED),
        ("title \x1f", FieldState.MALFORMED),
        ("Example\u200b Book", FieldState.MALFORMED),
        ("\u200b", FieldState.MALFORMED),
        # A spelling mark is kept as spelled; marks alone show nothing (#2581).
        ("\u2060", FieldState.MALFORMED),
        ("\u200d\u00ad", FieldState.MALFORMED),
        ("Example\x00\u200bBook", FieldState.MALFORMED),
        ("/home/person/private\u200b", FieldState.MALFORMED),
        ("Bearer secret\u200b", FieldState.MALFORMED),
        ("x" * 512 + "\u200b", FieldState.OVERSIZED),
        ("/home/person/" + "x" * 512 + "\x00\u200b", FieldState.OVERSIZED),
        ("Café — 日本語!", FieldState.VALID),
        ("Cafe\u0301", FieldState.VALID),
        ("Different Title", FieldState.VALID),
        ("Example\u2060Book", FieldState.VALID),
        ("\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645", FieldState.VALID),
        ("Donau\u00addampf\u00adschiff", FieldState.VALID),
    ],
)
def test_provider_title_ingress_precedence(
    field: Callable[[ClaimKind, object], tuple[FieldState, str | None]],
    kind: ClaimKind,
    value: object,
    state: FieldState,
) -> None:
    # Private ingress is the contract: every adapter's claim builder calls it.
    read = unicodedata.normalize("NFC", value) if type(value) is str else None
    assert field(kind, value) == (state, read if state is FieldState.VALID else None)


@pytest.mark.parametrize("field", ADAPTER_FIELDS)
@pytest.mark.parametrize(
    "kind",
    [ClaimKind.TITLE, ClaimKind.CREATOR, ClaimKind.PUBLISHER, ClaimKind.DESCRIPTION],
)
def test_blank_space_around_a_stated_value_is_not_part_of_it(
    field: Callable[[ClaimKind, object], tuple[FieldState, str | None]],
    kind: ClaimKind,
) -> None:
    """A stray, doubled or no-break space loses nothing (#2637, #2670)."""
    for stated in (" Lucy Ng ", "Lucy Ng\r\n", "\u00a0Lucy Ng\u2009\t"):
        assert field(kind, stated) == (FieldState.VALID, "Lucy Ng")
    for stated in ("Lucy  Ng ", "Lucy\u00a0 Ng", "Lucy \t Ng", "Lucy\u00a0Ng"):
        assert field(kind, stated) == (FieldState.VALID, "Lucy Ng")
    assert field(kind, "  ") == (FieldState.MALFORMED, None)
    assert field(kind, "Lucy Ng\x1f") == (FieldState.MALFORMED, None)


@pytest.mark.parametrize("field", ADAPTER_FIELDS)
def test_a_formatted_description_keeps_its_copy_however_its_accents_are_stored(
    field: Callable[[ClaimKind, object], tuple[FieldState, str | None]],
) -> None:
    """The copy is kept only beside exactly the text the claim holds (#2670)."""
    composed = projected_description("<p>Café <b>été</b>.</p><p>Second part.</p>")
    assert composed[2] is not None
    for stated in (
        "<p>Cafe\u0301 <b>e\u0301te\u0301</b>.</p><p>Second part.</p>",
        "<p>Cafe&#x301;&nbsp; <b>e&#x301;te&#x301;</b>.</p><p>Second part.</p>",
    ):
        read = projected_description(stated)
        assert read == composed
        assert field(ClaimKind.DESCRIPTION, read[0]) == (FieldState.VALID, read[0])


def test_a_mark_that_would_join_a_tag_costs_only_the_formatted_copy() -> None:
    shown, rendered, formatted = projected_description(
        "<p>One<b>two</b>\u0338 three</p><p>Cafe\u0301</p>"
    )
    assert (shown, rendered) == ("Onetwo\u0338 three • Café", True)
    assert formatted is None


def test_a_name_repeated_with_a_stray_space_is_one_name() -> None:
    """Blank space makes no second author; a true repeat stays as stated."""
    for module in (google_books_metadata, open_library_metadata):
        read = module._optional_string_list
        assert read(["Lucy Ng", "Lucy Ng "], 8) == ("Lucy Ng",)
        assert read([" Lucy Ng", "Ada Marlowe", "Lucy Ng"], 8) == (
            "Lucy Ng",
            "Ada Marlowe",
        )
        for name in ("Lucy Ng", "Lucy  Ng", " Lucy Ng"):
            assert read([name, name], 8) == ("Lucy Ng", "Lucy Ng")
        for stated in permutations(("Lucy Ng", "Lucy Ng", "Lucy Ng ")):
            assert read(list(stated), 8) == ("Lucy Ng",)
        assert read(["Zoe\u0301 Ng", "Zoé Ng"], 8) == ("Zoé Ng",)
    assert open_library_metadata._by_statement_values(
        ["By Lucy Ng", "By Lucy Ng "]
    ) == ("By Lucy Ng",)


@pytest.mark.parametrize(
    "module", [audible_catalog_metadata, audnexus_metadata, audiosilo_metadata]
)
def test_a_credit_repeated_with_a_stray_space_is_one_credit(module: Any) -> None:
    def names(*stated: object) -> tuple[object, ...]:
        return module._names([{"name": name} for name in stated], lambda count: None)

    assert names("Lucy Ng", "Lucy Ng ") == ("Lucy Ng",)
    assert names("Lucy Ng", "Lucy Ng") == ("Lucy Ng", "Lucy Ng")
    # An unreadable member stays in place, each time it is stated.
    assert len(names("", "Lucy Ng", "")) == 3


def _hardcover_credits(*stated: tuple[str | None, int, str]) -> list[tuple[str, ...]]:
    claims = hardcover_metadata._contributions(
        "hardcover",
        "book-1",
        [
            {"id": index, "contribution": role, "author": {"id": who, "name": name}}
            for index, (role, who, name) in enumerate(stated, 1)
        ],
        ClaimScope.WORK,
        (),
        0,
    )
    return [(value.kind.value, value.value or value.state.value) for value in claims]


def test_a_hardcover_credit_is_read_without_its_blank_space() -> None:
    lucy = ("creator", "Lucy Ng")
    assert _hardcover_credits(("Author ", 7, "Lucy Ng ")) == [lucy]
    assert _hardcover_credits((" ", 7, "Lucy Ng")) == [("contributor", "malformed")]
    author = ("Author", 7, "Lucy Ng")
    assert _hardcover_credits(author, ("Author ", 7, "Lucy Ng")) == [lucy]
    assert _hardcover_credits(author, author) == [lucy, lucy]
    for stated in permutations((author, author, ("Author", 7, "Lucy  Ng"))):
        assert _hardcover_credits(*stated) == [lucy]
    # Another person of the same name is another credit.
    assert len(_hardcover_credits(author, ("Author ", 8, "Lucy Ng"))) == 2


def test_open_library_series_numbers_stay_beside_their_series() -> None:
    """Two series may share a number, so a positional list keeps repeats (#2637)."""
    for numbers in (["1", "1 "], ["1 ", "1 "], ["1", "1"]):
        assert open_library_metadata._series_projection(
            {"series": ["The Salt Cycle", "Harbour Tales"], "series_number": numbers}
        ) == (("The Salt Cycle", "Harbour Tales"), ("1", "1"), None)
