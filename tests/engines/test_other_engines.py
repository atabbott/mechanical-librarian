"""The main journeys, and the faults found so far, in Firefox and WebKit.

The browser tier runs the whole suite in Chromium. This short tier runs the
real service over the README demo library in the engines behind Firefox and
Safari. It asserts only what an owner sees, and nothing that differs between
engines by design, such as console text.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

import pytest
from playwright.sync_api import Page, Route, ViewportSize, expect, sync_playwright
from scripts.readme_screenshots import DESKTOP, PHONE, Shots, prepare

from tests.support.readme_demo import OWNER_PASSWORD, running_demo

_SIDEWAYS_OVERFLOW = "() => document.documentElement.scrollWidth - window.innerWidth"
_OPENS_LIVE_UPDATES = """() => new Promise((resolve) => {
  const stream = new EventSource('/api/v1/updates')
  const finish = (opened) => { stream.close(); resolve(opened) }
  stream.onopen = () => finish(true)
  stream.onerror = () => finish(false)
})"""
# How far the focused control reaches under the bar that finishes a draft.
_COVERED_BY_TRAY = """() => {
  const tray = document.querySelector('.cm-finish-tray')
  const control = document.activeElement
  if (control === document.body || tray.contains(control)) return 0
  const [bar, box] = [tray, control].map((element) => element.getBoundingClientRect())
  return box.top < bar.bottom ? Math.max(0, box.bottom - bar.top) : 0
}"""


@dataclass(frozen=True, slots=True)
class _Workspace:
    """The prepared demo in one engine, with its owner signed in."""

    shots: Shots
    cases: dict[str, str]

    def open(self, page: Page, path: str) -> None:
        """Open a path; the caller waits for what it needs to see there."""

        # Playwright's Firefox does not always report the page's load event.
        page.goto(f"{self.shots.origin}{path}", wait_until="domcontentloaded")

    def field(self, item: str, field: str) -> str:
        return f"/library?lens=all&preview={self.cases[item]}&field={field}"


@pytest.fixture(scope="module", params=("firefox", "webkit"), ids=("firefox", "webkit"))
def workspace(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[_Workspace]:
    """Complete setup and give write permission through the pages, in the engine."""

    root = tmp_path_factory.mktemp(request.param)
    with ExitStack() as stack:
        demo = stack.enter_context(
            running_demo(root / "demo", Path(os.environ["ML_REACT_ASSET_DIR"]))
        )
        playwright = stack.enter_context(sync_playwright())
        engine = {"firefox": playwright.firefox, "webkit": playwright.webkit}
        browser = engine[request.param].launch(headless=True)
        stack.callback(browser.close)
        shots = Shots(browser, demo.origin, root, root)
        page = prepare(shots, demo)
        attention = page.request.get(f"{demo.origin}/api/v1/attention").json()
        page.context.close()
        yield _Workspace(
            shots,
            {item["item"]: item["review_case_id"] for item in attention["items"]},
        )


@pytest.fixture
def viewport() -> ViewportSize:
    """The size a test opens at unless it names its own."""

    return DESKTOP


@pytest.fixture
def page(workspace: _Workspace, viewport: ViewportSize) -> Iterator[Page]:
    """A signed-in page at the test's size; an uncaught page error refuses it.

    The first test in an engine also answers for the errors setup's pages threw.
    """

    context = workspace.shots.context(viewport)
    yield context.new_page()
    context.close()
    # WebKit reports a read that the page's own navigation cancelled this way.
    errors = [
        error.message
        for error in workspace.shots.errors
        if not error.message.endswith("due to access control checks.")
    ]
    workspace.shots.errors.clear()
    assert errors == []


@pytest.mark.parametrize(
    ("viewport", "item", "title"),
    (
        (DESKTOP, "li_alice", "Alice's Adventures in Wonderland"),
        (PHONE, "li_moby", "Moby-Dick; or, The Whale"),
    ),
    ids=("desktop", "phone"),
)
def test_a_decision_is_kept_and_every_page_opens(
    workspace: _Workspace, page: Page, item: str, title: str
) -> None:
    page.context.clear_cookies()
    workspace.open(page, "/login")
    page.get_by_label("Password").fill(OWNER_PASSWORD)
    page.get_by_role("button", name="Sign in").click()
    expect(
        page.locator("main").get_by_role("heading", name="Library", exact=True)
    ).to_be_visible()

    workspace.open(page, workspace.field(item, "title"))
    page.get_by_text(title, exact=True).first.click()
    decided = page.get_by_role("button", name=re.compile("^Title Decided"))
    expect(decided).to_be_visible()
    page.reload(wait_until="domcontentloaded")
    expect(decided).to_be_visible()

    for path, heading in (
        ("/library?view=covers", "Covers"),
        ("/policy", "Library policy"),
        ("/policy?section=curation", "Curation"),
        ("/activity", "Activity"),
        ("/settings", "Settings"),
    ):
        workspace.open(page, path)
        expect(
            page.locator("main").get_by_role("heading", name=heading, exact=True)
        ).to_be_visible()
        assert page.evaluate(_SIDEWAYS_OVERFLOW) <= 0, path

    assert page.evaluate(_OPENS_LIVE_UPDATES)
    page.get_by_role("button", name="Sign out").click()
    page.wait_for_url(re.compile("/login"), wait_until="domcontentloaded")


@pytest.mark.parametrize("viewport", (PHONE,), ids=("phone",))
def test_choosing_another_field_keeps_the_page_where_it_was(
    workspace: _Workspace, page: Page
) -> None:
    """Safari's engine jumped up the page when the field changed (#2590)."""

    workspace.open(page, workspace.field("li_pride", "title"))
    for field in ("Publisher", "Title"):
        tab = page.locator(".field-filmstrip").get_by_role(
            "button", name=re.compile(f"^{field} ")
        )
        expect(tab).to_be_visible()
        page.wait_for_timeout(500)
        before = tab.evaluate(
            """tab => {
              const masthead = document.querySelector('.masthead')
              scrollBy(0, tab.getBoundingClientRect().top
                - masthead.getBoundingClientRect().bottom - 24)
              return scrollY
            }"""
        )
        assert before > 0
        tab.click()
        expect(tab).to_have_attribute("aria-current", "true")
        page.wait_for_timeout(500)
        # A shorter field can only bring the page up to its own end.
        end = page.evaluate(
            "() => document.documentElement.scrollHeight - window.innerHeight"
        )
        assert page.evaluate("scrollY") == pytest.approx(min(before, end), abs=2), field


