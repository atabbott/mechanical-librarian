"""Library's Names view, in the exact built shell (#1522).

The view switch reaches Names and focus lands on the heading. The view sits in
Works' frame, as wide as Works' with a list column as wide, and the list
scrolls on its own. The column states each role's groups, the rule a group
follows, a library choice (the cohort has two libraries) and the Authors or
Narrators switch. Each group's row shows its first two forms, each its own
element, how many more, and its works. A group opens beside the list with the
differences it has, every form as stored with its works, the forms that look
the same marked, and the forms past 16 counted. A form lists its works, 20 to a
page, each opening in Library. The library with no names under several forms
says so in the owner's words. Every control answers the keyboard. On a phone
the list and one group take turns, and All names returns focus to the group's
row; at 320 pixels with 200% text the page never scrolls sideways and no text
is cut off, in either theme.

The served shell and cohort are `_serve_cohort`'s, under the production CSP;
the reads are the cohort's, answered by the real read model
(`fidelity_cohort._names`).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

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
from tests.browser.fidelity_cohort import LIBRARY_WORKS, rich_payload
from tests.browser.text_size import set_root_text

_ORIGIN = "https://react-platform.invalid"
_VIEW_URL = f"{_ORIGIN}/library?lens=all&view=names"
_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"
# The view's visible text boxes that are cut off: wider than their own box, or
# past the window's right edge.
_CUT_OFF = """() => Array.from(
  document.querySelectorAll(
    '.library-view-switch button, .library-works-heading > *, .names-rule,'
      + ' .names-library .cm-dropdown-trigger > span, .names-role button,'
      + ' .names-list button > span, .names-back, .names-differ,'
      + ' .names-forms button > span, .names-more-forms, .names-choose,'
      + ' .names-works h2, .names-work-list a, .names-work-authors li,'
      + ' .library-pager > *',
  ),
).filter((node) => {
  const box = node.getBoundingClientRect()
  return box.width > 0
    && (node.scrollWidth > node.clientWidth + 1 || box.right > window.innerWidth + 0.5)
}).map((node) => node.textContent.slice(0, 40))"""
# The Library frame's width and its list column's width, as whole pixels.
_FRAME = """() => {
  const frame = document.querySelector('.library-workspace').getBoundingClientRect()
  const list = document.querySelector('.library-works').getBoundingClientRect()
  return [Math.round(frame.width), Math.round(list.width)]
}"""

# How far, in whole pixels, the detail stops short of the frame's bottom.
_DETAIL_SHORT_OF_FRAME = """() => Math.round(
  document.querySelector('.library-workspace').getBoundingClientRect().bottom
    - document.querySelector('.workspace-detail').getBoundingClientRect().bottom
)"""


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
    _serve_cohort(page)
    page.goto(url)
    return page


def _list(page: Page, role: str = "Authors") -> Any:
    return page.get_by_role("list", name=f"{role} under more than one form")


def _rows(page: Page, role: str = "Authors") -> Any:
    return _list(page, role).get_by_role("button")


def _detail(page: Page) -> Any:
    return page.get_by_role("region", name="Forms in this group")


def _search(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


def _listed(work_id: str, title: str) -> dict[str, object]:
    """A Library row, without a review case, for a work the names list."""
    caseless = next(work for work in LIBRARY_WORKS if work["review_case_id"] is None)
    return {**caseless, "work_id": work_id, "title": title}


def _rendered(locator: Any) -> list[str]:
    """Each element's text as rendered, where collapsed spaces would show."""
    return cast(
        "list[str]", locator.evaluate_all("nodes => nodes.map(n => n.innerText)")
    )


