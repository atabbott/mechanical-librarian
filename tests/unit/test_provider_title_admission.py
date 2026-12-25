"""All provider title ingresses retain the same claim-local rejection precedence."""

from __future__ import annotations

from collections.abc import Callable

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
from mechanical_librarian.domain.metadata_report import ClaimKind, FieldState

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
        ("Example\u2060Book", FieldState.MALFORMED),
        ("Example\x00\u200bBook", FieldState.MALFORMED),
        ("/home/person/private\u200b", FieldState.MALFORMED),
        ("Bearer secret\u200b", FieldState.MALFORMED),
        ("x" * 512 + "\u200b", FieldState.OVERSIZED),
        ("/home/person/" + "x" * 512 + "\x00\u200b", FieldState.OVERSIZED),
        ("Café — 日本語!", FieldState.VALID),
        ("Cafe\u0301", FieldState.VALID),
        ("Different Title", FieldState.VALID),
    ],
)
def test_provider_title_ingress_precedence(
    field: Callable[[ClaimKind, object], tuple[FieldState, str | None]],
    kind: ClaimKind,
    value: object,
    state: FieldState,
) -> None:
    # Private ingress is the contract: every adapter's claim builder calls it.
    assert field(kind, value) == (state, value if state is FieldState.VALID else None)


@pytest.mark.parametrize("field", ADAPTER_FIELDS)
@pytest.mark.parametrize(
    "kind",
    [ClaimKind.TITLE, ClaimKind.CREATOR, ClaimKind.PUBLISHER, ClaimKind.DESCRIPTION],
)
def test_blank_space_around_a_stated_value_is_not_part_of_it(
    field: Callable[[ClaimKind, object], tuple[FieldState, str | None]],
    kind: ClaimKind,
) -> None:
    """A stray space or line end at a source loses nothing (#2637)."""
    for stated in (" Lucy Ng ", "Lucy Ng\r\n", "\u00a0Lucy Ng\u2009\t"):
        assert field(kind, stated) == (FieldState.VALID, "Lucy Ng")
    assert field(kind, "Lucy  Ng ") == (FieldState.VALID, "Lucy  Ng")
    assert field(kind, "  ") == (FieldState.MALFORMED, None)
    assert field(kind, "Lucy Ng\x1f") == (FieldState.MALFORMED, None)


def test_a_name_repeated_with_a_stray_space_is_one_name() -> None:
    """Blank space makes no second author; a true repeat stays as stated."""
    for module in (google_books_metadata, open_library_metadata):
        read = module._optional_string_list
        assert read(["Lucy Ng", "Lucy Ng "], 8) == ("Lucy Ng",)
        assert read([" Lucy Ng", "Ada Marlowe", "Lucy Ng"], 8) == (
            "Lucy Ng",
            "Ada Marlowe",
        )
        assert read(["Lucy Ng", "Lucy Ng"], 8) == ("Lucy Ng", "Lucy Ng")
    assert open_library_metadata._by_statement_values(
        ["By Lucy Ng", "By Lucy Ng "]
    ) == ("By Lucy Ng",)


def test_a_hardcover_role_is_read_without_its_blank_space() -> None:
    assert hardcover_metadata._role("Author ") == "Author"
    with pytest.raises(ValueError):
        hardcover_metadata._role(" ")
