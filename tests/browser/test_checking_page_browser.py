"""The page a start shows while it checks its database, in a real browser (#2852).

The page is served the way a start serves it, from `StartPage` over TLS, and
the tab is carried into the server that takes the listener over. It must read
at 320, 390 and 1440 px, in light and dark, and with text at 200%, without
sideways scrolling, console errors or a refused style or script; load again
only for a word of Mechanical Librarian's own, or by itself when its script
never came; and say when answers stop.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

import pytest
import uvicorn
from playwright.sync_api import (
    Browser,
    ConsoleMessage,
    Page,
    Route,
    expect,
    sync_playwright,
)
from scripts.verify_playwright_browser import verify_playwright_browser

from mechanical_librarian.infrastructure.review_server import (
    ReviewServer,
    review_listener_config,
)
from mechanical_librarian.infrastructure.start_page import StartPage
from mechanical_librarian.interfaces.web.upgrade_waiting import (
    COPY,
    create_checking_app,
)
from tests.browser.text_size import set_root_text
from tests.support.ports import ReservedPort
from tests.support.tls import synthetic_tls_identity

_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"
_PAGE_COLOUR = "() => getComputedStyle(document.body).backgroundColor"
# The paper and night `--page` tokens of the sign-in stylesheet.
_PAPER = "rgb(244, 242, 236)"
_NIGHT = "rgb(15, 21, 18)"
_THEMES: tuple[tuple[Literal["light", "dark"], str], ...] = (
    ("light", _PAPER),
    ("dark", _NIGHT),
)
_ADDRESS = "/review/queue?state=waiting"


@pytest.fixture(scope="module", autouse=True)
def _verified_playwright_browser() -> None:
    """Refuse the module before its first test, naming the browser it ran
    (as tests/browser/test_review_browser.py does)."""
    print(
        json.dumps(verify_playwright_browser(), sort_keys=True, separators=(",", ":")),
        file=sys.__stderr__,
        flush=True,
    )


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        launched = playwright.chromium.launch(headless=True)
        try:
            yield launched
        finally:
            launched.close()


async def _opened(scope: Any, receive: Any, send: Any) -> None:
    """The server a start hands over to: ready, and one page of its own."""
    if scope["type"] == "lifespan":
        for word in ("startup", "shutdown"):
            await receive()
            await send({"type": f"lifespan.{word}.complete"})
        return
    ready = scope["path"] == "/health/ready"
    body = b"ready\n" if ready else b"<!doctype html><title>Opened</title><h1>Opened"
    kind = b"text/plain" if ready else b"text/html"
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", kind)],
        }
    )
    await send({"type": "http.response.body", "body": body})


class _Start:
    """A start's page, and the server that takes its listener over."""

    def __init__(self, certificate: Path, key: Path) -> None:
        reservation = ReservedPort()
        self._port = reservation.number
        reservation.release()
        self._identity = (str(certificate), str(key))
        self.origin = f"https://127.0.0.1:{self._port}"
        self._page = StartPage(
            self._config(
                create_checking_app(
                    canonical_origin=self.origin,
                    trusted_proxy_ips=(),
                    require_forwarding=False,
                )
            )
        )
        self._server = ReviewServer(self._config(_opened))
        self._thread: threading.Thread | None = None

    def _config(self, application: Any) -> uvicorn.Config:
        return review_listener_config(
            application, "127.0.0.1", self._port, *self._identity, shutdown_seconds=1
        )

    def finish(self) -> None:
        self._thread = threading.Thread(
            target=lambda: self._server.serve_review(self._page), daemon=True
        )
        self._thread.start()

    def close(self) -> None:
        self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(10)
        self._page.close()


@contextmanager
def _started() -> Iterator[_Start]:
    with tempfile.TemporaryDirectory() as directory:
        start = _Start(*synthetic_tls_identity(Path(directory)))
        try:
            yield start
        finally:
            start.close()


@contextmanager
def _tab(
    browser: Browser,
    origin: str,
    errors: list[str],
    *,
    width: int = 390,
    scheme: Literal["light", "dark"] = "light",
    scripts: bool = True,
    fragment: str = "",
) -> Iterator[Page]:
    context = browser.new_context(
        ignore_https_errors=True,
        viewport={"width": width, "height": 900},
        color_scheme=scheme,
        java_script_enabled=scripts,
    )
    page = context.new_page()

    def console(message: ConsoleMessage) -> None:
        # Chromium logs each 503 as a failed load; that status is the answer.
        if message.type == "error" and "status of 503" not in message.text:
            errors.append(message.text)

    page.on("console", console)
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        response = page.goto(origin + _ADDRESS + fragment)
        assert response is not None and response.status == 503
        yield page
    finally:
        context.close()


_WITHIN_THE_CARD = """() => {
  const card = document.querySelector('.login-card').getBoundingClientRect();
  const heading = document.getElementById('waiting-title');
  const words = document.createRange();
  words.selectNodeContents(heading);
  return [...words.getClientRects()].every((line) => line.right <= card.right)
    && heading.scrollWidth <= heading.clientWidth;
}"""


def _shows(page: Page, state: str) -> None:
    expect(page).to_have_title(COPY[f"{state}_title"], timeout=20_000)
    expect(page.get_by_role("heading", level=1)).to_have_text(COPY[f"{state}_heading"])
    # The status region holds the one line that applies, and only that one.
    expect(page.get_by_role("status").locator("p:visible")).to_have_text([COPY[state]])