def test_the_wide_view_lists_groups_opens_one_and_pages_a_forms_works(
    browser: Browser,
) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context, f"{_ORIGIN}/library?lens=all")
        expect(page.locator(".library-works")).to_be_visible()
        works = page.evaluate(_FRAME)
        page.get_by_role("group", name="Library views").get_by_role(
            "button", name="Names"
        ).click()
        expect(page).to_have_url(_VIEW_URL)
        expect(page.get_by_role("heading", name="Library", level=1)).to_be_focused()
        expect(_list(page)).to_be_visible()
        # The same frame as Works, and a list column that scrolls on its own.
        assert page.evaluate(_FRAME) == works
        assert page.evaluate(
            "() => { const style = getComputedStyle(document.querySelector('.library-works'));"
            " return [style.position, style.overflowY] }"
        ) == ["sticky", "auto"]
        column = page.get_by_role("region", name="Names")
        expect(column.get_by_role("heading", name="Names", level=2)).to_be_visible()
        expect(column.locator(".library-works-heading span")).to_have_text(
            "52 author groups in 145 works · 2 narrator groups in 6 works"
        )
        expect(column.locator(".names-rule")).to_have_text(
            "Each group holds forms of a name that differ only in capital letters, "
            'spacing, quotation marks, dashes or "Family, Given" order. Initials, '
            "accents and other spellings stay apart."
        )
        expect(column.get_by_role("combobox", name="Library", exact=True)).to_have_text(
            "Spoken stories"
        )
        expect(
            column.get_by_role("group", name="Authors or narrators").get_by_role(
                "button", name="Authors"
            )
        ).to_have_attribute("aria-pressed", "true")

        # Each form is its own element; a group of three counts one more, and
        # the group of 19 forms counts 17 more.
        rows = _rows(page)
        expect(rows).to_have_count(50)
        expect(rows.nth(0).locator(".names-row-form")).to_have_text(
            ["Ada O'Hara", "Ada O’Hara"]
        )
        expect(rows.nth(0).locator(".names-row-more")).to_have_text("1 more")
        expect(rows.nth(0).locator(".names-row-works")).to_have_text("26 works")
        expect(rows.nth(1).locator(".names-row-more")).to_have_text("17 more")
        expect(rows.nth(2).locator(".names-row-more")).to_have_count(0)
        expect(page.locator(".names-choose")).to_have_text(
            "Choose a group to see its forms."
        )
        # With no group chosen the detail still reaches the frame's bottom.
        assert page.evaluate(_DETAIL_SHORT_OF_FRAME) <= 1

        # The groups take two pages, by the server's cursors; each move puts
        # focus on the new page's first group.
        column.get_by_role("button", name="Next").click()
        expect(column.get_by_text("Page 2")).to_be_visible()
        expect(rows).to_have_count(2)
        expect(rows.first).to_be_focused()
        column.get_by_role("button", name="Previous").click()
        expect(column.get_by_text("Page 1")).to_be_visible()
        expect(rows).to_have_count(50)
        expect(rows.first).to_be_focused()

        # The group over 16 forms lists 16 and counts the rest.
        rows.nth(1).click()
        detail = _detail(page)
        expect(detail).to_be_focused()
        expect(detail.locator(".names-differ")).to_have_text(
            "Differ in spacing · quotation marks or dashes · name order"
        )
        expect(detail.locator(".names-forms > li")).to_have_count(16)
        expect(detail.locator(".names-more-forms")).to_have_text(
            "3 more forms are not listed"
        )
        # A form renders exactly as stored: a doubled space shows as two.
        doubled = "Anne-Marie  D'Arcy"
        assert _rendered(rows.nth(1).locator(".names-row-form"))[0] == doubled
        assert _rendered(detail.locator(".names-form-text"))[0] == doubled
        detail.get_by_role("button").filter(has_text="Marie").first.click()
        under = page.locator(".names-works h2")
        assert _rendered(under) == [f"Works under {doubled}"]
        # Its one author is the chosen form, so its work has no authors line.
        expect(page.locator(".names-work-list > li")).to_have_count(1)
        expect(page.locator(".names-work-authors")).to_have_count(0)

        # A form's works: 20 to a page, each opening in Library.
        rows.nth(0).click()
        expect(detail.locator(".names-differ")).to_have_text(
            "Differ in quotation marks or dashes · name order"
        )
        expect(detail.locator(".names-form-text")).to_have_text(
            ["Ada O'Hara", "Ada O’Hara", "O'Hara, Ada"]
        )
        expect(detail.locator(".names-form-same")).to_have_count(0)
        expect(page.locator(".names-choose")).to_have_text(
            "Choose a form to see its works."
        )
        # Under an author form a work names only its other authors.
        detail.get_by_role("button", name="O'Hara, Ada 1 work").click()
        ferry = page.get_by_role("region", name="Works under O'Hara, Ada")
        expect(ferry.get_by_role("link")).to_have_text(["Night Ferry"])
        assert _rendered(ferry.locator(".names-work-authors li")) == ["Ben  Rowe"]
        detail.get_by_role("button", name="Ada O'Hara 23 works").click()
        held = page.get_by_role("region", name="Works under Ada O'Hara")
        links = held.get_by_role("link")
        expect(links).to_have_count(20)
        expect(links.first).to_have_text("A Map of Small Harbours")
        expect(held.locator(".names-work-authors")).to_have_count(0)
        # Each page move puts focus on the new page's first work.
        held.get_by_role("button", name="Next").click()
        expect(held.get_by_text("Page 2")).to_be_visible()
        expect(links).to_have_count(3)
        expect(links.first).to_be_focused()
        held.get_by_role("button", name="Previous").click()
        expect(held.get_by_text("Page 1")).to_be_visible()
        expect(links).to_have_count(20)
        expect(links.first).to_be_focused()
        held.get_by_role("button", name="Next").click()
        expect(held.get_by_text("Page 2")).to_be_visible()
        expect(links).to_have_text(
            ["Under the Lighthouse", "Voyage Notes", "Winter Anchorage"]
        )
        # The address holds tokens only, never a name.
        search = _search(page.url)
        assert set(search) == {"lens", "view", "library", "group", "form"}
        assert "O'Hara" not in page.url and "Hara" not in page.url
        # A work with a review case opens it; one without opens its Library row.
        hrefs = [links.nth(i).get_attribute("href") or "" for i in range(3)]
        opened = [_search(href) for href in hrefs]
        assert any(set(at) == {"lens", "preview"} for at in opened), hrefs
        row = next(at for at in opened if "work" in at)
        assert set(row) == {"lens", "q", "work"}
        assert row["work"][0].startswith("library_work_")
        at = hrefs.index(next(href for href in hrefs if "work=" in href))
        title = links.nth(at).inner_text()
        # The cohort's Library does not list the names' works, and an answer
        # without the work takes it out of the address. So the search is held,
        # and answered with the work's row (#2960).
        searches: list[Route] = []
        page.route(
            lambda url: "/api/v1/library?" in url and "&q=" in url,
            lambda route: searches.append(route),
        )
        links.nth(at).click()
        page.wait_for_url(lambda url: "work=library_work_" in url)
        expect(page.locator(".library-works")).to_be_visible()
        deadline = time.monotonic() + 30
        while not searches and time.monotonic() < deadline:
            page.wait_for_timeout(50)
        assert searches, "Library did not read the search"
        assert _search(page.url) == row
        answer = rich_payload(searches[0].request.url)
        answer["items"] = [_listed(row["work"][0], title)]
        for search_read in searches:
            search_read.fulfill(json=answer)
        expect(page.get_by_role("heading", name=title, level=2)).to_be_visible()
        assert _search(page.url) == row
    finally:
        context.close()


