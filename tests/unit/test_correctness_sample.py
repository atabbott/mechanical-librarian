"""The private library-correctness sheet (#2778).

Stores are product-built (`tests/support/correctness_stores.py`).
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import scripts.correctness_sample as correctness
import scripts.file_isbn_sample as isbn_sample
import scripts.hardcover_series_sample as series_sample
import scripts.relaxation_label_sample as relaxation

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.metadata_report import TargetFieldState, TargetSeries
from tests.support.audiobook_reports import admitted_audiobook_report
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.correctness_stores import (
    CURRENT_TITLE,
    HOSTILE,
    SOURCE_TITLE,
    audiobook_tags_store,
    decision_store,
    one_series_store,
    plain_store,
    tags_add_store,
    title_report,
    two_series_store,
)


def _works(database: Path) -> dict[str, correctness.Work]:
    return {work.item_id: work for work in correctness.read_copy(database)}


def _groups(work: correctness.Work) -> dict[str, str]:
    return {name: field.group for name, field in work.fields.items()}


def _run(database: Path, output: Path, *extra: str) -> list[str]:
    stdout = io.StringIO()
    assert (
        correctness.main(
            ["--database", str(database), "--output", str(output), *extra], stdout
        )
        == 0
    )
    return stdout.getvalue().splitlines()


def _sheet_works(page: str) -> list[dict[str, Any]]:
    match = re.search(r"const WORKS=(.*?);const NOT_KEEPING=", page)
    assert match is not None
    return cast("list[dict[str, Any]]", json.loads(match.group(1)))


def test_each_field_falls_in_the_first_group_that_holds_it(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    decision_store(database)

    works = _works(database)

    assert set(works) == {"a", "b", "c"}
    assert _groups(works["a"]) == {
        "title": "changed",
        "subtitle": "none",
        "authors": "none",
        "series": "none",
        "genres": "none",
        "tags": "none",
        "publisher": "none",
        "publishedYear": "none",
        "publishedDate": "none",
        "language": "owner",
        "description": "none",
    }
    assert _groups(works["b"])["title"] == "needs_you"
    assert _groups(works["b"])["language"] == "needs_you"
    assert _groups(works["c"])["subtitle"] == "unreadable"
    # The pin keeps Automatic off the title it replaced.
    assert _groups(works["c"])["title"] == "none"


def test_a_changed_field_shows_the_decided_value(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    decision_store(database)

    works = _works(database)

    assert works["a"].fields["title"].lines == (SOURCE_TITLE,)
    assert works["c"].fields["title"].lines == (CURRENT_TITLE,)
    assert works["a"].fields["authors"].lines == ("Ada Author",)
    assert works["a"].fields["subtitle"].lines == ()
    assert works["c"].fields["description"].lines == ("One & two", "Three")
    assert works["a"].fields["title"].digest == correctness.value_digest(
        "title", (SOURCE_TITLE,)
    )
    assert works["c"].fields["subtitle"].digest is None


@pytest.mark.parametrize(
    ("build", "destination", "written"),
    [
        (one_series_store, "series", ("Slough House #3",)),
        (tags_add_store, "tags", ("Existing", "Espionage")),
        (audiobook_tags_store, "tags", ("First", "Shared", "Second")),
        (
            lambda database: audiobook_tags_store(database, "add"),
            "tags",
            ("Old", "First", "Shared", "Second"),
        ),
    ],
    ids=[
        "series-one-membership",
        "tags-add-keeps-current",
        "audiobook-tags-union",
        "audiobook-tags-add-union",
    ],
)
def test_a_changed_field_shows_the_value_automatic_writes(
    tmp_path: Path,
    build: Any,
    destination: str,
    written: tuple[str, ...],
) -> None:
    """Not the candidate as proposed: an add keeps the values already there,
    and an audiobook's tags are the union of its products' tags, an
    alternative the proposal set does not hold."""
    database = tmp_path / "application.sqlite3"
    build(database)

    (work,) = correctness.read_copy(database)

    field = work.fields[destination]
    assert (field.group, field.lines) == ("changed", written)
    assert field.digest == correctness.value_digest(destination, written)


def test_an_ebook_offered_two_series_needs_the_owner(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    two_series_store(database)

    (work,) = correctness.read_copy(database)

    assert work.fields["series"].group == "needs_you"


def test_a_written_value_it_cannot_work_out_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only that field is left out; the rest of the copy still reads."""
    database = tmp_path / "application.sqlite3"
    tags_add_store(database)

    def refuse(*_: object) -> object:
        raise FieldEffectError("authority_binding")

    monkeypatch.setattr(correctness, "_automatic_decision_value", refuse)
    (work,) = correctness.read_copy(database)

    assert work.fields["tags"] == correctness.Field("unreadable")
    assert work.fields["title"].group == "none"
    assert work.fields["title"].lines
    # The sampler says so before the round, not only the scorer after it.
    assert _run(database, tmp_path / "sheet.html")[1] == (
        "1 field could not be read and will be left out."
    )


