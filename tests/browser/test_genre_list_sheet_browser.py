"""The genre list check's sheet in Chromium (#1347).

The owner judges a sheet, the list changes, and the sheet is made again with
the same seed, so it has the same code and the same place in the browser.
Answers given for genres the list now writes otherwise are dropped when it
opens, and when an older labels file is loaded, and the sheet says how many;
Save labels then holds only answers given for the genres it shows.
"""

from __future__ import annotations

import io
import json
import os
import re
import tempfile
from pathlib import Path

import scripts.genre_list_sample as sample
import scripts.genre_list_score as scorer
from playwright.sync_api import BrowserContext, expect, sync_playwright

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.genre_lists import GenreListChangeRequest
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from tests.support.genre_list_store import LIBRARY, genre_store

_DROPPED = "The genres of 2 works changed since you judged them. Judge them again."


FOUND = "The publisher's own page calls it fantasy."


def _sheet(database: Path, output: Path) -> str:
    sample.main(
        [
            "--database",
            str(database),
            "--output",
            str(output),
            "--size",
            "3",
            "--reserve",
            "0",
            "--seed",
            "9",
        ],
        io.StringIO(),
    )
    return output.read_text(encoding="utf-8")


def _code(page: str) -> str:
    match = re.search(r'const CODE="([0-9a-f]{64})"', page)
    assert match is not None
    return match.group(1)


def _at_one_address(context: BrowserContext, folder: Path) -> str:
    """Gives the sheets in a folder a web address, and returns it.

    Chromium sometimes gives a page opened from a file an empty store, whose
    answers no other page reads, and neither a wait nor a reload prevents it
    (#3041). A test that needs kept answers opens its sheets here instead.
    """
    address = "http://sheets.test/"
    context.route(
        f"{address}*",
        lambda route: route.fulfill(
            path=folder / route.request.url.removeprefix(address),
            content_type="text/html; charset=utf-8",
        ),
    )
    return address


def test_answers_for_genres_the_list_now_writes_otherwise_are_dropped() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        repository, _ = genre_store(
            root / "store",
            (
                (("Science Fiction",), None),
                (("Science Fiction",), None),
                (("Fantasy",), None),
            ),
        )
        repository.close()
        database = root / "store" / "application.sqlite3"
        first = root / "first.html"
        first_page = _sheet(database, first)
        repository = open_repository(database)
        repository.record_genre_list_change(
            GenreListChangeRequest(
                LIBRARY,
                0,
                "rename_genre",
                name="Speculative Fiction",
                genre_id=genre_id_for_starter("Science Fiction"),
            ),
            "a" * 64,
            10,
        )
        repository.close()
        second = root / "second.html"
        # The draw reads no genres, so the sheet made again has the same code.
        assert _code(_sheet(database, second)) == _code(first_page)
        old_labels = root / "old.json"
        labels = root / "labels.json"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(accept_downloads=True)
                sheets = _at_one_address(context, root)
                page = context.new_page()
                page.goto(sheets + first.name)
                for _ in range(3):
                    page.get_by_label("Right", exact=True).check()
                    page.get_by_role("button", name="Next work").click()
                expect(page.locator("#progress")).to_contain_text("3 of 3 judged")
                with page.expect_download() as started:
                    page.get_by_role("button", name="Save labels").click()
                started.value.save_as(old_labels)

                page.goto(sheets + second.name)
                expect(page.locator("#saved")).to_have_text(_DROPPED)
                expect(page.locator("#progress")).to_have_text(
                    "1 of 3 judged, 0 not sure."
                )
                expect(page.locator("#work")).to_contain_text("Speculative Fiction")
                expect(page.get_by_label("Right", exact=True)).not_to_be_checked()
                page.locator("#load-file").set_input_files(old_labels)
                expect(page.locator("#saved")).to_have_text(
                    f"Loaded the labels in old.json. {_DROPPED}"
                )
                with page.expect_download() as started:
                    page.get_by_role("button", name="Save labels").click()
                started.value.save_as(labels)
                context.close()
            finally:
                browser.close()

        saved = json.loads(labels.read_text(encoding="utf-8"))
        shown = {
            work.key: work.digest for work in sample.read_copy(database)[LIBRARY].works
        }
        assert len(saved["works"]) == 1
        assert all(work["digest"] == shown[work["key"]] for work in saved["works"])
        stdout = io.StringIO()
        scorer.main(["--database", str(database), "--labels", str(labels)], stdout)
        assert "Judged: 1. Right: 1. Wrong: 0." in stdout.getvalue()