def test_narrators_show_a_case_group_and_a_composition_only_pair(
    browser: Browser,
) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context)
        expect(_list(page)).to_be_visible()
        page.get_by_role("group", name="Authors or narrators").get_by_role(
            "button", name="Narrators"
        ).click()
        expect(_list(page, "Narrators")).to_be_visible()
        assert _search(page.url)["role"] == ["narrators"]
        rows = _rows(page, "Narrators")
        expect(rows).to_have_count(2)
        expect(rows.nth(0).locator(".names-row-form")).to_have_text(
            ["One, Reader", "READER ONE"]
        )
        rows.nth(0).click()
        expect(_detail(page).locator(".names-differ")).to_have_text(
            "Differ in capital letters · name order"
        )
        rows.nth(1).click()
        detail = _detail(page)
        expect(detail.locator(".names-differ")).to_have_text(
            "Differ in how accents are stored"
        )
        # The two forms look the same, so each says so in words.
        expect(detail.locator(".names-form-same")).to_have_text(
            ["Looks the same as another form", "Looks the same as another form"]
        )
        texts = detail.locator(".names-form-text").all_text_contents()
        assert len(texts) == 2 and texts[0] != texts[1]
        detail.get_by_role("button").nth(1).click()
        held = page.get_by_role("region", name=f"Works under {texts[1]}")
        expect(held.get_by_role("link")).to_have_count(1)
        # Under a narrator form a work keeps its whole authors line.
        expect(held.locator(".names-work-authors li")).to_have_count(1)
    finally:
        context.close()


def test_a_library_with_none_says_so_and_the_choice_is_kept_in_the_address(
    browser: Browser,
) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context)
        expect(_list(page)).to_be_visible()
        page.get_by_role("combobox", name="Library", exact=True).click()
        page.get_by_role("option", name="Household ebooks").click()
        expect(
            page.get_by_text("No author or narrator appears under more than one form.")
        ).to_be_visible()
        assert _search(page.url)["library"] == ["ebooks"]
        # No counts, role switch or list for a library with none.
        expect(page.locator(".library-works-heading span")).to_have_count(0)
        expect(page.get_by_role("group", name="Authors or narrators")).to_have_count(0)
        expect(page.locator(".workspace-detail")).to_have_count(0)
        page.reload()
        expect(page.get_by_role("combobox", name="Library", exact=True)).to_have_text(
            "Household ebooks"
        )
    finally:
        context.close()