def test_a_kept_field_is_one_automatic_kept(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    report, category, option, destination = _automatic_no_change_inputs(
        "ordinary_title"
    )
    decisions = _automatic_decisions(
        SimpleNamespace(repository=repository),
        report,
        category,
        option,
        qualified=True,
    )
    repository.close()
    assert [(value.destination, value.outcome) for value in decisions] == [
        (destination, "keep_current")
    ]

    (work,) = _works(database).values()

    assert work.fields["title"] == correctness.Field(
        "kept", (SOURCE_TITLE,), correctness.value_digest("title", (SOURCE_TITLE,))
    )


def test_narrators_are_left_out_on_an_ebook_only(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    plain_store(
        database, [title_report("ebook"), admitted_audiobook_report(item="audio")]
    )

    works = _works(database)

    assert works["ebook"].file_format == "epub"
    assert "narrators" not in works["ebook"].fields
    assert works["audio"].file_format == "m4b"
    assert set(works["audio"].fields) == set(correctness.FIELDS)


def _work(key: str) -> correctness.Work:
    return correctness.Work(key, key, "epub", {})


def test_the_draw_is_seeded_and_keeps_its_order_when_a_work_is_added() -> None:
    keys = [hashlib.sha256(str(index).encode()).hexdigest() for index in range(40)]
    works = [_work(key) for key in keys]

    first = correctness.draw(works, 746, 12)

    assert first == correctness.draw(list(reversed(works)), 746, 12)
    assert first != correctness.draw(works, 747, 12)
    # Bottom-k: the first k of a longer draw are the shorter draw.
    assert correctness.draw(works, 746, 15)[:12] == first
    added = _work(hashlib.sha256(b"added").hexdigest())
    grown = correctness.draw([*works, added], 746, 12)
    assert [work for work in grown if work != added] == first[: 12 - (added in grown)]


def test_the_sheet_asks_the_sample_then_its_reserve_in_order(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    plain_store(database, [title_report(f"w{index}") for index in range(8)])
    output = tmp_path / "sheet.html"

    lines = _run(database, output, "--size", "3", "--reserve", "2", "--seed", "9")

    assert lines == [
        "8 works in this library. 5 in the sample: 3 to check and 2 in reserve.",
        "Seed 9.",
        "Wrote the sheet.",
    ]
    page = output.read_text(encoding="utf-8")
    expected = correctness.draw(correctness.read_copy(database), 9, 5)
    asked = _sheet_works(page)
    assert [work["key"] for work in asked] == [work.key for work in expected]
    assert "const SIZE=3;" in page and "const SEED=9;" in page
    code = correctness.sample_code(9, expected)
    assert f"const CODE={json.dumps(code)};" in page
    # Each field in scope is asked by the owner's name for it; an EPUB has
    # no narrators.
    assert [field["label"] for field in asked[0]["fields"]] == [
        "Title",
        "Subtitle",
        "Authors",
        "Series",
        "Genres",
        "Tags",
        "Publisher",
        "Publication year",
        "Publication date",
        "Language",
        "Description",
    ]
    assert asked[0]["link"] is None and asked[0]["format"] == "EPUB"
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    again = tmp_path / "again.html"
    _run(database, again, "--size", "3", "--reserve", "2", "--seed", "9")
    assert again.read_bytes() == output.read_bytes()


def test_the_sheet_links_to_audiobookshelf_only_when_asked(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    plain_store(database, [title_report("item/1")])
    output = tmp_path / "sheet.html"

    _run(database, output, "--audiobookshelf-origin", "https://abs.example.invalid")

    (work,) = _sheet_works(output.read_text(encoding="utf-8"))
    assert work["link"] == "https://abs.example.invalid/item/item%2F1"
    assert "localhost:8080" not in output.read_text(encoding="utf-8")


def test_the_sheet_sets_hostile_text_as_text_under_its_policy(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    plain_store(
        database,
        [
            title_report(
                "hostile",
                title=(TargetFieldState.VALUE, HOSTILE),
                description=(TargetFieldState.VALUE, f"Before {HOSTILE} after"),
            )
        ],
    )
    output = tmp_path / "sheet.html"

    _run(database, output)

    page = output.read_text(encoding="utf-8")
    assert "default-src 'none'" in page
    (work,) = _sheet_works(page)
    fields = {field["destination"]: field["lines"] for field in work["fields"]}
    assert fields["title"] == [HOSTILE]
    # The description is read as text: its markup is dropped.
    assert fields["description"] == ["Before after"]
    assert "innerHTML" not in page


def test_a_value_cannot_close_the_sheet_s_script() -> None:
    """The product refuses such a title, so the page is rendered directly."""
    lines = ("</script><script>alert(1)</script>", "<!--<script>")
    work = correctness.Work(
        "a" * 64,
        "item",
        "epub",
        {
            "title": correctness.Field(
                "none", lines, correctness.value_digest("title", lines)
            )
        },
    )

    page = correctness.render_sheet([work], 746, 50, None)

    assert page.count("</script") == 1
    # "<!--" then "<script" would stop the page's own end tag closing it.
    assert page.count("<!--") == 0
    assert page.count("<script") == 1
    assert page.endswith("</script></body></html>")
    (shown,) = _sheet_works(page)
    assert shown["fields"][0]["lines"] == list(lines)


def test_it_is_read_only_and_prints_counts_only(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    decision_store(database)
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    output = tmp_path / "sheet.html"

    lines = _run(database, output, "--audiobookshelf-origin", "http://abs.invalid")

    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    printed = "\n".join(lines)
    for secret in (
        CURRENT_TITLE,
        SOURCE_TITLE,
        "Ada Author",
        "review_case_",
        "abs.invalid",
        str(tmp_path),
    ):
        assert secret not in printed
    assert (
        lines[0]
        == "3 works in this library. 3 in the sample: 3 to check and 0 in reserve."
    )


def test_an_output_inside_the_checkout_or_already_present_is_refused(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    plain_store(database, [title_report("a")])
    inside = correctness.ROOT / "correctness-2778-test.html"
    with pytest.raises(SystemExit) as checkout:
        correctness.main(
            ["--database", str(database), "--output", str(inside)], io.StringIO()
        )
    assert checkout.value.code == isbn_sample._INSIDE_CHECKOUT
    assert not inside.exists()
    present = tmp_path / "present.html"
    present.write_text("kept", encoding="utf-8")
    with pytest.raises(SystemExit) as existing:
        correctness.main(
            ["--database", str(database), "--output", str(present)], io.StringIO()
        )
    assert existing.value.code == isbn_sample._EXISTS
    assert present.read_text(encoding="utf-8") == "kept"


@pytest.mark.parametrize(
    ("case", "refusal"),
    [
        ("missing", series_sample._MISSING),
        ("wal", relaxation._WAL),
        ("unreadable", series_sample._UNREADABLE),
    ],
    ids=["missing", "wal", "unreadable"],
)
def test_a_copy_it_cannot_read_is_refused(
    tmp_path: Path, case: str, refusal: str
) -> None:
    database = tmp_path / "application.sqlite3"
    if case == "wal":
        plain_store(database, [title_report("a")])
        database.with_name(database.name + "-wal").write_bytes(b"pending")
    elif case == "unreadable":
        sqlite3.connect(database).close()
    output = tmp_path / "sheet.html"

    with pytest.raises(SystemExit) as refused:
        correctness.main(
            ["--database", str(database), "--output", str(output)], io.StringIO()
        )

    assert refused.value.code == refusal
    assert not output.exists()


def test_a_value_digest_names_the_field_and_its_emptiness() -> None:
    empty = correctness.value_digest("subtitle", ())
    assert (
        empty
        == hashlib.sha256(
            b'{"destination":"subtitle","empty":true,"value":null}'
        ).hexdigest()
    )
    assert correctness.value_digest("title", ("A",)) != correctness.value_digest(
        "subtitle", ("A",)
    )
    assert (
        correctness.work_key("primary", "library-a", "a")
        == hashlib.sha256(b'["primary","library-a","a"]').hexdigest()
    )
    # A list keeps one entry per line, a series its sequence.
    assert correctness._lines("genres", ("Mystery", "Crime")) == ("Mystery", "Crime")
    assert correctness._lines(
        "series", (TargetSeries("Saga", "2"), TargetSeries("Other"))
    ) == ("Saga #2", "Other")
    assert correctness._lines("title", "  ") == ()
