"""Library's Covers view in Works' frame, in the exact built shell (#2194).

Covers sits in the same frame as Works: as wide, with a list column as wide
that scrolls on its own. The column holds the heading and the tab's count,
the tabs, the search and the pager; the main area holds the open book,
Switched's open row or All's wall, about seven covers a row at 1,440 px. A
page move starts the next page at the column's top with focus on its first
work, and the address keeps the page and the search. A search narrows the
list by title or author and leaves the tab's count whole. On a phone the
list and an open book take turns, and at 320 pixels with 200% text no tab
scrolls the page sideways in either theme.

The served shell and cohort are `_serve_cohort`'s, under the production CSP;
the covers read is the cohort's (`fidelity_cohort._covers`).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any, cast

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect, sync_playwright

from tests.browser.test_react_platform_artifact import _serve_cohort
from tests.browser.text_size import set_root_text

_ORIGIN = "https://react-platform.invalid"
_COVERS = f"{_ORIGIN}/library?lens=all&view=covers"
_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"

# The Library frame's width and its list column's width, as whole pixels.
_FRAME = """() => {
  const frame = document.querySelector('.library-workspace').getBoundingClientRect()
  const list = document.querySelector('.library-works').getBoundingClientRect()
  return [Math.round(frame.width), Math.round(list.width)]
}"""

# Where a page move left the list column and focus.
_AFTER_PAGE_MOVE = """() => {
  const column = document.querySelector('.covers-side')
  const focused = document.activeElement
  const box = focused.getBoundingClientRect()
  return {
    scrollTop: Math.round(column.scrollTop),
    title: focused.querySelector('strong')?.textContent ?? focused.tagName,
    inColumn: column.contains(focused) && focused.hasAttribute('data-cover-index'),
    inWindow: box.top >= 0 && box.bottom <= window.innerHeight,
  }
}"""

# The wall's covers on its first row.
_WALL_ROW = """() => {
  const tiles = Array.from(document.querySelectorAll('.workspace-detail .covers-wall > li'))
  const top = tiles[0].getBoundingClientRect().top
  return tiles.filter((tile) => Math.abs(tile.getBoundingClientRect().top - top) < 2).length
}"""

# The Covers view's visible text that is cut off: wider than its own box, or
# past the window's right edge. The tabs scroll sideways inside their own row,
# so they are checked by `_TABS` instead.
_CUT_OFF = """() => Array.from(
  document.querySelectorAll(
    '.covers-side .library-works-heading,'
      + ' .covers-queue-item strong, .covers-queue-item small, .covers-queue-pills > *,'
      + ' .library-pager, .covers-switched-text, .covers-tile strong',
  ),
).filter((node) => {
  const box = node.getBoundingClientRect()
  return box.width > 0
    && (node.scrollWidth > node.clientWidth + 1 || box.right > window.innerWidth + 0.5)
}).map((node) => node.textContent.slice(0, 40))"""


# Tab buttons clipped inside themselves, and whether the row of tabs, not the
# page, scrolls sideways to reach the rest.
_TABS = """() => {
  const row = document.querySelector('.covers-side .covers-tabs')
  const clipped = Array.from(row.querySelectorAll('button'))
    .filter((button) => button.scrollWidth > button.clientWidth + 1)
    .map((button) => button.textContent)
  const style = getComputedStyle(row)
  return { clipped, scrolls: style.overflowX === 'auto' }
}"""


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


def _open(context: BrowserContext, url: str) -> Page:
    page = context.new_page()
    _serve_cohort(page)
    page.goto(url)
    return page


def _column(page: Page) -> Any:
    return page.get_by_role("region", name="Covers")


@pytest.mark.parametrize("width", [1440, 1920])
def test_covers_sits_in_works_frame_with_a_list_that_scrolls_on_its_own(
    browser: Browser, width: int
) -> None:
    context = _context(browser, width)
    try:
        page = _open(context, f"{_ORIGIN}/library?lens=all")
        expect(page.locator(".library-works")).to_be_visible()
        works = page.evaluate(_FRAME)
        page.get_by_role("group", name="Library views").get_by_role(
            "button", name="Covers"
        ).click()
        column = _column(page)
        expect(column.get_by_role("heading", name="Covers", level=2)).to_be_visible()
        expect(column.locator(".library-works-heading span")).to_have_text(
            "60 to decide"
        )
        expect(column.get_by_role("navigation", name="Cover views")).to_be_visible()
        expect(
            column.get_by_role("searchbox", name="Search title or author")
        ).to_be_visible()
        expect(column.get_by_text("Page 1", exact=True)).to_be_visible()
        # The same frame as Works: as wide, with a list column as wide.
        assert page.evaluate(_FRAME) == works
        assert page.evaluate(
            "() => { const style = getComputedStyle(document.querySelector('.covers-side'));"
            " return [style.position, style.overflowY] }"
        ) == ["sticky", "auto"]
        # Scrolling the list moves the list, not the page.
        # The wheel over the column's top, inside the window: the page has
        # not moved before it.
        place = column.bounding_box()
        assert place is not None
        assert page.evaluate("() => window.scrollY") == 0
        page.mouse.move(place["x"] + place["width"] / 2, place["y"] + 200)
        page.mouse.wheel(0, 600)
        page.wait_for_function(
            "() => document.querySelector('.covers-side').scrollTop > 0"
        )
        assert page.evaluate("() => window.scrollY") == 0
    finally:
        context.close()


@pytest.mark.parametrize(("width", "text"), [(1440, None), (320, "200%")])
def test_a_page_move_starts_the_next_page_at_its_top_with_focus_on_its_first_work(
    browser: Browser, width: int, text: str | None
) -> None:
    context = _context(browser, width)
    try:
        page = _open(context, f"{_COVERS}&tab=decide")
        column = _column(page)
        expect(column.get_by_text("Page 1", exact=True)).to_be_visible()
        if text:
            set_root_text(page, text)
        pager = column.locator(".library-pager")
        pager.scroll_into_view_if_needed()
        pager.get_by_role("button", name="Next").click()
        # A wide screen opens the page's first book beside the list.
        expect(page).to_have_url(
            re.compile(
                re.escape(f"{_COVERS}&tab=decide&cursor=page-2") + r"(&cover=.*)?$"
            )
        )
        expect(column.get_by_text("Page 2", exact=True)).to_be_visible()
        page.wait_for_function(
            "() => document.activeElement?.closest('.covers-side [data-cover-index]')"
        )
        moved = page.evaluate(_AFTER_PAGE_MOVE)
        # Page 2 starts with its first suggestion, the 26th work.
        assert moved == {
            "scrollTop": 0,
            "title": "Night Ferry 4",
            "inColumn": True,
            "inWindow": True,
        }, moved
        column.locator(".library-pager").get_by_role("button", name="Previous").click()
        expect(column.get_by_text("Page 1", exact=True)).to_be_visible()
        page.wait_for_function(
            "() => document.activeElement?.querySelector('strong')?.textContent"
            " === 'Night Ferry'"
        )
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
    finally:
        context.close()


def test_a_search_narrows_the_list_by_author_and_keeps_the_tabs_count(
    browser: Browser,
) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context, f"{_COVERS}&tab=decide")
        column = _column(page)
        box = column.get_by_role("searchbox", name="Search title or author")
        box.fill("Lena Moreau")
        box.press("Enter")
        expect(page).to_have_url(re.compile(r"[?&]q=Lena\+Moreau(&|$)"))
        items = column.locator(".covers-queue-item")
        expect(items).to_have_count(15)
        for byline in items.locator("small").all_text_contents():
            assert byline.startswith("Lena Moreau"), byline
        # The count is the whole tab's, and the search holds one page.
        expect(column.locator(".library-works-heading span")).to_have_text(
            "60 to decide"
        )
        expect(column.locator(".library-pager")).to_have_count(0)
        # The search stays when the tab changes.
        column.get_by_role("navigation", name="Cover views").get_by_role(
            "button", name="All 120"
        ).click()
        expect(page).to_have_url(f"{_COVERS}&tab=all&q=Lena+Moreau")
        expect(page.locator(".covers-wall > li")).to_have_count(30)
    finally:
        context.close()


def test_all_shows_its_wall_beside_the_list_about_seven_covers_a_row(
    browser: Browser,
) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context, f"{_COVERS}&tab=all")
        column = _column(page)
        expect(column.locator(".library-works-heading span")).to_have_text("120 works")
        expect(page.locator(".workspace-detail .covers-wall > li")).to_have_count(50)
        assert page.evaluate(_WALL_ROW) == 7
        expect(column.get_by_text("Page 1", exact=True)).to_be_visible()
    finally:
        context.close()


def test_switched_lists_its_works_beside_one_open_row(browser: Browser) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context, f"{_COVERS}&tab=switched")
        column = _column(page)
        expect(column.locator(".covers-side-list > li")).to_have_count(12)
        detail = page.locator(".workspace-detail")
        expect(detail.locator(".covers-switched-row")).to_have_count(1)
        column.locator(".covers-side-list > li").nth(1).get_by_role("button").click()
        row = detail.locator(".covers-switched-row")
        expect(row).to_have_count(1)
        expect(row.get_by_role("link").first).to_be_focused()
        expect(row.get_by_role("link").first).to_have_text("The Salt Road 9")
    finally:
        context.close()


def test_a_phone_shows_the_list_then_one_book(browser: Browser) -> None:
    context = _context(browser, 390)
    try:
        page = _open(context, f"{_COVERS}&tab=decide")
        column = _column(page)
        expect(column).to_be_visible()
        column.locator(".covers-queue-item").first.click()
        expect(column).to_be_hidden()
        expect(page.get_by_role("heading", name="Night Ferry", level=2)).to_be_visible()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
    finally:
        context.close()


@pytest.mark.parametrize("width", [800, 1024])
def test_between_phone_and_desktop_the_list_shows_alone_until_a_book_opens(
    browser: Browser, width: int
) -> None:
    """As Works' compact layout: the list or the open book, never the list
    over an empty main area or a row nobody chose."""
    context = _context(browser, width)
    try:
        for tab in ("decide", "kept", "switched"):
            page = _open(context, f"{_COVERS}&tab={tab}")
            column = _column(page)
            row = column.locator("[data-cover-case]").first
            expect(row).to_be_visible()
            expect(page.locator(".covers-frame .workspace-detail")).to_be_hidden()
            # No row reads as open until one is picked.
            expect(column.locator("[aria-current]")).to_have_count(0)
            # The list scrolls with the page, not in a box of its own.
            assert column.evaluate(
                "node => getComputedStyle(node).position === 'static'"
                " && node.scrollHeight <= node.clientHeight + 1"
            ), tab
            row.click()
            expect(column).to_be_hidden()
            back = page.get_by_role("button", name="Back to works")
            back.click()
            expect(column).to_be_visible()
            # Focus returns to the row of the book that was open.
            expect(row).to_be_focused()
            page.close()
    finally:
        context.close()


@pytest.mark.parametrize("width", [800, 1024])
def test_between_phone_and_desktop_a_linked_book_that_fails_says_so_above_the_list(
    browser: Browser, width: int
) -> None:
    """A linked book that cannot be read opens nothing, so the list shows;
    its failure and Reload sit above the list, not in a hidden main area."""
    context = _context(browser, width)
    try:
        page = context.new_page()
        _serve_cohort(page)
        page.route(
            "**/api/v1/covers?*cover=*",
            lambda route: route.fulfill(status=500, body=""),
        )
        page.goto(f"{_COVERS}&tab=kept&cover=case-missing")
        failure = page.locator(".covers-frame .covers-failure")
        expect(failure).to_be_visible()
        expect(failure.get_by_role("button", name="Reload")).to_be_visible()
        column = _column(page)
        expect(column).to_be_visible()
        failure_box = failure.bounding_box()
        column_box = column.bounding_box()
        assert failure_box is not None and column_box is not None
        assert failure_box["y"] + failure_box["height"] <= column_box["y"] + 1
    finally:
        context.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_320_pixels_with_200_percent_text_reads_whole_on_every_tab(
    browser: Browser, scheme: str
) -> None:
    context = _context(browser, 320, scheme)
    try:
        page = _open(context, f"{_COVERS}&tab=decide")
        expect(_column(page).locator(".covers-queue-item").first).to_be_visible()
        set_root_text(page, "200%")
        for tab in ("decide", "switched", "all"):
            page.goto(f"{_COVERS}&tab={tab}")
            expect(
                _column(page).get_by_role("navigation", name="Cover views")
            ).to_be_visible()
            set_root_text(page, "200%")
            expect(
                page.locator(".covers-side .library-works-heading span")
            ).not_to_be_empty()
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), tab
            assert page.evaluate(_CUT_OFF) == [], tab
            assert page.evaluate(_TABS) == {"clipped": [], "scrolls": True}, tab
    finally:
        context.close()
