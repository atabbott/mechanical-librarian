"""Library's Duplicates view, in the exact built shell (#1342).

The view switch reaches Duplicates and focus lands on the heading. The
summary and the per-tier counts are the cohort's groups counted; a group
opens beside the list with its copies compared row by row and the rows that
differ say so in their text. Keep radios choose the copy to keep, a work
with none recommended cannot be selected until one is chosen, and Select all
then Copy puts the copies not kept on the clipboard, one path per line. The
list's checkboxes and buttons and a group's Keep radios answer the keyboard.
On a phone the list and one group take turns, and at 320 pixels with 200%
text the page never scrolls sideways in either theme.

The served shell and cohort are `_serve_cohort`'s, under the production CSP;
the duplicates read is the cohort's (`fidelity_cohort._duplicates`).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any, cast

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect, sync_playwright

from tests.browser.test_react_platform_artifact import _serve_cohort
from tests.browser.text_size import set_root_text

_ORIGIN = "https://react-platform.invalid"
_VIEW_URL = f"{_ORIGIN}/library?lens=all&view=duplicates"
_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"
# The view's visible text boxes that are cut off: wider than their own box, or
# past the window's right edge. The comparison table alone may scroll inside
# its own box, so its cells are not checked.
_CUT_OFF = """() => Array.from(
  document.querySelectorAll(
    '.dup-summary p, .dup-tier-counts li, .dup-batch button, .dup-list button,'
      + ' .dup-back, .dup-group-head, .dup-reason, .dup-others p, .dup-others li',
  ),
).filter((node) => {
  const box = node.getBoundingClientRect()
  return box.width > 0
    && (node.scrollWidth > node.clientWidth + 1 || box.right > window.innerWidth + 0.5)
}).map((node) => node.textContent.slice(0, 40))"""

# The cohort's copies that are not kept once The Cartographer's Daughter keeps
# its second copy, in list order: every other copy is the recommended one.
_NOT_KEPT = [
    "/books/Downloads/The Salt Road",
    "/books/Petra Lund/Field Guide to Lanterns, A",
    "/books/Kindle/A Field Guide to Lanterns",
    "/audiobooks/Hal Okafor/Night Ferry (MP3)",
    "/books/Lena Moreau/The Cartographer's Daughter",
]

# What the focused element is: a list checkbox by its name, a list button by
# its title.
_FOCUSED = """() => {
  const node = document.activeElement
  if (node.type === 'checkbox') return node.getAttribute('aria-label')
  return node.querySelector('.dup-list-title')?.textContent ?? node.tagName
}"""


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        launched = playwright.chromium.launch(headless=True)
        stack.callback(launched.close)
        yield launched


def _context(browser: Browser, width: int, scheme: str = "light") -> BrowserContext:
    context = browser.new_context(
        viewport={"width": width, "height": 900},
        locale="en-US",
        timezone_id="UTC",
        color_scheme=cast("Any", scheme),
    )
    context.grant_permissions(["clipboard-read", "clipboard-write"], origin=_ORIGIN)
    return context


def _open(context: BrowserContext, url: str = _VIEW_URL) -> Page:
    page = context.new_page()
    _serve_cohort(page)
    page.goto(url)
    return page


def _list(page: Page) -> Any:
    return page.get_by_role("list", name="Works held more than once")


def _row(page: Page, title: str) -> Any:
    return _list(page).get_by_role("button", name=title)


def _detail_heading(page: Page, name: str) -> Any:
    return page.get_by_role("heading", name=name, level=2)


def test_the_wide_view_counts_compares_keeps_and_copies_the_paths_not_kept(
    browser: Browser,
) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context, f"{_ORIGIN}/library?lens=all")
        page.get_by_role("group", name="Library views").get_by_role(
            "button", name="Duplicates"
        ).click()
        expect(page).to_have_url(_VIEW_URL)
        expect(page.get_by_role("heading", name="Library", level=1)).to_be_focused()

        # The summary and each tier's counts are the cohort's four groups.
        expect(page.locator(".dup-summary-text > p").first).to_have_text(
            "4 works are held more than once, with 5 extra copies. Move the "
            "copies you do not want out of the library folder, then rescan the "
            "library in Audiobookshelf."
        )
        expect(page.locator(".dup-tier-counts li")).to_have_text(
            [
                "Same file 1 work, 1 extra copy",
                "Same edition 1 work, 2 extra copies",
                "Same work 2 works, 2 extra copies",
            ]
        )
        expect(_list(page).locator(".dup-list-meta")).to_have_text(
            [
                "Mara Venn. Same file, 2 copies",
                "Petra Lund. Same edition, 3 copies",
                "Hal Okafor. Same work, 2 copies",
                "Lena Moreau. Same work, 2 copies",
            ]
        )
        # The translation pair recommends no copy, so it waits for a Keep.
        cartographer = page.get_by_role(
            "checkbox", name="Select The Cartographer's Daughter"
        )
        expect(cartographer).to_be_disabled()
        expect(cartographer).to_have_accessible_description(
            "Choose a copy to keep first"
        )

        # Opening a group compares its copies, and the differing rows say so.
        _row(page, "A Field Guide to Lanterns").click()
        heading = _detail_heading(page, "A Field Guide to Lanterns by Petra Lund")
        expect(heading).to_be_focused()
        detail = page.locator(".dup-detail")
        expect(detail.locator("tbody th[scope=row]")).to_have_text(
            [
                "Library",
                "Format",
                "Size differs",
                "ISBN or ASIN",
                "Publisher differs",
                "Year differs",
                "Language",
                "Path",
            ]
        )
        expect(detail.locator("tr.differs")).to_have_count(3)
        expect(detail.get_by_role("row", name="Size differs")).to_contain_text(
            "6.4 MB2.1 MB3.0 MB"
        )
        expect(detail.get_by_role("row", name="Publisher differs")).to_contain_text(
            "LarkspurNoneNone"
        )
        expect(detail.locator(".dup-reason")).to_have_text(
            "Recommended because it has the fullest edition details."
        )
        expect(detail.get_by_role("radio", name="Copy 1 Keep")).to_be_checked()
        expect(detail.locator("thead th").nth(0)).to_contain_text("Recommended")

        # The keyboard reaches each row's checkbox and button, in list order,
        # passing over the checkbox that cannot be selected yet.
        page.get_by_role("button", name="Select all 3 with a copy to keep").focus()
        reached = []
        for _ in range(7):
            page.keyboard.press("Tab")
            reached.append(page.evaluate(_FOCUSED))
        assert reached == [
            "Select The Salt Road",
            "The Salt Road",
            "Select A Field Guide to Lanterns",
            "A Field Guide to Lanterns",
            "Select Night Ferry",
            "Night Ferry",
            "The Cartographer's Daughter",
        ]
        page.keyboard.press("Enter")
        expect(
            _detail_heading(page, "The Cartographer's Daughter by Lena Moreau")
        ).to_be_focused()
        expect(page.locator(".dup-reason")).to_have_text(
            "The copies are in different languages, so none is recommended."
        )
        expect(page.locator(".dup-detail").get_by_role("radio")).to_have_count(2)
        expect(page.locator(".dup-detail input[type=radio]:checked")).to_have_count(0)
        # Tab reaches the Keep radios after the heading; an arrow keeps the
        # second copy, and the work can then be selected.
        page.keyboard.press("Tab")
        expect(page.get_by_role("radio", name="Copy 1 Keep")).to_be_focused()
        page.keyboard.press("ArrowRight")
        expect(page.get_by_role("radio", name="Copy 2 Keep")).to_be_checked()
        expect(cartographer).to_be_enabled()
        cartographer.focus()
        page.keyboard.press("Space")
        expect(cartographer).to_be_checked()
        batch = page.get_by_role("group", name="Several works at once")
        expect(batch).to_contain_text("1 work, 1 copy to remove")

        batch.get_by_role("button", name="Select all 4 with a copy to keep").click()
        expect(batch).to_contain_text("4 works, 5 copies to remove")
        batch.get_by_role("button", name="Copy 5 paths").click()
        expect(batch.get_by_role("status")).to_have_text(
            "Copied 5 paths, one per line. The copies to keep are not in the list."
        )
        assert page.evaluate("() => navigator.clipboard.readText()") == "\n".join(
            _NOT_KEPT
        )
        batch.get_by_role("button", name="Clear selection").click()
        expect(page.get_by_role("checkbox", checked=True)).to_have_count(0)
    finally:
        context.close()


def test_a_phone_shows_the_list_then_one_group_and_all_duplicates_returns(
    browser: Browser,
) -> None:
    context = _context(browser, 390)
    try:
        page = _open(context)
        expect(_list(page)).to_be_visible()
        expect(page.locator(".dup-detail")).to_be_hidden()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), "list"

        _row(page, "Night Ferry").click()
        heading = _detail_heading(page, "Night Ferry by Hal Okafor")
        expect(heading).to_be_focused()
        expect(_list(page)).to_be_hidden()
        expect(page.locator(".dup-detail tr.differs th")).to_have_text(
            [
                "Format differs",
                "Size differs",
                "Running time differs",
                "Narrator differs",
            ]
        )
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), "group"

        page.get_by_role("button", name="All duplicates").click()
        expect(_list(page)).to_be_visible()
        expect(heading).to_be_hidden()
        expect(_row(page, "Night Ferry")).to_be_focused()
    finally:
        context.close()


def test_320_pixels_with_200_percent_text_reads_whole_in_both_themes(
    browser: Browser,
) -> None:
    context = _context(browser, 320)
    try:
        page = _open(context)
        expect(_list(page)).to_be_visible()
        set_root_text(page, "200%")
        chip = page.locator('.dup-tier-counts .dup-tier[data-tier="same_work"]')
        light = chip.evaluate("node => getComputedStyle(node).color")
        for scheme in ("light", "dark"):
            if scheme == "dark":
                page.emulate_media(color_scheme="dark")
                # The dark theme draws the view in its own colours.
                page.wait_for_function(
                    "light => getComputedStyle(document.querySelector("
                    "'.dup-tier-counts .dup-tier[data-tier=same_work]')).color !== light",
                    arg=light,
                    timeout=5_000,
                )
            expect(_list(page)).to_be_visible()
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), f"{scheme} list"
            assert page.evaluate(_CUT_OFF) == [], f"{scheme} list"
            _row(page, "The Cartographer's Daughter").click()
            expect(
                _detail_heading(page, "The Cartographer's Daughter by Lena Moreau")
            ).to_be_visible()
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), f"{scheme} group"
            assert page.evaluate(_CUT_OFF) == [], f"{scheme} group"
            page.get_by_role("button", name="All duplicates").click()
    finally:
        context.close()
