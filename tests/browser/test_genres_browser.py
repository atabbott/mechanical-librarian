"""Library's Genres view, in the exact built shell over the real routes and
store (#1347).

Every read and change goes to the real review application, signed in, over a
real store whose works hold and are offered genre names
(`tests.support.genre_list_store`); only the live updates stream is answered
empty. The page opens a genre, renames it, adds a name to it, moves a name to
it from another genre, maps an unknown name to two genres, removes a genre
after its confirmation, and undoes each change; it searches, follows an
answered name to a work that still holds it, and meets each refusal an owner
can reach: a name the list already holds, a name that is unsafe or too long,
and a list another window changed. Focus lands where the contract says after
each change, nothing is written to the console but the refusals' own status
lines (and, on the work's own page, the consent read this application cannot
answer), a 320 pixel window with 200% text never scrolls sideways or cuts text
off, and every word on the screen meets its contrast in both themes.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import (
    Browser,
    ConsoleMessage,
    Page,
    Route,
    expect,
    sync_playwright,
)

from mechanical_librarian.application.owner_settings import (
    FileOwnerSettingsRepository,
    OwnerSettingsOperations,
)
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.interfaces.web.react_assets import ReactAssetLoader
from tests.browser.text_size import set_root_text
from tests.support.genre_list_store import LIBRARY, genre_store, name_token
from tests.support.review_web_doubles import idle_preparation
from tests.support.signed_in_app import ORIGIN, _Live, _signed_in

_VIEW_URL = f"{ORIGIN}/library?lens=all&view=genres&library={LIBRARY}"
_CHANGES = "/api/v1/library/genres/changes"
_HORROR = genre_id_for_starter("Horror")
_WESTERN = genre_id_for_starter("Western")
_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"
# The view's visible text boxes that are cut off: wider than their own box, or
# past the window's right edge.
_CUT_OFF = """() => Array.from(
  document.querySelectorAll(
    '.library-view-switch button, .genres-page h2, .genres-page h3,'
      + ' .genres-page button, .genres-page p, .genres-page small,'
      + ' .genres-page a, .genres-page li, .genres-page input',
  ),
).filter((node) => {
  const box = node.getBoundingClientRect()
  return box.width > 0
    && (node.scrollWidth > node.clientWidth + 1 || box.right > window.innerWidth + 0.5)
}).map((node) => node.textContent.slice(0, 40) || node.outerHTML.slice(0, 60))"""
# What a narrow column does wrong: a list row's name squeezed under 4rem or
# broken across more lines than it has words, because its count would not
# move under it, and a list panel, or the library picker in it, wider than
# the panel's own box.
_SQUEEZED = """() => {
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize)
  const found = []
  for (const name of document.querySelectorAll('.names-list .names-row-form')) {
    const box = name.getBoundingClientRect()
    if (box.width === 0) continue
    const range = document.createRange()
    range.selectNodeContents(name.querySelector('bdi') ?? name)
    const lines = new Set([...range.getClientRects()].map((r) => Math.round(r.top))).size
    const words = name.textContent.trim().split(/[\\s\\u2010-]+/).length
    if (box.width < 4 * rem || lines > words)
      found.push(`${name.textContent.slice(0, 30)}: ${Math.round(box.width)}px, ${lines} lines`)
  }
  const panel = document.querySelector('.library-works')
  if (panel && panel.scrollWidth > panel.clientWidth + 1)
    found.push(`the list panel scrolls ${panel.scrollWidth - panel.clientWidth}px sideways`)
  const picker = document.querySelector('.genres-library')
  if (panel && picker && picker.getBoundingClientRect().right
      > panel.getBoundingClientRect().right + 0.5)
    found.push('the library picker is wider than its panel')
  return found
}"""
# Each visible run of text in the view whose contrast with the background it
# sits on is under WCAG AA: 4.5:1, or 3:1 for large text, leaving out a
# control that is not usable yet. A canvas turns any
# computed colour into sRGB and lays a translucent one over what is behind it.
_LOW_CONTRAST = """() => {
  const canvas = document.createElement('canvas')
  canvas.width = canvas.height = 1
  const paint = canvas.getContext('2d', { willReadFrequently: true })
  const backdrop = (node) => {
    const layers = []
    for (let at = node; at; at = at.parentElement) {
      const color = getComputedStyle(at).backgroundColor
      layers.unshift(color)
      paint.clearRect(0, 0, 1, 1)
      paint.fillStyle = color
      paint.fillRect(0, 0, 1, 1)
      if (paint.getImageData(0, 0, 1, 1).data[3] === 255) break
    }
    paint.clearRect(0, 0, 1, 1)
    paint.fillStyle = getComputedStyle(document.body).backgroundColor
    paint.fillRect(0, 0, 1, 1)
    for (const color of layers) {
      paint.fillStyle = color
      paint.fillRect(0, 0, 1, 1)
    }
    return paint.getImageData(0, 0, 1, 1).data.slice(0, 3)
  }
  const over = (color, ground) => {
    paint.fillStyle = `rgb(${ground.join(',')})`
    paint.fillRect(0, 0, 1, 1)
    paint.fillStyle = color
    paint.fillRect(0, 0, 1, 1)
    return paint.getImageData(0, 0, 1, 1).data.slice(0, 3)
  }
  const channel = (v) => {
    const c = v / 255
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
  }
  const luminance = ([r, g, b]) => 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
  const ratio = (a, b) => {
    const [high, low] = [luminance(a), luminance(b)].sort((x, y) => y - x)
    return (high + 0.05) / (low + 0.05)
  }
  const low = []
  const seen = new Set()
  const walker = document.createTreeWalker(
    document.querySelector('.library-page'), NodeFilter.SHOW_TEXT,
  )
  for (let text = walker.nextNode(); text; text = walker.nextNode()) {
    const node = text.parentElement
    if (!text.data.trim() || seen.has(node)) continue
    seen.add(node)
    const box = node.getBoundingClientRect()
    const style = getComputedStyle(node)
    // A control that cannot be used yet is exempt, as WCAG exempts inactive ones.
    if (box.width === 0 || style.visibility === 'hidden' || node.closest('.sr-only')
      || node.closest('[aria-disabled="true"], :disabled')) continue
    const ground = backdrop(node)
    const size = parseFloat(style.fontSize)
    const large = size >= 24 || (size >= 18.66 && Number(style.fontWeight) >= 700)
    const value = ratio(over(style.color, ground), ground)
    if (value < (large ? 3 : 4.5))
      low.push(`${node.textContent.trim().slice(0, 30)}: ${value.toFixed(2)}`)
  }
  return low
}"""


def _settings() -> OwnerSettingsOperations:
    """One connection with the store's ebook library and an audiobook one,
    so the list offers its library picker."""
    return OwnerSettingsOperations(
        FileOwnerSettingsRepository(
            OwnerSettingsDocument.model_validate(
                {
                    "schema_version": OWNER_SETTINGS_SCHEMA,
                    "revision": 1,
                    "connections": [
                        {"name": "primary", "endpoint": "https://library.invalid"}
                    ],
                    "libraries": [
                        {
                            "name": "audiobooks",
                            "connection": "primary",
                            "library_id": "audio-id",
                            "media_kind": "audiobook",
                        },
                        {
                            "name": LIBRARY,
                            "connection": "primary",
                            "library_id": "library-id",
                            "media_kind": "ebook",
                        },
                    ],
                }
            )
        )
    )


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        launched = playwright.chromium.launch(headless=True)
        stack.callback(launched.close)
        yield launched


@dataclass
class _Served:
    page: Page
    live: _Live
    # Every console error and uncaught exception, as the page wrote it.
    errors: list[str]
    # The body of each change the page sent, in order.
    changes: list[str]
    # The build identity and CSRF token the page last sent.
    sent: dict[str, str]
    # The path of each read the application answered as unavailable.
    unavailable: list[str]
    # The store, and each work's stored report and case as it was published.
    repository: Any
    published: list[Any]
    # Live update frames the next subscribe is answered with; empty, it is 204.
    frames: list[str]

    def summary(self) -> dict[str, Any]:
        _, _, _, body = self.live.call(
            "GET", f"/api/v1/library/genres?library={LIBRARY}"
        )
        return cast("dict[str, Any]", body)

    def names_of(self, genre_id: str) -> list[str]:
        return sorted(
            name["name"]
            for name in self.summary()["names"]
            if genre_id in (name["meaning"].get("genres") or ())
        )


@contextmanager
def _served(
    browser: Browser,
    tmp_path: Path,
    width: int = 1440,
    scheme: str = "light",
    works: tuple[tuple[tuple[str, ...], tuple[str, ...] | None], ...] | None = None,
    url: Callable[[list[Any]], str] | None = None,
) -> Iterator[_Served]:
    """A signed-in page on the real application over a real genre store.

    By default item 0 holds Weird West and is offered it with Fantasy, item 1
    is offered Weird West, item 2 holds Ghosts and item 3 Dark Academia.
    """
    os.chmod(tmp_path, 0o700)
    repository, published = genre_store(
        tmp_path / "store",
        works
        or (
            (("Weird West", "Fantasy"), ("Weird West",)),
            (("Weird West",), None),
            (("Ghosts",), ("Ghosts",)),
            (("Dark Academia",), ("Dark Academia",)),
        ),
        cross_thread=True,
    )
    errors: list[str] = []
    changes: list[str] = []
    sent: dict[str, str] = {}
    unavailable: list[str] = []
    frames: list[str] = []
    try:
        with _signed_in(
            tmp_path,
            repository,
            settings=_settings(),
            review_preparation=idle_preparation("primary", LIBRARY),
            react_asset_loader=ReactAssetLoader(Path(os.environ["ML_REACT_ASSET_DIR"])),
        ) as live:

            def forward(route: Route) -> None:
                request = route.request
                path = request.url.removeprefix(ORIGIN)
                if path.startswith("/api/v1/updates"):
                    if frames:
                        route.fulfill(
                            status=200,
                            headers={"Content-Type": "text/event-stream"},
                            body="".join(frames),
                        )
                        frames.clear()
                    else:
                        route.fulfill(status=204, body="")
                    return
                if urlsplit(path).path == _CHANGES:
                    changes.append(request.post_data or "")
                for header in ("x-ml-build-identity", "x-csrf-token"):
                    if header in request.headers:
                        sent[header] = request.headers[header]
                answer = live.client.request(
                    request.method,
                    path,
                    headers={
                        key: value
                        for key, value in request.headers.items()
                        if key.lower() not in {"host", "cookie", "content-length"}
                    },
                    content=request.post_data_buffer,
                    follow_redirects=False,
                )
                if answer.status_code >= 500:
                    unavailable.append(urlsplit(path).path)
                # The token a served page carries, until the page sends its own.
                served_token = re.search(
                    rb'data-csrf-token="([A-Za-z0-9_-]+)"', answer.content
                )
                if served_token and "text/html" in answer.headers.get(
                    "content-type", ""
                ):
                    sent["x-csrf-token"] = served_token.group(1).decode()
                route.fulfill(
                    status=answer.status_code,
                    headers={
                        key: value
                        for key, value in answer.headers.items()
                        if key.lower()
                        not in {"content-length", "content-encoding", "set-cookie"}
                    },
                    body=answer.content,
                )

            context = browser.new_context(
                viewport={"width": width, "height": 900},
                locale="en-US",
                timezone_id="UTC",
                color_scheme=cast("Any", scheme),
            )
            try:
                page = context.new_page()

                def console(message: ConsoleMessage) -> None:
                    if message.type == "error":
                        errors.append(message.text)

                page.on("console", console)
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.route("**/*", forward)
                page.goto(_VIEW_URL if url is None else url(published))
                if url is None:
                    expect(_list(page, "Genres")).to_be_visible()
                yield _Served(
                    page,
                    live,
                    errors,
                    changes,
                    sent,
                    unavailable,
                    repository,
                    published,
                    frames,
                )
            finally:
                context.close()
    finally:
        repository.close()


def _list(page: Page, name: str) -> Any:
    return page.get_by_role("list", name=name, exact=True)


def _row(page: Page, list_name: str, name: str) -> Any:
    return _list(page, list_name).get_by_role(
        "button", name=re.compile(rf"^{re.escape(name)}")
    )


def _heading(page: Page, name: str | re.Pattern[str]) -> Any:
    return page.get_by_role("heading", level=2, name=name)


def _pick(page: Page, label: str, option: str) -> None:
    page.get_by_role("combobox", name=label, exact=True).click()
    page.get_by_role("option", name=option, exact=True).click()


def _open(page: Page) -> str:
    return parse_qs(urlsplit(page.url).query)["open"][0]


def test_a_genre_opens_renames_and_undoes_with_focus_on_its_heading(
    browser: Browser, tmp_path: Path
) -> None:
    with _served(browser, tmp_path) as served:
        page = served.page
        expect(page.get_by_role("heading", name="Library", level=1)).to_be_focused()
        horror = _row(page, "Genres", "Horror")
        horror.click()
        assert _open(page) == f"genre:{_HORROR}"
        heading = _heading(page, "Horror")
        expect(heading).to_be_focused()
        expect(horror).to_have_attribute("aria-current", "true")
        names = _list(page, "Names that mean Horror")
        expect(names.get_by_role("button", name="Ghosts", exact=True)).to_be_visible()

        page.get_by_role("button", name="Rename", exact=True).click()
        field = page.get_by_role("textbox", name="Genre name")
        expect(field).to_be_focused()
        assert field.evaluate("f => [f.selectionStart, f.selectionEnd]") == [0, 6]
        page.keyboard.press("Escape")
        expect(page.get_by_role("button", name="Rename", exact=True)).to_be_focused()
        assert served.changes == []

        page.get_by_role("button", name="Rename", exact=True).click()
        page.keyboard.type("Horror and Ghosts")
        page.keyboard.press("Enter")
        renamed = _heading(page, re.compile(r"^Horror and Ghosts"))
        expect(renamed).to_be_focused()
        expect(renamed).to_contain_text("Your change")
        expect(page.get_by_text("1 work · Starter list: Horror")).to_be_visible()
        assert [
            genre["name"]
            for genre in served.summary()["genres"]
            if genre["id"] == _HORROR
        ] == ["Horror and Ghosts"]

        page.get_by_role("button", name="Undo", exact=True).click()
        expect(_heading(page, "Horror")).to_be_focused()
        expect(page.get_by_role("button", name="Rename", exact=True)).to_be_visible()
        assert [
            genre["state"]
            for genre in served.summary()["genres"]
            if genre["id"] == _HORROR
        ] == ["starter"]
        assert served.errors == []


def test_a_name_is_added_moved_from_another_genre_and_removed(
    browser: Browser, tmp_path: Path
) -> None:
    with _served(browser, tmp_path) as served:
        page = served.page
        _row(page, "Genres", "Western").click()
        expect(_heading(page, "Western")).to_be_focused()
        add = page.get_by_role("textbox", name="Add a name")
        add.fill("Space Western")
        add.press("Enter")
        expect(add).to_have_value("")
        expect(add).to_be_focused()
        names = _list(page, "Names that mean Western")
        expect(
            names.get_by_role("button", name="Space Western", exact=True)
        ).to_be_visible()
        assert "Space Western" in served.names_of(_WESTERN)

        # A name another genre holds is moved, not added beside it.
        add.fill("Ghost Stories")
        expect(page.get_by_text("Ghost Stories: means Horror now.")).to_be_visible()
        add.press("Enter")
        page.get_by_role("button", name="Move it to Western").click()
        expect(
            names.get_by_role("button", name="Ghost Stories", exact=True)
        ).to_be_visible()
        expect(add).to_have_value("")
        expect(add).to_be_focused()
        assert "Ghost Stories" in served.names_of(_WESTERN)
        assert "Ghost Stories" not in served.names_of(_HORROR)

        # The owner's own name undoes; a starter name is removed.
        page.get_by_role("button", name="Undo Ghost Stories").click()
        expect(
            names.get_by_role("button", name="Ghost Stories", exact=True)
        ).to_have_count(0)
        expect(_heading(page, "Western")).to_be_focused()
        assert "Ghost Stories" in served.names_of(_HORROR)
        page.get_by_role("button", name="Remove Westerns").click()
        expect(names.get_by_role("button", name="Westerns", exact=True)).to_have_count(
            0
        )
        expect(_heading(page, "Western")).to_be_focused()
        assert "Westerns" not in served.names_of(_WESTERN)
        assert served.errors == []


def test_an_unknown_name_maps_to_two_genres_and_opens_a_work_that_holds_it(
    browser: Browser, tmp_path: Path
) -> None:
    with _served(browser, tmp_path) as served:
        page = served.page
        _row(page, "Unknown names", "Weird West").click()
        expect(_heading(page, "Weird West")).to_be_focused()
        assert _open(page) == f"name:{name_token('Weird West')}"
        expect(
            page.get_by_text("On 1 work. Sources offer it for 1 more.")
        ).to_be_visible()
        _pick(page, "Genre", "Western")
        _pick(page, "Second genre", "Fantasy")
        page.get_by_role("button", name="Map to Western and Fantasy").click()
        state = page.get_by_text("Means Western and Fantasy")
        expect(state.locator("xpath=ancestor::p[1]")).to_be_focused()
        expect(
            page.get_by_text("No work has changed. 1 still holds Weird West.")
        ).to_be_visible()
        expect(page.get_by_text("Works that hold Weird West")).to_be_visible()
        (meaning,) = [
            name["meaning"]
            for name in served.summary()["names"]
            if name["token"] == name_token("Weird West")
        ]
        assert meaning == {
            "kind": "genres",
            "genres": [_WESTERN, genre_id_for_starter("Fantasy")],
        }

        # The name stands under each genre it means, naming the other.
        page.get_by_role("button", name="Next unknown name").click()
        expect(_heading(page, "Dark Academia")).to_be_focused()
        _row(page, "Genres", "Western").click()
        row = (
            _list(page, "Names that mean Western")
            .get_by_role("listitem")
            .filter(has_text="Weird West")
        )
        expect(row).to_contain_text("Also means Fantasy")
        row.get_by_role("button", name="Weird West", exact=True).click()
        expect(_heading(page, "Weird West")).to_be_focused()

        # Undo puts it back among the unknown names, and focus on the picker.
        page.get_by_role("button", name="Undo", exact=True).click()
        expect(page.get_by_role("combobox", name="Genre", exact=True)).to_be_focused()
        expect(_row(page, "Unknown names", "Weird West")).to_be_visible()

        _pick(page, "Genre", "Western")
        page.get_by_role("button", name="Map to Western").click()
        assert served.errors == []
        assert served.unavailable == []
        work = page.locator(".genres-works").get_by_role("link", name="Real Tigers")
        work.click()
        page.wait_for_url(re.compile(r"/library\?.*preview=review_case_"))
        expect(page.get_by_role("heading", name="Real Tigers").first).to_be_visible()
        # The work's page asks for Activity's consent state, which this
        # application has no guarded writer to answer; nothing else fails.
        assert set(served.unavailable) == {"/api/v1/activity/consent-state"}
        assert set(served.errors) == {
            "Failed to load resource: the server responded with a status of 503"
            " (Service Unavailable)"
        }


def test_an_unknown_name_added_as_a_genre_opens_that_genre(
    browser: Browser, tmp_path: Path
) -> None:
    with _served(browser, tmp_path) as served:
        page = served.page
        _row(page, "Unknown names", "Dark Academia").click()
        expect(_heading(page, "Dark Academia")).to_be_focused()
        page.get_by_role("button", name="Add as a genre").click()
        # The server keeps no name row for a genre's own name, so the genre
        # itself opens, its heading focused and Remove to take it back.
        added = _heading(page, re.compile(r"^Dark Academia\s*Added by you$"))
        expect(added).to_be_focused()
        (genre,) = [
            genre
            for genre in served.summary()["genres"]
            if genre["name"] == "Dark Academia"
        ]
        assert genre["state"] == "added"
        assert _open(page) == f"genre:{genre['id']}"
        expect(page.get_by_role("button", name="Remove", exact=True)).to_be_visible()
        expect(page.get_by_text("Choose a name or a genre.")).to_have_count(0)
        # Its mark has the type it has on the genre's row, not the heading's.
        mark = "el => { const s = getComputedStyle(el); return [s.fontFamily, s.fontSize] }"
        heading_mark = added.locator(".status-pill").evaluate(mark)
        row_mark = (
            _row(page, "Genres", "Dark Academia").locator(".status-pill").evaluate(mark)
        )
        assert heading_mark == row_mark
        assert "Georgia" not in heading_mark[0]
        assert served.errors == []


def test_removing_a_genre_asks_first_and_undo_brings_it_back(
    browser: Browser, tmp_path: Path
) -> None:
    with _served(browser, tmp_path) as served:
        page = served.page
        _row(page, "Genres", "Horror").click()
        page.get_by_role("button", name="Remove", exact=True).click()
        confirm = page.get_by_role("group", name="Remove genre")
        expect(confirm).to_be_focused()
        expect(confirm).to_contain_text(
            "Remove Horror? Its 7 names become unknown. Works keep the genres they hold."
        )
        page.keyboard.press("Escape")
        expect(page.get_by_role("button", name="Remove", exact=True)).to_be_focused()
        assert served.changes == []

        page.get_by_role("button", name="Remove", exact=True).click()
        page.get_by_role("button", name="Remove genre").click()
        removed = _heading(page, re.compile(r"^Horror\s*Removed by you"))
        expect(removed).to_be_focused()
        expect(page.get_by_role("button", name="Rename", exact=True)).to_have_count(0)
        assert [
            genre["state"]
            for genre in served.summary()["genres"]
            if genre["id"] == _HORROR
        ] == ["removed"]

        page.get_by_role("button", name="Undo", exact=True).click()
        expect(_heading(page, "Horror")).to_be_focused()
        expect(page.get_by_role("button", name="Rename", exact=True)).to_be_visible()
        assert "Ghosts" in served.names_of(_HORROR)
        assert served.errors == []


def test_search_finds_genres_and_names_and_clear_returns_to_the_field(
    browser: Browser, tmp_path: Path
) -> None:
    with _served(browser, tmp_path) as served:
        page = served.page
        field = page.get_by_role("searchbox", name="Search genres and names")
        field.fill("ghost")
        names = _list(page, "Names")
        expect(
            names.get_by_role("button", name=re.compile(r"^Ghosts"))
        ).to_contain_text("Means Horror")
        expect(
            names.get_by_role("button", name=re.compile(r"^Ghost Stories"))
        ).to_be_visible()
        expect(_list(page, "Unknown names")).to_have_count(0)
        names.get_by_role("button", name=re.compile(r"^Ghosts")).click()
        expect(_heading(page, "Ghosts")).to_be_focused()
        expect(
            page.locator(".workspace-detail").get_by_text("Means Horror")
        ).to_be_visible()

        field.fill("zeppelin")
        expect(page.get_by_text("No genre or name matches “zeppelin”.")).to_be_visible()
        page.get_by_role("button", name="Clear search", exact=True).click()
        expect(field).to_be_focused()
        expect(_list(page, "Unknown names")).to_be_visible()
        assert served.errors == []


def test_each_refusal_an_owner_can_reach_is_said_beside_its_control(
    browser: Browser, tmp_path: Path
) -> None:
    with _served(browser, tmp_path) as served:
        page = served.page
        page.get_by_role("button", name="Add a genre").click()
        expect(_heading(page, "Add a genre")).to_be_focused()
        field = page.get_by_role("textbox", name="Genre name")

        # The screen knows a name it already lists, and sends nothing.
        field.fill("cozy mystery")
        expect(page.get_by_text("cozy mystery is already a genre.")).to_be_visible()
        field.press("Enter")
        assert served.changes == []
        # The server knows a name that only its key matches.
        field.fill("Cozy-Mystery")
        field.press("Enter")
        alert = page.get_by_role("alert")
        expect(alert).to_have_text("Cozy-Mystery is already a genre.")
        expect(field).to_be_focused()

        field.fill("https://example.invalid")
        field.press("Enter")
        expect(alert).to_have_text(
            "Use a name without a web address, a file path or hidden characters."
        )
        expect(field).to_have_value("https://example.invalid")
        expect(field).to_be_focused()

        field.fill("a" * 513)
        field.press("Enter")
        expect(alert).to_have_text("Use a name of 512 characters or fewer.")
        expect(field).to_be_focused()
        assert len(served.changes) == 3

        # Another window changes the list: nothing is saved until it is read again.
        _row(page, "Unknown names", "Dark Academia").click()
        leave = page.get_by_role("button", name="Leave out")
        expect(leave).to_be_visible()
        elsewhere = served.live.client.post(
            _CHANGES,
            json={
                "library": LIBRARY,
                "revision": served.summary()["revision"],
                "change": "add_genre",
                "name": "Solarpunk",
                "replace": False,
            },
            headers={
                "Origin": ORIGIN,
                "X-CSRF-Token": served.sent["x-csrf-token"],
                "x-ml-build-identity": served.sent["x-ml-build-identity"],
                "Idempotency-Key": "k" * 32,
            },
        )
        assert elsewhere.status_code == 200, elsewhere.text
        leave.click()
        expect(alert).to_have_text(
            "The genre list changed in another window. Nothing was saved.Reload genres"
        )
        expect(leave).to_be_focused()
        alert.get_by_role("button", name="Reload genres").click()
        expect(alert).to_have_count(0)
        expect(_row(page, "Genres", "Solarpunk")).to_be_visible()
        leave.click()
        left = page.locator(".workspace-detail").get_by_text("Left out", exact=True)
        expect(left.locator("xpath=ancestor-or-self::p[1]")).to_be_focused()

        # Each refusal is the browser's own line for its status, and nothing else.
        assert sorted(served.errors) == sorted(
            [
                "Failed to load resource: the server responded with a status of 422 (Unprocessable Entity)",
            ]
            * 3
            + [
                "Failed to load resource: the server responded with a status of 409 (Conflict)"
            ]
        )


_DROPPED = (
    "Not recorded. The genre list changed. "
    "Choose again when this work has been prepared again."
)


def _prepare_again(served: _Served, index: int) -> str:
    """Run the proposal stage again for one work under the list as it is now,
    and say so on the live stream as preparation does; return its new case."""
    report = served.published[index][0]
    _, reader = served.repository.current_genre_list(LIBRARY)
    proposal = evaluate_report(report, genre_list=reader)
    served.repository.publish_proposal(proposal)
    successor = str(
        json.loads(served.repository.admit_review_case(proposal))["review_case_id"]
    )
    data = json.dumps({"sequence": 1, "subject": successor, "topic": "library"})
    served.frames.append(f"retry: 200\nid: test-1\nevent: library\ndata: {data}\n\n")
    return successor


def test_a_genres_answer_in_the_gap_waits_on_its_field_until_prepared_again(
    browser: Browser, tmp_path: Path
) -> None:
    """A genres answer sent after the list changed and before the work was
    prepared again records nothing: the owner stays on the work and its Genres
    field, told why, and is moved to the work's new case when it is prepared
    again, where the same choice is recorded."""
    works = ((("Weird West", "Fantasy"), ("Drama",)),)
    with _served(
        browser,
        tmp_path,
        works=works,
        url=lambda published: (
            f"{ORIGIN}/library?lens=all&preview={published[0][1]}&field=genres"
        ),
    ) as served:
        page = served.page
        case_id = str(served.published[0][1])
        field = page.get_by_role("region", name="Your value for Genres")
        choice = page.get_by_role(
            "radio", name=re.compile(r"^Choose proposed value: Fantasy")
        )
        expect(choice).to_be_visible()

        # The list changes elsewhere: Weird West now reads as Western.
        changed = served.live.client.post(
            _CHANGES,
            json={
                "library": LIBRARY,
                "revision": served.summary()["revision"],
                "change": "map_name",
                "name_token": name_token("Weird West"),
                "genres": [_WESTERN],
                "replace": False,
            },
            headers={
                "Origin": ORIGIN,
                "X-CSRF-Token": served.sent["x-csrf-token"],
                "x-ml-build-identity": served.sent["x-ml-build-identity"],
                "Idempotency-Key": "g" * 32,
            },
        )
        assert changed.status_code == 200, changed.text

        with page.expect_response(
            lambda response: response.url.endswith("/decisions")
        ) as refused:
            choice.click()
        assert refused.value.status == 409
        assert refused.value.json()["error"]["code"] == "genre_list_changed"
        said = page.get_by_role("alert").filter(has_text=_DROPPED)
        expect(said).to_have_text(_DROPPED)
        expect(field).to_be_visible()
        assert parse_qs(urlsplit(page.url).query) == {
            "lens": ["all"],
            "preview": [case_id],
            "field": ["genres"],
        }
        assert page.evaluate("document.activeElement !== document.body")

        successor = _prepare_again(served, 0)
        assert successor != case_id
        page.wait_for_url(re.compile(f"preview={successor}"))
        expect(page.get_by_text(_DROPPED)).to_have_count(0)
        moved = page.get_by_role(
            "radio", name=re.compile(r"^Choose proposed value: .*Fantasy")
        )
        with page.expect_response(
            lambda response: response.url.endswith("/decisions")
        ) as recorded:
            moved.first.click()
        assert recorded.value.ok, recorded.value.text()
        _, _, _, body = served.live.call("GET", f"/api/v1/review-cases/{successor}")
        (genres,) = (
            value
            for value in cast("dict[str, Any]", body)["fields"]
            if value["destination"] == "genres"
        )
        assert genres["human_decision"]["outcome"] == "accept"
        # The work's page asks for Activity's consent state and its book link,
        # which this application has no writer or link service to answer.
        assert set(served.unavailable) == {
            "/api/v1/activity/consent-state",
            "/api/v1/library/link",
        }
        assert set(served.errors) == {
            "Failed to load resource: the server responded with a status of 409"
            " (Conflict)",
            "Failed to load resource: the server responded with a status of 503"
            " (Service Unavailable)",
        }


def test_a_phone_gives_names_and_works_a_target_of_44_pixels(
    browser: Browser, tmp_path: Path
) -> None:
    """The target a tap reaches, clear of the text under it (DESIGN.md)."""
    small = """nodes => nodes.map((node) => node.getBoundingClientRect())
      .filter((box) => box.width < 44 || box.height < 44).length"""
    with _served(browser, tmp_path, width=390) as served:
        page = served.page
        _row(page, "Genres", "Horror").click()
        names = page.locator(".genres-name-open")
        expect(names.first).to_be_visible()
        assert names.evaluate_all(small) == 0
        overlaps = """nodes => nodes.filter((node) =>
          node.getBoundingClientRect().bottom
            > node.nextElementSibling.getBoundingClientRect().top + 0.5).length"""
        assert names.evaluate_all(overlaps) == 0
        page.get_by_role("button", name="All genres").click()
        _row(page, "Unknown names", "Weird West").click()
        works = page.locator(".genres-works .names-work-list a")
        expect(works.first).to_be_visible()
        assert works.evaluate_all(small) == 0
        assert served.errors == []


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_a_phone_at_320_pixels_with_200_percent_text_never_scrolls_sideways(
    browser: Browser, tmp_path: Path, scheme: str
) -> None:
    with _served(browser, tmp_path, width=320, scheme=scheme) as served:
        page = served.page
        set_root_text(page, "200%")
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert page.evaluate(_CUT_OFF) == []
        expect(page.get_by_role("combobox", name="Library")).to_be_visible()
        assert page.evaluate(_SQUEEZED) == []

        row = _row(page, "Unknown names", "Weird West")
        row.click()
        expect(_heading(page, "Weird West")).to_be_focused()
        expect(_list(page, "Genres")).to_be_hidden()
        page.get_by_role("button", name="All genres").click()
        expect(row).to_be_focused()
        row.click()
        _pick(page, "Genre", "Western")
        page.get_by_role("button", name="Map to Western").click()
        expect(page.get_by_text("Works that hold Weird West")).to_be_visible()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert page.evaluate(_CUT_OFF) == []
        # A work's title and its authors do not overlap.
        title, authors = page.locator(
            ".genres-works .names-work-list > li"
        ).first.evaluate(
            "li => [li.querySelector('a'), li.querySelector('.names-work-authors')]"
            ".map(n => { const b = n.getBoundingClientRect(); return [b.top, b.bottom] })"
        )
        assert title[1] <= authors[0] + 0.5

        # The name is no longer unknown, so its row is gone: focus goes to
        # the list's heading.
        page.get_by_role("button", name="All genres").click()
        expect(page.get_by_role("heading", name="Genres", level=2)).to_be_focused()
        _row(page, "Genres", "Horror").click()
        expect(_heading(page, "Horror")).to_be_focused()
        page.get_by_role("button", name="Remove", exact=True).click()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert page.evaluate(_CUT_OFF) == []
        assert served.errors == []


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_every_word_meets_its_contrast(
    browser: Browser, tmp_path: Path, scheme: str
) -> None:
    with _served(browser, tmp_path, scheme=scheme) as served:
        page = served.page
        assert page.evaluate(_LOW_CONTRAST) == []
        _row(page, "Unknown names", "Weird West").click()
        _pick(page, "Genre", "Western")
        page.get_by_role("button", name="Map to Western").click()
        expect(page.get_by_text("Works that hold Weird West")).to_be_visible()
        assert page.evaluate(_LOW_CONTRAST) == []
        _row(page, "Genres", "Horror").click()
        page.get_by_role("button", name="Rename", exact=True).click()
        page.keyboard.type("Horror and Ghosts")
        page.keyboard.press("Enter")
        expect(_heading(page, re.compile(r"^Horror and Ghosts"))).to_be_focused()
        page.get_by_role("button", name="Remove", exact=True).click()
        assert page.evaluate(_LOW_CONTRAST) == []
        assert served.errors == []
