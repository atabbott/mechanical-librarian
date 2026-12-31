"""Library's File health view, in the exact built shell (#1343).

The view switch reaches File health and focus lands on the heading. The view
sits in Works' frame: each kind of finding with its works beside the works,
each stating what was found and, where the work was not prepared, what to do.
Choosing a kind keeps only its works and is kept in the address; a page move
puts focus on the works' heading. On a phone one picker holds the kinds, and a
choice moves to them. Under them are the files in the library folder (#1344):
the figures of each folder, and the files to check with their own pager; a link
at the top names their number and moves to them. At 320
pixels with 200% text the page never scrolls sideways and no text is cut off,
in either theme.

The served shell and cohort are `serve_cohort`'s, under the production CSP;
the reads are the cohort's, answered by the real read model
(`fidelity_cohort._file_health`).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any, cast

import pytest
from playwright.sync_api import (
    Browser,
    BrowserContext,
    Page,
    Route,
    expect,
    sync_playwright,
)

from tests.browser.cohort_page import serve_cohort
from tests.browser.fidelity_cohort import HOSTILE_TEXT
from tests.browser.text_size import set_root_text

_ORIGIN = "https://react-platform.invalid"
_VIEW_URL = f"{_ORIGIN}/library?lens=all&view=file_health"
_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"
# The view's visible text boxes that are cut off: wider than their own box, or
# past the window's right edge.
_CUT_OFF = """() => Array.from(
  document.querySelectorAll(
    '.library-view-switch button, .library-works-heading > *,'
      + ' .file-health-kinds button > span, .file-health-works > h2,'
      + ' .file-health-filters button > span, .file-health-identity button,'
      + ' .file-health-works > ol :is(h3, li, p, span, strong, small),'
      + ' .library-pager > *, .files-on-disk :is(h2, h3, h4, p, li, dt, dd, strong)',
  ),
).filter((node) => {
  const box = node.getBoundingClientRect()
  return box.width > 0
    && (node.scrollWidth > node.clientWidth + 1 || box.right > window.innerWidth + 0.5)
    && getComputedStyle(node).display !== 'inline'
}).map((node) => node.textContent.slice(0, 40))"""


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        launched = playwright.chromium.launch(headless=True)
        stack.callback(launched.close)
        yield launched


def _context(browser: Browser, width: int, scheme: str = "light") -> BrowserContext:
    return browser.new_context(
        viewport={"width": width, "height": 900},
        locale="en-US",
        timezone_id="UTC",
        color_scheme=cast("Any", scheme),
    )


def _open(context: BrowserContext, url: str = _VIEW_URL) -> Page:
    page = context.new_page()
    serve_cohort(page)
    page.goto(url)
    return page


def _kinds(page: Page) -> Any:
    return page.get_by_role("list", name="Findings").get_by_role("button")


def _works(page: Page, name: str = "All") -> Any:
    return page.get_by_role("region", name=name, exact=True)


def _files(page: Page) -> Any:
    return page.get_by_role("region", name="Files in the library folder")


def test_the_wide_view_lists_each_kind_filters_by_one_and_pages(
    browser: Browser,
) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context, f"{_ORIGIN}/library?lens=all")
        expect(page.locator(".library-works")).to_be_visible()
        page.get_by_role("group", name="Library views").get_by_role(
            "button", name="File health"
        ).click()
        expect(page).to_have_url(_VIEW_URL)
        expect(page.get_by_role("heading", name="Library", level=1)).to_be_focused()
        expect(_kinds(page)).to_have_text(
            [
                "All 61 works",
                "Shorter than the edition 1 work",
                "Shorter than every edition 1 work",
                "Longer than every edition 1 work",
                "Chapters differ from the edition 1 work",
                "Not divided into chapters 1 work",
                "Chapters told apart only by position 1 work",
                "A track is missing from the sequence 49 works",
                "Protected by DRM 1 work",
                "Unsupported media 1 work",
                "Audiobook too large to read 1 work",
                "Format not read 2 works",
                "File paths disagree 1 work",
                "No single ebook file 1 work",
                "Several ebook files in one work 1 work",
                "Title unreadable 1 work",
            ]
        )
        both = _works(page).get_by_role("listitem").filter(has_text="Glass Harbour")
        expect(both).to_contain_text(
            "3 files, one chapter each · expected 12 chapters stated by the "
            "matched edition"
        )
        expect(both).to_contain_text(
            "3 chapters, titled only by the book’s title and a number"
        )
        # The hostile title is text, and the page ran none of it.
        expect(_works(page).get_by_role("link", name=HOSTILE_TEXT)).to_be_visible()
        assert page.evaluate("() => window.__metadataExecuted") is None

        _works(page).get_by_role("button", name="Next").click()
        expect(_works(page).get_by_text("Page 2")).to_be_visible()
        heading = page.get_by_role("heading", name="All", level=2)
        expect(heading).to_be_focused()
        expect(heading).to_be_in_viewport()

        _kinds(page).nth(10).click()
        wide = _works(page, "Audiobook too large to read")
        expect(wide.get_by_role("heading", level=3)).to_have_text(
            ["The Collected Lectures"]
        )
        expect(
            wide.get_by_text("This audiobook has more than 512 audio files.")
        ).to_be_visible()
        assert page.url == f"{_VIEW_URL}&kind=multi_file_budget_exceeded"
        page.reload()
        expect(_kinds(page).nth(10)).to_have_attribute("aria-pressed", "true")
        page.go_back()
        expect(_works(page).get_by_text("Page 2")).to_be_visible()
    finally:
        context.close()


def test_searches_the_whole_list_and_combines_filters(browser: Browser) -> None:
    context = _context(browser, 390)
    try:
        page = _open(context, _VIEW_URL + "&page=2")
        search = page.get_by_role("searchbox", name="Search file health")
        search.fill("Volume 47")
        expect(_works(page).get_by_role("heading", level=3)).to_have_text(["Volume 47"])
        expect(search).to_be_focused()
        assert "page=" not in page.url
        page.get_by_role("combobox", name="Library", exact=True).click()
        page.get_by_role("option", name="Household ebooks").click()
        expect(page.get_by_text("No matching works.", exact=False)).to_be_visible()
        page.get_by_role("button", name="Clear filters").click()
        expect(search).to_be_focused()
        expect(search).to_have_value("")
        expect(_works(page).get_by_role("heading", level=3)).to_have_count(50)
    finally:
        context.close()


def test_every_control_answers_the_keyboard(browser: Browser) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context)
        expect(_kinds(page).first).to_be_visible()
        page.get_by_role("group", name="Library views").get_by_role(
            "button", name="File health"
        ).focus()
        page.keyboard.press("Tab")
        expect(
            page.get_by_role("link", name="files to check in the library folder")
        ).to_be_focused()
        page.keyboard.press("Tab")
        expect(page.get_by_role("searchbox", name="Search file health")).to_be_focused()
        page.keyboard.press("Tab")
        expect(page.get_by_role("combobox", name="Library", exact=True)).to_be_focused()
        for kind in range(2):
            page.keyboard.press("Tab")
            expect(_kinds(page).nth(kind)).to_be_focused()
        page.keyboard.press("Enter")
        works = _works(page, "Shorter than the edition")
        expect(works).to_be_visible()
        # The choice stays under the keyboard, and the works follow the kinds.
        expect(_kinds(page).nth(1)).to_be_focused()
        _kinds(page).last.focus()
        page.keyboard.press("Tab")
        expect(works.get_by_role("link", name="Harbour Lights")).to_be_focused()
    finally:
        context.close()


def test_the_files_in_the_library_folder_are_counted_listed_and_paged(
    browser: Browser,
) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context)
        files = _files(page)
        expect(files.get_by_role("heading", level=3)).to_have_text(
            ["Spoken stories", "Household ebooks", "106 files to check"]
        )
        expect(files.locator("dl").last).to_have_text(
            "Book files4,317In Audiobookshelf4,212Works4,020"
        )
        folders = files.get_by_role("heading", level=4)
        expect(folders.nth(1)).to_have_text("Library folder")
        extra = files.get_by_role("listitem").filter(
            has=page.get_by_role("heading", name="Mara Venn/Low Tide")
        )
        # One sentence for the three files, and another for the fourth.
        expect(extra.get_by_text("Extra file in a work")).to_have_count(1)
        expect(extra.get_by_text("Low Tide 3.epub")).to_be_visible()
        expect(extra).to_contain_text("Format Audiobookshelf does not read")
        # A name that is markup is text, and the page ran none of it.
        expect(files.get_by_text(f"{HOSTILE_TEXT}.epub")).to_be_visible()
        assert page.evaluate("() => window.__metadataExecuted") is None
        expect(files.get_by_text("Salt \N{REPLACEMENT CHARACTER}.epub")).to_be_visible()

        forward = files.get_by_role("button", name="Next")
        forward.focus()
        page.keyboard.press("Enter")
        expect(files.get_by_text("Page 2")).to_be_visible()
        heading = files.get_by_role("heading", name="106 files to check")
        expect(heading).to_be_focused()
        expect(heading).to_be_in_viewport()
        expect(files.get_by_text("Volume 097.epub")).to_be_visible()
        # The works keep their own page and address.
        assert page.url == _VIEW_URL
        expect(_works(page).get_by_text("Page 1")).to_be_visible()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
    finally:
        context.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_the_files_to_check_are_named_at_the_top_and_one_step_away(
    browser: Browser, width: int
) -> None:
    context = _context(browser, width)
    try:
        page = context.new_page()
        serve_cohort(page)
        reads: list[str] = []

        def census(route: Route) -> None:
            reads.append(route.request.url)
            route.fallback()

        page.route("**/api/v1/library/file-census?*", census)
        page.goto(_VIEW_URL)
        link = page.get_by_role("link", name="106 files to check in the library folder")
        expect(link).to_be_in_viewport()
        heading = page.get_by_role("heading", name="Files in the library folder")
        expect(heading).not_to_be_in_viewport()
        link.focus()
        page.keyboard.press("Enter")
        expect(heading).to_be_focused()
        expect(heading).to_be_in_viewport()
        assert page.url == _VIEW_URL
        assert len(reads) == 1
    finally:
        context.close()


def test_a_folder_path_too_long_for_its_line_breaks_after_a_slash(
    browser: Browser,
) -> None:
    answer = json.loads(
        (
            Path(__file__).parents[2]
            / "frontend/tests/wire/get-library-file-census.200.json"
        ).read_text()
    )["body"]
    answer["files"][0]["folder"] = "MaraVenn/CollectedStories/VolumeTwo"
    context = _context(browser, 320)
    try:
        page = context.new_page()
        serve_cohort(page)

        page.route(
            "**/api/v1/library/file-census?*",
            lambda route: route.fulfill(json=answer),
        )
        page.goto(_VIEW_URL)
        name = _files(page).get_by_role("heading", level=4).first.locator("bdi")
        expect(name).to_be_visible()
        set_root_text(page, "200%")
        # Each part of the path, and the number of lines it takes.
        parts = name.evaluate(
            """node => [...node.childNodes].filter(part => part.data).map(part => {
              const range = document.createRange()
              range.selectNodeContents(part)
              return [part.data, range.getClientRects().length]
            })"""
        )
        assert parts == [["MaraVenn/", 1], ["CollectedStories/", 1], ["VolumeTwo", 1]]
        assert name.evaluate("node => node.getClientRects().length") > 1
    finally:
        context.close()


def test_files_that_do_not_read_leave_the_works_usable(browser: Browser) -> None:
    context = _context(browser, 1440)
    try:
        page = context.new_page()
        serve_cohort(page)
        failing = True

        def census(route: Route) -> None:
            if failing:
                route.fulfill(status=503, body="")
            else:
                route.fallback()

        page.route("**/api/v1/library/file-census?*", census)
        page.goto(_VIEW_URL)
        alert = _files(page).get_by_role("alert")
        expect(alert).to_be_visible()
        _kinds(page).nth(1).click()
        expect(_works(page, "Shorter than the edition")).to_be_visible()
        failing = False
        alert.get_by_role("button", name="Reload").click()
        expect(_files(page).get_by_text("106 files to check")).to_be_visible()
    finally:
        context.close()


def test_a_phone_moves_to_the_works_of_the_kind_chosen(browser: Browser) -> None:
    context = _context(browser, 390)
    try:
        page = _open(context)
        page.set_viewport_size({"width": 390, "height": 844})
        picker = page.get_by_role("combobox", name="Finding")
        expect(picker).to_be_visible()
        expect(_kinds(page).first).not_to_be_visible()
        expect(_works(page).get_by_role("heading", level=3).first).to_be_in_viewport()
        picker.click()
        expect(
            page.get_by_role("listbox", name="Finding").get_by_role("option")
        ).to_have_count(16)
        page.get_by_role("option", name="Title unreadable (1)").click()
        heading = page.get_by_role("heading", name="Title unreadable", level=2)
        expect(heading).to_be_focused()
        expect(picker).to_have_text("Title unreadable (1)")
        expect(heading).to_be_in_viewport()
        page.get_by_role("button", name="Locate book, Untitled").click()
        expect(
            page.get_by_text("Look for a work with a missing or unreadable title.")
        ).to_be_visible()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
    finally:
        context.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_320_pixels_with_200_percent_text_reads_whole(
    browser: Browser, scheme: str
) -> None:
    context = _context(browser, 320, scheme)
    try:
        page = _open(context)
        expect(page.get_by_role("combobox", name="Finding")).to_be_visible()
        expect(_files(page).get_by_text("106 files to check")).to_be_visible()
        set_root_text(page, "200%")
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert page.evaluate(_CUT_OFF) == []
    finally:
        context.close()