def test_every_control_answers_the_keyboard(browser: Browser) -> None:
    context = _context(browser, 1440)
    try:
        page = _open(context)
        expect(_list(page)).to_be_visible()
        page.get_by_role("group", name="Library views").get_by_role(
            "button", name="File health"
        ).focus()
        page.keyboard.press("Tab")
        expect(page.get_by_role("combobox", name="Library", exact=True)).to_be_focused()
        page.keyboard.press("Tab")
        authors = page.get_by_role("button", name="Authors", exact=True)
        expect(authors).to_be_focused()
        page.keyboard.press("Tab")
        narrators = page.get_by_role("button", name="Narrators", exact=True)
        expect(narrators).to_be_focused()
        page.keyboard.press("Tab")
        expect(_rows(page).first).to_be_focused()
        page.keyboard.press("Enter")
        expect(_detail(page)).to_be_focused()
        page.keyboard.press("Tab")
        # The phone's back control is hidden here, so Tab reaches the forms.
        first_form = _detail(page).get_by_role("button", name="Ada O'Hara 23 works")
        expect(first_form).to_be_focused()
        page.keyboard.press("Enter")
        links = page.get_by_role("region", name="Works under Ada O'Hara").get_by_role(
            "link"
        )
        expect(links).to_have_count(20)
        for _ in range(3):
            page.keyboard.press("Tab")
        expect(links.first).to_be_focused()
        narrators.focus()
        page.keyboard.press("Enter")
        expect(_list(page, "Narrators")).to_be_visible()
    finally:
        context.close()


def test_a_phone_shows_the_list_then_one_group_and_all_names_returns(
    browser: Browser,
) -> None:
    context = _context(browser, 390)
    try:
        page = _open(context)
        expect(_list(page)).to_be_visible()
        expect(page.locator(".names-choose")).to_have_count(0)
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), "list"
        _rows(page).nth(0).click()
        detail = _detail(page)
        expect(detail).to_be_focused()
        expect(_list(page)).to_be_hidden()
        back = page.get_by_role("button", name="All names")
        expect(back).to_be_visible()
        detail.get_by_role("button", name="O'Hara, Ada 1 work").click()
        expect(
            page.get_by_role("region", name="Works under O'Hara, Ada").get_by_role(
                "link"
            )
        ).to_have_count(1)
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), "group"
        back.click()
        expect(_list(page)).to_be_visible()
        expect(_rows(page).nth(0)).to_be_focused()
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
        light = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
        for scheme in ("light", "dark"):
            if scheme == "dark":
                page.emulate_media(color_scheme="dark")
                page.wait_for_function(
                    "light => getComputedStyle(document.body).backgroundColor !== light",
                    arg=light,
                    timeout=5_000,
                )
            expect(_list(page)).to_be_visible()
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), f"{scheme} list"
            assert page.evaluate(_CUT_OFF) == [], f"{scheme} list"
            # The group of 19 forms, and a form's works with its pager.
            # Its first form, kept as stored with a doubled space, lists its works.
            _rows(page).nth(1).click()
            expect(page.locator(".names-more-forms")).to_be_visible()
            _detail(page).get_by_role("button").filter(has_text="Marie").first.click()
            expect(page.locator(".names-work-list > li")).to_have_count(1)
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), f"{scheme} group"
            assert page.evaluate(_CUT_OFF) == [], f"{scheme} group"
            page.get_by_role("button", name="All names").click()
            _rows(page).nth(0).click()
            # A work with another author, then a form's works with its pager.
            _detail(page).get_by_role("button", name="O'Hara, Ada 1 work").click()
            expect(page.locator(".names-work-authors li")).to_have_count(1)
            assert page.evaluate(_CUT_OFF) == [], f"{scheme} other author"
            _detail(page).get_by_role("button", name="Ada O'Hara 23 works").click()
            expect(page.locator(".names-works .library-pager")).to_be_visible()
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), f"{scheme} works"
            assert page.evaluate(_CUT_OFF) == [], f"{scheme} works"
            page.get_by_role("button", name="All names").click()
    finally:
        context.close()