def test_the_page_reads_at_every_width_theme_and_text_size(browser: Browser) -> None:
    errors: list[str] = []
    with _started() as start:
        for width in (320, 390, 1440):
            for scheme, colour in _THEMES:
                with _tab(
                    browser, start.origin, errors, width=width, scheme=scheme
                ) as page:
                    _shows(page, "checking")
                    expect(page.get_by_role("banner")).to_contain_text(COPY["brand"])
                    expect(page.get_by_role("main")).to_have_count(1)
                    assert page.evaluate(_PAGE_COLOUR) == colour
                    for size in ("", "200%"):
                        set_root_text(page, size)
                        assert page.evaluate(_NO_SIDEWAYS_SCROLL), (width, size)
                    assert page.context.cookies() == []
    assert errors == []


@pytest.mark.parametrize("scripts", [True, False], ids=["scripts", "no_scripts"])
def test_an_open_tab_becomes_mechanical_librarian_at_its_own_address(
    browser: Browser, scripts: bool
) -> None:
    """With scripts at its next question; without them when the page loads
    itself, which Chromium does not do at an address with a fragment."""
    errors: list[str] = []
    fragment = "#second" if scripts else ""
    with _started() as start:
        with _tab(
            browser, start.origin, errors, scripts=scripts, fragment=fragment
        ) as page:
            expect(page).to_have_title(COPY["checking_title"])
            start.finish()
            expect(page).to_have_title("Opened", timeout=30_000)
            assert page.url == start.origin + _ADDRESS + fragment
    assert errors == []


def test_a_tab_whose_script_never_came_still_leaves_the_page(
    browser: Browser,
) -> None:
    """The page asked for just before the hand-over asks for its script just
    after it. Whatever becomes of that request, the tab loads itself again."""
    errors: list[str] = []
    with _started() as start:
        context = browser.new_context(ignore_https_errors=True)
        page = context.new_page()
        page.on("pageerror", lambda error: errors.append(str(error)))
        for asset in ("checking.js", "waiting.css", "theme.js"):
            page.route(f"**/assets/{asset}", lambda route: route.abort())
        try:
            page.goto(start.origin + _ADDRESS)
            expect(page).to_have_title(COPY["checking_title"])
            start.finish()
            expect(page).to_have_title("Opened", timeout=30_000)
        finally:
            context.close()
    assert errors == []


@pytest.mark.parametrize("api", [True, False], ids=["navigation", "stop"])
def test_a_running_script_calls_the_pages_own_refresh_off(
    browser: Browser, api: bool
) -> None:
    """Past the refresh's 15 seconds with nothing listening the page is still
    there to say so, not the browser's own error, and has asked all along. A
    person's own reload still works."""
    errors: list[str] = []
    loads: list[str] = []
    with _started() as start:
        context = browser.new_context(ignore_https_errors=True)
        page = context.new_page()
        if not api:
            page.add_init_script("delete window.navigation")
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("framenavigated", lambda frame: loads.append(frame.url))
        page.route("**/health/ready", lambda route: route.abort())
        try:
            page.goto(start.origin + _ADDRESS)
            assert page.evaluate("() => 'navigation' in window") is api
            page.wait_for_timeout(18_000)
            assert loads == [start.origin + _ADDRESS]
            _shows(page, "silent")
            page.reload()
            assert len(loads) == 2
            _shows(page, "checking")
        finally:
            context.close()
    assert errors == []


def test_not_answering_fits_its_card_at_the_narrowest_and_largest(
    browser: Browser,
) -> None:
    errors: list[str] = []
    with _started() as start:
        with _tab(browser, start.origin, errors, width=320) as page:
            page.route(
                "**/health/ready", lambda route: route.fulfill(status=200, body="x")
            )
            _shows(page, "silent")
            for size in ("", "200%"):
                set_root_text(page, size)
                assert page.evaluate(_WITHIN_THE_CARD), size
                assert page.evaluate(_NO_SIDEWAYS_SCROLL), size
    assert errors == []


def test_only_mechanical_librarians_own_word_loads_the_page_again(
    browser: Browser,
) -> None:
    """A proxy's page answered with 200, or a server that is stopping, is not
    Mechanical Librarian ready. After three of those the page says answers
    stopped, keeps its place, and returns when the check answers again."""
    errors: list[str] = []
    answer: dict[str, Any] = {"status": 200, "body": "<h1>Bad gateway</h1> ready\n"}
    asked: list[str] = []

    def reply(route: Route) -> None:
        asked.append(answer["body"])
        route.fulfill(status=answer["status"], body=answer["body"])

    with _started() as start:
        with _tab(browser, start.origin, errors) as page:
            page.evaluate("() => { window.kept = true; }")
            page.route("**/health/ready", reply)
            _shows(page, "silent")
            assert len(asked) >= 3
            answer.update(status=503, body="checking\n")
            _shows(page, "checking")
            answer.update(status=503, body="draining\n")
            _shows(page, "silent")
            assert page.evaluate("() => window.kept") is True
            # The waiting page is Mechanical Librarian's own, so it is shown.
            answer.update(status=503, body="upgrade_waiting\n")
            page.wait_for_function("() => window.kept === undefined", timeout=20_000)
    assert errors == []
