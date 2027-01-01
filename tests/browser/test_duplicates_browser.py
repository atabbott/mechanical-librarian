"""Library's Duplicates view, in the exact built shell (#1342).

The view switch reaches Duplicates and focus lands on the heading. The view
sits in Works' frame, as wide as Works' with a list column as wide, and the
list scrolls on its own (#2194). The summary and the per-tier counts are the
cohort's groups counted; a group opens beside the list with its copies
compared row by row and the rows that differ say so in their text. Keep
radios choose the copy to keep, a work with none recommended cannot be
selected until one is chosen, and Select all then Copy puts the copies not
kept on the clipboard, one path per line. The list's checkboxes and buttons
and a group's Keep radios answer the keyboard. Under the comparison come the
summary, the note that the comparison of files is still running, the
pairs, the counts of items and files not compared and the works resolved. A
copy that is not a work, an extra file inside a work and a link each say
where they are and which copy they are the same file as (#1344). On a phone the list and one group take
turns, the Match control stays in the list column, the notes follow the
list, and an open group shows only itself; at 320 pixels with 200% text the
page never scrolls sideways in either theme and the first copy of a group
reads whole inside its box.

The served shell and cohort are `_serve_cohort`'s, under the production CSP;
the duplicates read is the cohort's (`fidelity_cohort._duplicates`).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from contextlib import ExitStack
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

from tests.browser.cohort_page import serve_cohort as _serve_cohort
from tests.browser.fidelity_cohort import rich_payload
from tests.browser.text_size import set_root_text

_ORIGIN = "https://react-platform.invalid"
_VIEW_URL = f"{_ORIGIN}/library?lens=all&view=duplicates"
_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"
# The view's visible text boxes that are cut off: wider than their own box, or
# past the window's right edge. The comparison's copies scroll inside its own
# box, so their cells are checked by `_FIRST_COPY` instead.
_CUT_OFF = """() => Array.from(
  document.querySelectorAll(
    '.dup-summary-text p, .dup-tier-counts li, .dup-batch button, .dup-batch p,'
      + ' .dup-select button, .dup-select label, .dup-list button,'
      + ' .dup-coverage, .dup-transient, .dup-leave, .dup-leave button,'
      + ' .dup-match .cm-dropdown-trigger > span,'
      + ' .dup-back, .dup-group-head, .dup-reason, .dup-others p, .dup-others li,'
      + ' .dup-grid tbody th',
  ),
).filter((node) => {
  const box = node.getBoundingClientRect()
  // A batch button ends inside the batch box, and a list control inside the
  // list column, not only inside the window.
  const holder = (node.closest('.dup-batch') ?? node.closest('.dup-select'))
    ?.getBoundingClientRect()
  return box.width > 0
    && (node.scrollWidth > node.clientWidth + 1
      || box.right > Math.min(window.innerWidth, holder?.right ?? Infinity) + 0.5)
}).map((node) => node.textContent.slice(0, 40))"""

# The Library frame's width and its list column's width, as whole pixels.
_FRAME = """() => {
  const frame = document.querySelector('.library-workspace').getBoundingClientRect()
  const list = document.querySelector('.library-works').getBoundingClientRect()
  return [Math.round(frame.width), Math.round(list.width)]
}"""

# The cohort's copies that are not kept once The Cartographer's Daughter keeps
# its second copy, in list order: each other work selected keeps its
# recommended copy, and Lanterns, which recommends none, is not selected.
_NOT_KEPT = [
    "/books/R. Calloway/Lamplighter - Stories",
    "/books/Downloads/The Salt Road",
    "/books/Downloads/The Tidewater Letters.epub",
    "/books/Ines Calder/The Tidewater Letters/The Tidewater Letters (1).epub",
    "/books/Shelf/The Tidewater Letters.epub",
    "/audiobooks/Hal Okafor/Night Ferry (MP3)",
    "/books/Lena Moreau/The Cartographer's Daughter",
]

# Each row's first copy cell that is not wholly inside the comparison's
# visible box, and whether the second copy visibly starts inside it.
_FIRST_COPY = """() => {
  const box = document.querySelector('.dup-detail .dup-grid-scroll').getBoundingClientRect()
  const rows = Array.from(document.querySelectorAll('.dup-detail .dup-grid tr'))
  const cell = (row, i) => Array.from(
    row.querySelectorAll(':scope > th[scope=col], :scope > td'),
  ).filter((node) => node.getClientRects().length)[i]
  const outside = rows.map((row) => cell(row, 0)).filter((node) => {
    const at = node.getBoundingClientRect()
    return at.left < box.left - 0.5 || at.right > box.right + 0.5
      || node.scrollWidth > node.clientWidth + 1
  }).map((node) => node.textContent.slice(0, 40))
  const second = cell(rows[1], 1).getBoundingClientRect()
  // The "Recommended" chip, when Copy 1 has it, stays inside its column: at
  // 320 px with 200% text it is wider than the column, so it wraps, never
  // clips.
  const head = cell(rows[0], 0)
  const chip = head.querySelector('.dup-recommended')
  if (chip && (chip.scrollWidth > chip.clientWidth + 1
      || chip.getBoundingClientRect().right > head.getBoundingClientRect().right + 0.5)) {
    outside.push(chip.textContent)
  }
  return { outside, secondStarts: second.left < box.right - 8 }
}"""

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
        expect(page.locator(".library-works")).to_be_visible()
        works = page.evaluate(_FRAME)
        page.get_by_role("group", name="Library views").get_by_role(
            "button", name="Duplicates"
        ).click()
        expect(page).to_have_url(_VIEW_URL)
        expect(page.get_by_role("heading", name="Library", level=1)).to_be_focused()
        # The same frame as Works: as wide, with a list column as wide (#2194).
        expect(_list(page)).to_be_visible()
        assert page.evaluate(_FRAME) == works
        # The list column scrolls on its own, held in view like Works' list.
        assert page.evaluate(
            "() => { const style = getComputedStyle(document.querySelector('.library-works'));"
            " return [style.position, style.overflowY] }"
        ) == ["sticky", "auto"]
        # The list column has its heading, count, Match and search.
        column = page.get_by_role("region", name="Duplicates")
        expect(
            column.get_by_role("heading", name="Duplicates", level=2)
        ).to_be_visible()
        expect(column.locator(".library-works-heading span")).to_have_text(
            "7 works · 9 extra copies · 1 link"
        )
        expect(column.get_by_role("combobox", name="Match")).to_have_text(
            "Same title and any author"
        )
        expect(
            column.get_by_role("searchbox", name="Search title or author")
        ).to_be_visible()

        # The summary and each tier's counts are the cohort's five groups.
        expect(page.locator(".dup-summary-text > p").first).to_have_text(
            "7 works are held more than once, with 9 extra copies and 1 link. Move the "
            "copies you do not want out of the library folder, then rescan the "
            "library in Audiobookshelf."
        )
        expect(page.locator(".dup-tier-counts li")).to_have_text(
            [
                "Same file 3 works, 4 extra copies, 1 link",
                "Same edition 1 work, 1 extra copy",
                "Same work 3 works, 4 extra copies",
            ]
        )
        expect(_list(page).locator(".dup-list-meta")).to_have_text(
            [
                "Ruth Calloway. Same file, 2 copies",
                "Mara Venn. Same file, 2 copies",
                "Ines Calder. Same file, 3 copies, 1 link",
                "Tomas Reyes. Same edition, 2 copies",
                "Petra Lund. Same work, 3 copies",
                "Hal Okafor. Same work, 2 copies",
                "Lena Moreau. Same work, 2 copies",
            ]
        )
        # Below the list: the pairs, the items not compared, and the work
        # resolved since the last scan (#1344 lists the other copies).
        others = page.locator(".dup-others")
        expect(
            others.get_by_role("heading", name="Ebook and audiobook pairs")
        ).to_be_visible()
        expect(others.get_by_role("listitem")).to_have_text(
            ["The Quiet Engine by June Asare: EPUB and M4B"]
        )
        expect(others.locator("p")).to_have_text(
            [
                "Mechanical Librarian has not finished comparing the files in the "
                "library folders. Copies it has not compared yet are not listed.",
                "These are kept apart from the copies above.",
                "1,287 Audiobookshelf items are not compared because Mechanical "
                "Librarian can’t see their folders.",
                "2 Audiobookshelf items hold several books and none is their main "
                "file, so they are not compared.",
                "1 file could not be read, so it is not compared.",
                "Resolved since the last scan: Paper Moons now has one copy.",
            ]
        )
        # The tie, the translation pair and Lanterns, whose AZW3 was never
        # read, recommend no copy, so each waits for a Keep.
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
                "Format differs",
                "Size differs",
                "ISBN or ASIN",
                "Publisher differs",
                "Year differs",
                "Language",
                "Path",
            ]
        )
        expect(detail.locator("tr.differs")).to_have_count(4)
        # The AZW3 is never read; it is still one of the work's copies, and
        # what its report would state reads "Not read", never "None".
        expect(detail.get_by_role("row", name="Format differs")).to_contain_text(
            "EPUBEPUBAZW3"
        )
        expect(detail.get_by_role("row", name="Size differs")).to_contain_text(
            "6.4 MB2.1 MB3.0 MB"
        )
        expect(detail.get_by_role("row", name="Publisher differs")).to_contain_text(
            "LarkspurNoneNot read"
        )
        expect(detail.get_by_role("row", name="Language")).to_contain_text(
            "EnglishEnglishNot read"
        )
        expect(detail.locator(".dup-reason")).to_have_text(
            "Mechanical Librarian has not read every copy, so none is recommended."
        )
        expect(detail.locator("input[type=radio]:checked")).to_have_count(0)
        expect(detail.locator(".dup-recommended")).to_have_count(0)
        expect(
            page.get_by_role("checkbox", name="Select A Field Guide to Lanterns")
        ).to_be_disabled()

        # The keyboard reaches each row's checkbox and button, in list order,
        # passing over the checkbox that cannot be selected yet.
        page.get_by_role("button", name="Select all 4").focus()
        reached = []
        for _ in range(11):
            page.keyboard.press("Tab")
            reached.append(page.evaluate(_FOCUSED))
        assert reached == [
            "Select The Lamplighter",
            "The Lamplighter",
            "Select The Salt Road",
            "The Salt Road",
            "Select The Tidewater Letters",
            "The Tidewater Letters",
            "Winter Orchard",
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
        expect(column.locator(".dup-batch-count")).to_have_text("1 work selected.")

        column.get_by_role("button", name="Select all 5").click()
        expect(column.locator(".dup-batch-count")).to_have_text("5 works selected.")
        column.get_by_role("button", name="Copy 7 paths").click()
        expect(column.locator(".dup-batch-note")).to_have_text(
            "Copied 7 paths, one per line. The copies to keep are not in the list."
        )
        assert page.evaluate("() => navigator.clipboard.readText()") == "\n".join(
            _NOT_KEPT
        )
        column.get_by_role("button", name="Clear selection").click()
        expect(page.get_by_role("checkbox", checked=True)).to_have_count(0)
        column.get_by_role("button", name="View details").click()
        notes = page.get_by_role("group", name="Comparison details")
        expect(notes).to_be_focused()
        expect(notes.get_by_text("1,287 Audiobookshelf items")).to_be_in_viewport()
    finally:
        context.close()


def test_comparison_details_and_leaving_with_choices_keep_keyboard_focus(
    browser: Browser,
) -> None:
    context = _context(browser, 390)
    try:
        page = _open(context)
        column = page.get_by_role("region", name="Duplicates")
        expect(column.get_by_text("Comparison incomplete")).to_be_visible()
        notice = column.locator(".dup-coverage")
        expect(notice).to_contain_text("1,287 items")
        expect(notice).to_contain_text("2 items have no main file.")
        expect(notice).to_contain_text("1 file could not be read.")
        column.get_by_role("button", name="View details").click()
        notes = page.get_by_role("group", name="Comparison details")
        expect(notes).to_be_focused()
        expect(notes).to_be_in_viewport()
        selected = page.get_by_role("checkbox", name="Select The Salt Road")
        selected.check()
        works = page.get_by_role("combobox", name="Library view")
        works.focus()
        works.select_option("works")
        dialog = page.get_by_role("dialog", name="Leave Duplicates?")
        expect(dialog.get_by_role("button", name="Stay in Duplicates")).to_be_focused()
        page.keyboard.press("Escape")
        expect(dialog).to_have_count(0)
        expect(works).to_be_focused()
        expect(selected).to_be_checked()
        works.focus()
        works.select_option("works")
        dialog.get_by_role("button", name="Leave and clear choices").click()
        expect(page.get_by_role("heading", name="Works", exact=True)).to_be_visible()
        page.get_by_role("combobox", name="Library view").select_option("duplicates")
        expect(selected).not_to_be_checked()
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
        # The Match control stays in the list column, above the list, and the
        # summary and notes follow the list.
        match = page.get_by_role("region", name="Duplicates").get_by_role(
            "combobox", name="Match"
        )
        expect(match).to_be_visible()
        assert page.evaluate(
            "() => document.querySelector('.dup-match')"
            ".getBoundingClientRect().bottom < document.querySelector('.dup-list')"
            ".getBoundingClientRect().top && document.querySelector('.dup-others')"
            ".getBoundingClientRect().top > document.querySelector('.dup-list')"
            ".getBoundingClientRect().bottom"
        )

        _row(page, "Night Ferry").click()
        heading = _detail_heading(page, "Night Ferry by Hal Okafor")
        expect(heading).to_be_focused()
        expect(_list(page)).to_be_hidden()
        # An open group shows only itself and the way back.
        expect(page.locator(".dup-summary-text")).to_have_count(0)
        expect(match).to_be_hidden()
        expect(page.locator(".dup-others")).to_have_count(0)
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
        # One work selected shows the batch box with both of its buttons.
        page.get_by_role("checkbox", name="Select The Salt Road").check()
        expect(page.locator(".dup-batch .dup-clear")).to_be_visible()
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
            page.get_by_role("combobox", name="Library view").select_option("works")
            leave = page.get_by_role("dialog", name="Leave Duplicates?")
            expect(leave).to_be_visible()
            assert page.evaluate(_CUT_OFF) == [], f"{scheme} leave"
            leave.get_by_role("button", name="Stay in Duplicates").click()
            expect(leave).to_have_count(0)
            _row(page, "The Cartographer's Daughter").click()
            expect(
                _detail_heading(page, "The Cartographer's Daughter by Lena Moreau")
            ).to_be_visible()
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), f"{scheme} group"
            assert page.evaluate(_CUT_OFF) == [], f"{scheme} group"
            # Copy 1 reads whole inside the comparison's box, and Copy 2
            # visibly starts beside it.
            assert page.evaluate(_FIRST_COPY) == {
                "outside": [],
                "secondStarts": True,
            }, f"{scheme} group"
            page.get_by_role("button", name="All duplicates").click()
            # The Salt Road recommends its first copy, so it carries the chip.
            _row(page, "The Salt Road").click()
            expect(_detail_heading(page, "The Salt Road by Mara Venn")).to_be_visible()
            expect(page.locator(".dup-detail .dup-recommended")).to_have_count(1)
            assert page.evaluate(_FIRST_COPY)["outside"] == [], f"{scheme} chip"
            page.get_by_role("button", name="All duplicates").click()
    finally:
        context.close()


def test_1440_pixels_with_200_percent_text_keeps_the_selection_row_in_its_column(
    browser: Browser,
) -> None:
    """At 200% text the list column is narrow for its selection controls, so
    their row wraps rather than running into the comparison (#2194)."""
    context = _context(browser, 1440)
    try:
        page = _open(context)
        expect(_list(page)).to_be_visible()
        set_root_text(page, "200%")
        select = page.locator(".dup-select")
        expect(select).to_be_visible()
        inside = select.evaluate(
            """row => {
              const column = row.closest('.library-works').getBoundingClientRect()
              return [...row.children].every(
                child => child.getBoundingClientRect().right <= column.right + 0.5)
            }"""
        )
        assert inside
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert page.evaluate(_CUT_OFF) == []
    finally:
        context.close()


# Where the list column and the focused work sit after a page move: the
# column's own scroll, and whether the focused row is inside both the column
# and the window.
_AFTER_PAGE_MOVE = """() => {
  const column = document.querySelector('.library-works').getBoundingClientRect()
  const row = document.activeElement.getBoundingClientRect()
  return {
    scrollTop: Math.round(document.querySelector('.library-works').scrollTop),
    title: document.activeElement.querySelector('.dup-list-title')?.textContent ?? null,
    inColumn: row.top >= column.top - 1 && row.bottom <= column.bottom + 1,
    inWindow: row.top >= -1 && row.bottom <= window.innerHeight + 1,
  }
}"""


def _hex(text: str) -> str:
    """A key in the read's form: 64 hex digits."""
    return hashlib.sha256(text.encode()).hexdigest()


def _shared_folders(route: Route) -> None:
    """Answer the duplicates read with both copies of each work in one folder."""
    read = cast("dict[str, Any]", rich_payload(route.request.url))
    for group in read["groups"]:
        for member in group["members"]:
            member["path"] = f"/books/Together/{group['title']}"
    route.fulfill(content_type="application/json", body=json.dumps(read))


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize(("width", "text"), [(1440, None), (320, "200%")])
def test_folders_that_hold_a_copy_to_keep_are_named_whole_and_not_copied(
    browser: Browser, width: int, text: str | None, scheme: str
) -> None:
    context = _context(browser, width, scheme)
    try:
        page = context.new_page()
        _serve_cohort(page)
        page.route("**/api/v1/library/duplicates*", _shared_folders)
        page.goto(_VIEW_URL)
        expect(_list(page)).to_be_visible()
        if text:
            set_root_text(page, text)
        page.get_by_role("checkbox", name="Select Night Ferry").click()
        button = page.get_by_role("button", name="Copy paths")
        expect(button).to_have_attribute("aria-disabled", "true")
        expect(page.locator(".dup-batch-left")).to_contain_text("No paths to copy")
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert page.evaluate(_CUT_OFF) == []
    finally:
        context.close()


def _thirty_groups(route: Route) -> None:
    """Answer the duplicates read with 30 groups cloned from the cohort's."""
    read = cast("dict[str, Any]", rich_payload(route.request.url))
    base = read["groups"]
    groups = []
    for i in range(30):
        group = json.loads(json.dumps(base[i % len(base)]))
        group["key"] = _hex(f"paged-{i}")
        group["title"] = f"Volume {i + 1:02d}"
        for j, member in enumerate(group["members"]):
            member["key"] = _hex(f"paged-{i}-{j}")
        if group.get("recommended"):
            group["recommended"] = group["members"][0]["key"]
        groups.append(group)
    read["groups"] = groups
    route.fulfill(content_type="application/json", body=json.dumps(read))


@pytest.mark.parametrize(("width", "text"), [(1440, None), (320, "200%")])
def test_a_page_move_starts_the_next_page_at_its_top_with_focus_on_its_first_work(
    browser: Browser, width: int, text: str | None
) -> None:
    context = _context(browser, width)
    try:
        page = context.new_page()
        _serve_cohort(page)
        page.route("**/api/v1/library/duplicates*", _thirty_groups)
        page.goto(_VIEW_URL)
        expect(_list(page)).to_be_visible()
        if text:
            set_root_text(page, text)
        # Scroll to the pager at the list's end, as the owner would, and move.
        _list(page).hover()
        for _ in range(12):
            page.mouse.wheel(0, 600)
        page.wait_for_function(
            # The column scrolls on its own when wide, with the page on a phone.
            "() => document.querySelector('.library-works').scrollTop > 0"
            " || window.scrollY > 0"
        )
        page.get_by_role("button", name="Next").click()
        expect(page.get_by_text("Page 2")).to_be_visible()
        page.wait_for_function(
            "() => document.activeElement.closest('.dup-list') !== null"
        )
        # The column settles at its top once the router's scroll has run.
        page.wait_for_function(
            f"() => {{ const at = ({_AFTER_PAGE_MOVE})();"
            " return at.scrollTop === 0 && at.inColumn && at.inWindow }"
        )
        assert page.evaluate(_AFTER_PAGE_MOVE) == {
            "scrollTop": 0,
            "title": "Volume 26",
            "inColumn": True,
            "inWindow": True,
        }
    finally:
        context.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_copies_that_are_not_works_say_where_they_are_and_which_file_they_are(
    browser: Browser, width: int
) -> None:
    """The Tidewater Letters is one work whose file is also in a folder not
    added, an extra file inside the work and a link (#1344): each copy says
    where it is and which copy it is the same file as, the link is named and
    counted apart, and the copies that are not works state their library,
    format and size."""
    context = _context(browser, width)
    try:
        page = _open(context)
        _row(page, "The Tidewater Letters").click()
        expect(
            _detail_heading(page, "The Tidewater Letters by Ines Calder")
        ).to_be_focused()
        detail = page.locator(".dup-detail")
        expect(detail.locator(".dup-group-head")).to_contain_text("3 copies, 1 link")
        expect(detail.locator(".dup-reason")).to_have_text(
            "The files are identical. Recommended because it is the only copy "
            "that is a work in Audiobookshelf."
        )
        expect(detail.locator("thead th[scope=col]")).to_have_text(
            [
                "Copy 1KeepRecommendedLink to the same file as Copy 4.",
                "Copy 2Not added to Audiobookshelf. Same file as Copy 1.",
                "Copy 3Extra file in a work. Same file as Copy 1.",
                "Copy 4, a linkNot added to Audiobookshelf."
                "Link to the same file as Copy 1. Removing it frees no space.",
            ]
        )
        for row, value in (
            ("Library", "Household ebooks" * 4),
            ("Format", "EPUB" * 4),
            ("Size", "2.4 MB" * 4),
        ):
            expect(detail.get_by_role("row", name=row)).to_contain_text(value)
        expect(
            detail.get_by_role("button", name="Copy path Copy 4, a link")
        ).to_be_visible()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert page.evaluate(_CUT_OFF) == []
    finally:
        context.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_works_of_other_titles_that_hold_one_file_show_how_they_differ(
    browser: Browser, width: int
) -> None:
    """The Lamplighter is two works whose titles and authors differ and whose
    files are one (#1344): the comparison shows both rows, marked."""
    context = _context(browser, width)
    try:
        page = _open(context)
        _row(page, "The Lamplighter").click()
        expect(
            _detail_heading(page, "The Lamplighter by Ruth Calloway")
        ).to_be_focused()
        detail = page.locator(".dup-detail")
        expect(detail.locator("tbody th[scope=row]").first).to_have_text(
            "Title differs"
        )
        expect(detail.get_by_role("row", name="Title differs")).to_contain_text(
            "The LamplighterLamplighter: Stories"
        )
        expect(detail.get_by_role("row", name="Author differs")).to_contain_text(
            "Ruth CallowayR. Calloway"
        )
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert page.evaluate(_CUT_OFF) == []
    finally:
        context.close()
