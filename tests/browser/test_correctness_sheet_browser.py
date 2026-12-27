"""The library-correctness sheet in Chromium, opened from its file (#2778).

The owner answers one work, finds Next refused until every field is
answered, skips the second so the reserve takes its place, pauses, answers
the replacement and saves the labels; the scorer reads the downloaded file.
Every value is set as text, so a title that is markup shows as its text.
The timer stops once every work is checked and counts a long sleep as one
tick.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
from pathlib import Path

import scripts.correctness_sample as correctness
import scripts.correctness_score as score
from playwright.sync_api import Page, expect, sync_playwright

from mechanical_librarian.domain.metadata_report import TargetFieldState
from tests.support.correctness_stores import HOSTILE, plain_store, title_report


def _answer(page: Page, choice: str) -> None:
    fields = page.locator("#work fieldset")
    for index in range(fields.count()):
        fields.nth(index).get_by_label(choice, exact=True).check()


def test_the_owner_answers_skips_and_saves_labels_the_scorer_reads() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        database = root / "application.sqlite3"
        plain_store(
            database,
            [
                title_report(f"w{index}", title=(TargetFieldState.VALUE, HOSTILE))
                for index in range(4)
            ],
        )
        sheet = root / "sheet.html"
        correctness.main(
            [
                "--database",
                str(database),
                "--output",
                str(sheet),
                "--size",
                "2",
                "--reserve",
                "1",
            ],
            io.StringIO(),
        )
        labels = root / "labels.json"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(accept_downloads=True)
                page = context.new_page()
                page.goto(sheet.as_uri())
                work = page.locator("#work")
                expect(work.get_by_role("heading")).to_have_text("Work 1 of 2")
                expect(work.get_by_text(HOSTILE, exact=True)).to_be_visible()
                assert page.locator("main img").count() == 0
                expect(page.locator("#keeping")).to_have_text(
                    "Your answers save in this browser as you go."
                )
                page.get_by_role("button", name="Next work").click()
                expect(work.locator(".note")).to_have_text(
                    "Answer every field before the next work."
                )
                _answer(page, "Right")
                page.wait_for_timeout(1200)
                page.get_by_role("button", name="Next work").click()
                expect(work.get_by_role("heading")).to_have_text("Work 2 of 2")
                page.get_by_role("button", name="Skip this work").click()
                # The reserve work takes the skipped one's place.
                expect(work.get_by_role("heading")).to_have_text("Work 2 of 2")
                page.get_by_role("button", name="Pause").click()
                expect(page.get_by_text("Paused.", exact=True)).to_be_visible()
                expect(page.locator("#work")).to_have_count(0)
                page.get_by_role("button", name="Resume").click()
                _answer(page, "Wrong")
                page.locator("#work fieldset").first.get_by_label(
                    "Not sure", exact=True
                ).check()
                page.get_by_role("button", name="Next work").click()
                expect(page.locator("#progress")).to_contain_text(
                    "2 checked, 1 skipped, 0 minutes. All 2 works are checked. "
                    "Press Save labels."
                )
                with page.expect_download() as started:
                    page.get_by_role("button", name="Save labels").click()
                started.value.save_as(labels)
                expect(page.locator("#saved")).to_have_text("Saved to your downloads.")
                context.close()
            finally:
                browser.close()

        saved = json.loads(labels.read_text(encoding="utf-8"))
        assert [work["status"] for work in saved["works"]] == [
            "checked",
            "skipped",
            "checked",
        ]
        assert saved["works"][0]["seconds"] >= 1
        # The file holds keys, digests and answers: no title or item.
        assert HOSTILE not in labels.read_text(encoding="utf-8")
        assert '"w0"' not in labels.read_text(encoding="utf-8")
        stdout = io.StringIO()
        score.main(
            ["--labels", str(labels), "--database", str(database), "--format", "json"],
            stdout,
        )
        result = json.loads(stdout.getvalue())
        assert result["works_checked"] == 2
        assert result["timing"]["works_skipped"] == 1
        fields = {value["field"]: value for value in result["fields"]}
        assert (fields["title"]["checked"], fields["title"]["not_sure"]) == (1, 1)
        assert fields["authors"]["groups"]["none"] == {
            "in_library": 4,
            "checked": 2,
            "wrong": 1,
            "expected_wrong": 2,
        }


def test_the_timer_stops_when_every_work_is_checked_and_skips_a_sleep() -> None:
    """A gap over five minutes between ticks (the computer asleep) counts one
    tick, and no time adds once the round's last work is checked. A title
    holding "<!--<script>" still lets the sheet's script run."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        database = root / "application.sqlite3"
        plain_store(
            database,
            [title_report("w0", title=(TargetFieldState.VALUE, "<!--<script>"))],
        )
        sheet = root / "sheet.html"
        correctness.main(
            [
                "--database",
                str(database),
                "--output",
                str(sheet),
                "--size",
                "1",
                "--reserve",
                "0",
            ],
            io.StringIO(),
        )
        labels = root / "labels.json"
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(accept_downloads=True)
                page = context.new_page()
                page.clock.install()
                page.goto(sheet.as_uri())
                expect(page.get_by_text("<!--<script>", exact=True)).to_be_visible()

                def seconds() -> float:
                    return float(page.evaluate("Object.values(state.seconds)[0] || 0"))

                _answer(page, "Right")
                page.clock.run_for(3000)
                awake = seconds()
                assert awake >= 3
                page.clock.fast_forward(10 * 60 * 1000)
                asleep = seconds()
                assert 1 <= asleep - awake < 3
                page.get_by_role("button", name="Next work").click()
                expect(page.locator("#progress")).to_contain_text("1 checked")
                done = seconds()
                page.clock.run_for(60_000)
                assert seconds() == done
                with page.expect_download() as started:
                    page.get_by_role("button", name="Save labels").click()
                started.value.save_as(labels)
                context.close()
            finally:
                browser.close()

        (work,) = json.loads(labels.read_text(encoding="utf-8"))["works"]
        assert work["status"] == "checked"
        assert work["seconds"] == round(done)