@pytest.mark.parametrize(
    ("viewport", "after"),
    (
        (DESKTOP, {"width": 1920, "height": 1080}),
        (PHONE, {"width": 844, "height": 390}),
    ),
    ids=("widened-window", "turned-phone"),
)
def test_a_cover_choice_grows_with_its_cover(
    workspace: _Workspace, page: Page, after: ViewportSize
) -> None:
    """Safari's engine kept the first height and drew the cover over the rest."""

    workspace.open(page, workspace.field("li_frankenstein", "cover"))
    choices = page.locator(".library-cover-comparison .cover-choice")
    expect(choices).to_have_count(2)
    page.set_viewport_size(after)
    page.wait_for_timeout(500)
    gaps = choices.evaluate_all(
        """choices => choices.map((choice) => {
          const [cover, details] = ['.library-cover-image', '.library-cover-image + span']
            .map((part) => choice.querySelector(part).getBoundingClientRect())
          const evidence = choice.querySelector('.choice-evidence-toggle')
          return evidence.getBoundingClientRect().top - Math.max(cover.bottom, details.bottom)
        })"""
    )
    assert min(gaps) >= 0


def test_the_link_to_cover_switching_is_one_row_tall(
    workspace: _Workspace, page: Page
) -> None:
    """Safari's engine made it and its row three times as tall (#2591)."""

    workspace.open(page, "/policy?section=curation")
    link = page.locator("a.cm-policy-settings-value")
    expect(link).to_be_visible()
    heights = link.evaluate(
        "link => [link, link.parentElement]"
        ".map((element) => element.getBoundingClientRect().height)"
    )
    assert 44 <= min(heights)
    assert max(heights) <= 60


@pytest.mark.parametrize("viewport", ({"width": 768, "height": 1024},), ids=("tablet",))
def test_activity_details_stay_inside_their_row(
    workspace: _Workspace, page: Page
) -> None:
    """Safari's engine drew them past its edge at tablet width (#2591)."""

    workspace.open(page, "/activity")
    rows = page.locator(".cm-activity-event-group article")
    expect(rows.first).to_be_visible()
    past = rows.evaluate_all(
        """rows => rows.map((row) => {
          const details = row.querySelector(':scope > button').getBoundingClientRect()
          return details.right - row.getBoundingClientRect().right
        })"""
    )
    assert max(past) <= 0


def test_a_page_file_that_failed_once_loads_by_itself(
    workspace: _Workspace, page: Page
) -> None:
    """Safari's engine answered the retry from memory (#2596)."""

    asked: list[str] = []

    def fail_once(route: Route) -> None:
        asked.append(route.request.url)
        if len(asked) == 1:
            route.fulfill(status=503, body="")
        else:
            route.fallback()

    page.route("**/ActivityPage-*.js", fail_once)
    workspace.open(page, "/activity")
    expect(page.locator(".cm-activity-event-group article").first).to_be_visible()
    assert len(asked) > 1


@pytest.mark.parametrize("viewport", ({"width": 1024, "height": 768},), ids=("laptop",))
def test_the_draft_bar_never_covers_the_focused_control(
    workspace: _Workspace, page: Page
) -> None:
    """Neither engine scrolled a partly covered control clear of it (#2672)."""

    workspace.open(page, "/policy?section=curation")
    matching = page.get_by_role("region", name="Book matching")
    matching.get_by_role("button", name="Same title and every author").click()
    tray = page.locator(".cm-finish-tray")
    expect(tray).to_have_css("position", "sticky")
    page.evaluate("scrollTo(0, 0)")
    page.get_by_role("heading", name="Curation", exact=True).click()
    covered: list[float] = []
    for _ in range(45):
        page.keyboard.press("Tab")
        page.wait_for_timeout(50)
        covered.append(page.evaluate(_COVERED_BY_TRAY))
    assert max(covered) <= 0.5
