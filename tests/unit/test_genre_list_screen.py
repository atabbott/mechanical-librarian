"""What the genre list screen reads over a real store (#1347 contract 5).

The service groups one statement's rows by name key and reads each key once
through the list `evaluate_report` receives: unknown names with the works that
hold them and the works sources offer them for, names and genres with the
distinct works they reach, a cursor bound to the revision, search and a
name's works.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.application.genre_lists import (
    GENRE_UNKNOWN_PER_PAGE,
    GenreListChangeRequest,
    GenreListRefused,
    GenreLists,
)
from mechanical_librarian.application.review_web import library_work_id
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from tests.support.genre_list_store import LIBRARY, genre_store, name_token

LABELS = {("primary", LIBRARY): "Ebooks"}
FANTASY = genre_id_for_starter("Fantasy")
ROMANCE = genre_id_for_starter("Romance")


def test_counts_follow_the_works_that_hold_and_are_sent_each_name(
    tmp_path: Path,
) -> None:
    repository, _ = genre_store(
        tmp_path / "store",
        (
            (("Werewolves", "Fantasy", "Zebra Shelf"), ("Werewolves",)),
            (("Werewolves", "Romantasy"), None),
            (("Zebra Shelf",), ("Alpha Shelf",)),
        ),
    )
    try:
        summary = GenreLists(repository, time.time).summary(LABELS, None)
        assert (summary["library"], summary["revision"], summary["owner_rows"]) == (
            LIBRARY,
            0,
            0,
        )
        # Held, then sent for more; by count, then by code point.
        assert summary["unknown"] == {
            "total": 3,
            "names": [
                {
                    "token": name_token("Werewolves"),
                    "name": "Werewolves",
                    "held": 1,
                    "offered": 1,
                },
                {
                    "token": name_token("Zebra Shelf"),
                    "name": "Zebra Shelf",
                    "held": 0,
                    "offered": 2,
                },
                {
                    "token": name_token("Alpha Shelf"),
                    "name": "Alpha Shelf",
                    "held": 1,
                    "offered": 0,
                },
            ],
            "cursor": None,
        }
        genres = {row["id"]: row["works"] for row in summary["genres"]}
        # A genre counts the works reached by any value read as it, a
        # two-genre name included.
        assert (genres[FANTASY], genres[ROMANCE]) == (2, 1)
        names = {row["name"]: row for row in summary["names"]}
        assert names["Romantasy"]["works"] == 1
        assert names["Romantasy"]["meaning"] == {
            "kind": "genres",
            "genres": [ROMANCE, FANTASY],
        }
        # A genre's own name is the genre's row, not a name's.
        assert "Fantasy" not in names
        assert all(
            row["works"] == 0 for name, row in names.items() if name != "Romantasy"
        )
    finally:
        repository.close()


def test_unknown_names_page_by_a_cursor_bound_to_the_revision(tmp_path: Path) -> None:
    shelves = tuple(f"Shelf {index:03d}" for index in range(GENRE_UNKNOWN_PER_PAGE + 5))
    repository, _ = genre_store(tmp_path / "store", ((shelves, None),))
    try:
        service = GenreLists(repository, time.time)
        first = service.summary(LABELS, LIBRARY)["unknown"]
        assert first["total"] == len(shelves)
        assert [row["name"] for row in first["names"]] == list(
            shelves[:GENRE_UNKNOWN_PER_PAGE]
        )
        cursor = first["cursor"]
        assert cursor is not None and cursor.startswith("0.")
        second = service.unknown(LABELS, LIBRARY, cursor)
        assert [row["name"] for row in second["names"]] == list(
            shelves[GENRE_UNKNOWN_PER_PAGE:]
        )
        assert second["cursor"] is None
        # Exact-token resume avoids walking the first 100 names.
        selected = service.unknown(LABELS, LIBRARY, None, name_token(shelves[-1]))
        assert [row["name"] for row in selected["names"]] == [shelves[-1]]
        assert selected["total"] == 1 and selected["cursor"] is None
        gone = service.unknown(LABELS, LIBRARY, None, name_token("Gone shelf"))
        assert gone["names"] == [] and gone["total"] == 0
        with pytest.raises(GenreListRefused) as combined:
            service.unknown(LABELS, LIBRARY, cursor, name_token(shelves[-1]))
        assert combined.value.code == "invalid"

        with pytest.raises(GenreListRefused) as malformed:
            service.unknown(LABELS, LIBRARY, "0.not-a-cursor")
        assert malformed.value.code == "invalid"
        # A revision is ASCII digits: `int` reads no superscript two, and
        # refuses thousands of digits.
        for revision in ("\u00b2", "9" * 5_000, ""):
            with pytest.raises(GenreListRefused) as malformed:
                service.unknown(LABELS, LIBRARY, f"{revision}.x")
            assert malformed.value.code == "invalid"
        service.change(
            LABELS,
            GenreListChangeRequest(LIBRARY, 0, "leave_out", name="Shelf 000"),
            "screen-change-key-0001",
        )
        with pytest.raises(GenreListRefused) as stale:
            service.unknown(LABELS, LIBRARY, cursor)
        assert stale.value.code == "genre_list_changed"
        # Left out, the name is known and no longer unknown.
        after = service.summary(LABELS, LIBRARY)
        assert after["unknown"]["total"] == len(shelves) - 1
        assert after["owner_rows"] == 1
        (left_out,) = (row for row in after["names"] if row["name"] == "Shelf 000")
        assert left_out["meaning"] == {"kind": "left_out", "reason": "yours"}
        assert (left_out["mine"], left_out["works"]) == (True, 1)
    finally:
        repository.close()


def test_search_and_a_names_works(tmp_path: Path) -> None:
    repository, _ = genre_store(
        tmp_path / "store",
        tuple(((("Werewolves",), ("Werewolves",)) for _ in range(6)))
        + ((("Werewolf Romance",), None),),
    )
    try:
        service = GenreLists(repository, time.time)
        found = service.search(LABELS, LIBRARY, "  WEREWOLVES ")
        assert found["exact_token"] == name_token("Werewolves")
        assert found["exact_genre_id"] is None
        assert [row["name"] for row in found["names"]][0] == "Werewolves"
        genre = service.search(LABELS, LIBRARY, "fantasy")
        assert genre["exact_genre_id"] == FANTASY
        for query in ("", " ", "x" * 513):
            with pytest.raises(GenreListRefused) as refused:
                service.search(LABELS, LIBRARY, query)
            assert refused.value.code == "invalid"
        works = service.works(LABELS, LIBRARY, name_token("Werewolves"))
        assert works["total"] == 6
        listed = cast("list[dict[str, object]]", works["works"])
        # Each work opens its Library row as Names opens it.
        assert listed[0]["work_id"] == library_work_id("primary", LIBRARY, "item-0")
        assert [work["item_id"] for work in listed] == [
            "item-0",
            "item-1",
            "item-2",
            "item-3",
        ]
        rest = service.works(LABELS, LIBRARY, name_token("Werewolves"), page=2)
        assert rest["total"] == 6
        assert rest["apply"] is None
        remaining = cast("list[dict[str, object]]", rest["works"])
        assert [work["item_id"] for work in remaining] == ["item-4", "item-5"]
        beyond = service.works(LABELS, LIBRARY, name_token("Werewolves"), page=3)
        assert beyond["total"] == 6
        assert beyond["works"] == []
        assert (
            service.works(LABELS, LIBRARY, name_token("Werewolf Romance"))["total"] == 0
        )
    finally:
        repository.close()


def test_an_unconfigured_library_is_refused_and_none_reads_empty(
    tmp_path: Path,
) -> None:
    repository, _ = genre_store(tmp_path / "store", ((("Werewolves",), None),))
    try:
        service = GenreLists(repository, time.time)
        with pytest.raises(GenreListRefused) as refused:
            service.summary(LABELS, "another")
        assert refused.value.code == "library_unknown"
        empty = service.summary({}, None)
        assert (empty["library"], empty["genres"], empty["names"]) == (None, [], [])
    finally:
        repository.close()