def test_the_works_an_ai_left_open_come_to_the_owner() -> None:
    """An AI judged first. The sheet opens on the work it left, with what it
    found, Next passes the works it judged and Previous still shows them, and
    Save labels keeps who answered each work."""
    note = "Two public records disagree. <b>Not</b> markup."
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        repository, _ = genre_store(
            root / "store", tuple((("Fantasy",), None) for _ in range(3))
        )
        repository.close()
        database = root / "store" / "application.sqlite3"
        sheet = root / "sheet.html"
        page_text = _sheet(database, sheet)
        library = sample.read_copy(database)[LIBRARY]
        drawn, _, _ = sample.draw_sample(library, 9, 3, 0)
        answers = (("right", FOUND), (None, note), ("right", FOUND))
        first = root / "ai.json"
        first.write_text(
            json.dumps(
                {
                    "schema_version": sample.LABELS_SCHEMA,
                    "sample_code": _code(page_text),
                    "library": LIBRARY,
                    "seed": 9,
                    "size": 3,
                    "reserve": 0,
                    "works": [
                        {
                            "key": work.key,
                            "digest": work.digest,
                            "answer": answer,
                            "by": "ai",
                            "note": said,
                        }
                        for work, (answer, said) in zip(drawn, answers, strict=True)
                    ],
                }
            ),
            encoding="utf-8",
        )
        labels = root / "labels.json"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(accept_downloads=True)
                page = context.new_page()
                page.goto(sheet.as_uri())
                # A file the scorer would refuse is refused whole, so no AI
                # answer can be taken for the owner's or swap a hard work.
                good = json.loads(first.read_text(encoding="utf-8"))
                for change in (
                    {"by": "AI"},
                    {"by": None},
                    {"answer": "not_sure"},
                    {"note": ""},
                    # The same work twice, with two answers.
                    {"key": good["works"][2]["key"], "answer": "wrong"},
                ):
                    bad = json.loads(json.dumps(good))
                    bad["works"][0].update(change)
                    path = root / "bad.json"
                    path.write_text(json.dumps(bad), encoding="utf-8")
                    page.locator("#load-file").set_input_files(path)
                    expect(page.locator("#saved")).to_contain_text(
                        "That file is not a labels file from this sheet."
                    )
                    page.reload()
                    expect(page.locator("#progress")).to_have_text(
                        "0 of 3 judged, 0 not sure."
                    )
                page.locator("#load-file").set_input_files(first)
                work = page.locator("#work")
                expect(page.locator("#progress")).to_have_text(
                    "2 of 3 judged (2 by AI), 0 not sure."
                )
                expect(work).to_contain_text("Work 2 of 3")
                expect(work).to_contain_text("AI could not settle this one.")
                expect(work).to_contain_text(note)
                page.get_by_role("button", name="Previous work").click()
                expect(work).to_contain_text("Work 1 of 3")
                expect(work).to_contain_text(
                    "AI judged this from public sources. Change it if you disagree."
                )
                expect(page.get_by_label("Right", exact=True)).to_be_checked()
                page.get_by_role("button", name="Next work").click()
                expect(work).to_contain_text("Work 2 of 3")
                page.get_by_label("Wrong", exact=True).check()
                expect(page.locator("#progress")).to_contain_text(
                    "3 of 3 judged (2 by AI), 0 not sure."
                )
                with page.expect_download() as started:
                    page.get_by_role("button", name="Save labels").click()
                started.value.save_as(labels)
                context.close()
            finally:
                browser.close()
        saved = json.loads(labels.read_text(encoding="utf-8"))["works"]
        assert [(one["answer"], one["by"], one["note"]) for one in saved] == [
            ("right", "ai", FOUND),
            ("wrong", "owner", note),
            ("right", "ai", FOUND),
        ]
        stdout = io.StringIO()
        scorer.main(["--database", str(database), "--labels", str(labels)], stdout)
        assert "Judged by you: 1. Judged by AI: 2." in stdout.getvalue()


def test_the_sheet_and_the_scorer_read_the_same_labels_files() -> None:
    """A labels file the sheet takes is one the scorer takes, and the other
    way round, so work is never judged that cannot be scored."""
    entries: tuple[tuple[object, object, object], ...] = (
        ("right", "owner", ""),
        ("not_sure", "owner", ""),
        (None, "ai", ""),
        ("wrong", "ai", "\U0001f4da" * 600),
        ("right", "ai", "\u0085"),
        ("right", "ai", "\ufeff"),
        ("right", "ai", " \t\r\n"),
        ("right", "ai", "x" * (sample.NOTE_LENGTH + 1)),
        ("constructor", "owner", ""),
        ("constructor", "ai", "x"),
        (None, "owner", ""),
        (1, "owner", ""),
        ("right", "AI", "x"),
        ("right", "ai", None),
    )
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        repository, _ = genre_store(root / "store", ((("Fantasy",), None),))
        repository.close()
        database = root / "store" / "application.sqlite3"
        sheet = root / "sheet.html"
        code = _code(_sheet(database, sheet))
        (work,) = sample.read_copy(database)[LIBRARY].works
        labels = root / "labels.json"
        taken: list[tuple[bool, bool]] = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                for answer, by, note in entries:
                    document = {
                        "schema_version": sample.LABELS_SCHEMA,
                        "sample_code": code,
                        "library": LIBRARY,
                        "seed": 9,
                        "size": 3,
                        "reserve": 0,
                        "works": [
                            {
                                "key": work.key,
                                "digest": work.digest,
                                "answer": answer,
                                "by": by,
                                "note": note,
                            }
                        ],
                    }
                    labels.write_text(json.dumps(document), encoding="utf-8")
                    page.goto(sheet.as_uri())
                    page.locator("#load-file").set_input_files(labels)
                    said = page.locator("#saved")
                    expect(said).not_to_be_empty()
                    in_sheet = (said.text_content() or "").startswith("Loaded")
                    try:
                        scorer.read_labels(labels)
                    except SystemExit:
                        in_scorer = False
                    else:
                        in_scorer = True
                    taken.append((in_sheet, in_scorer))
            finally:
                browser.close()

    assert taken == [
        (kept, kept) for kept in (True,) * 6 + (False,) * (len(entries) - 6)
    ]
