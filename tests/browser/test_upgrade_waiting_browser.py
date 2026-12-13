"""The upgrade waiting page in a real browser (#2163).

Each reason's page is served the way the container serves it: the waiting app
behind the runtime dispatcher on a TLS uvicorn. The page must read at 320,
390 and 1440 px, in light and dark from the system or a saved choice, and
with text at 200%, without sideways scrolling, console errors or a refused
style or script.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

import pytest
import uvicorn
from playwright.sync_api import (
    Browser,
    ConsoleMessage,
    Page,
    expect,
    sync_playwright,
)
from scripts.verify_playwright_browser import verify_playwright_browser

from mechanical_librarian.interfaces.web.runtime_dispatch import (
    MutableRuntimeDispatcher,
    RuntimeGeneration,
)
from mechanical_librarian.interfaces.web.upgrade_waiting import (
    COPY,
    Waiting,
    create_upgrade_waiting_app,
)
from tests.browser.test_review_browser import _certificate
from tests.browser.text_size import set_root_text
from tests.support.ports import ReservedPort

_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"
_PAGE_COLOUR = "() => getComputedStyle(document.body).backgroundColor"
# How many lines each word of the command takes, by its text's line boxes.
_COMMAND_LINES = """() => Object.fromEntries([...document.querySelectorAll('main code')]
  .map((word) => {
    const range = document.createRange();
    range.selectNodeContents(word);
    return [word.textContent, new Set([...range.getClientRects()].map((r) => r.top)).size];
  }))"""
# Whether the comma after the command sits on the line its last word ends.
_COMMA_WITH_COMMAND = """() => {
  const last = [...document.querySelectorAll('main code')].at(-1);
  const word = document.createRange();
  word.selectNodeContents(last);
  const comma = document.createRange();
  comma.setStart(last.nextSibling, 0);
  comma.setEnd(last.nextSibling, 1);
  const end = [...word.getClientRects()].at(-1);
  const mark = comma.getBoundingClientRect();
  const middle = (mark.top + mark.bottom) / 2;
  return comma.toString() === ',' && end.top < middle && middle < end.bottom;
}"""
# The mark keeps its 32 px and its initials stay inside it.
_BRAND_CONTAINED = """() => {
  const mark = document.querySelector('.brand-mark');
  return mark.scrollWidth <= mark.clientWidth && mark.scrollHeight <= mark.clientHeight
    && mark.getBoundingClientRect().width === 32;
}"""
_GUIDE = (
    "https://github.com/atabbott/mechanical-librarian/blob/main/docs/operations/"
    "upgrades.md#the-waiting-page"
)
# The paper and night `--page` tokens of the sign-in stylesheet.
_PAPER = "rgb(244, 242, 236)"
_NIGHT = "rgb(15, 21, 18)"
_REASONS = list(Waiting)
# The system's scheme, a saved choice, and the colour the page must show.
_THEMES: tuple[tuple[Literal["light", "dark"], str | None, str], ...] = (
    ("light", None, _PAPER),
    ("dark", None, _NIGHT),
    ("light", "dark", _NIGHT),
    ("dark", "light", _PAPER),
)


@pytest.fixture(scope="module", autouse=True)
def _verified_playwright_browser() -> None:
    """Refuse the module before its first test, naming the browser it ran
    (as tests/browser/test_review_browser.py does)."""
    print(
        json.dumps(verify_playwright_browser(), sort_keys=True, separators=(",", ":")),
        file=sys.__stderr__,
        flush=True,
    )


@contextmanager
def _served(reason: Waiting) -> Iterator[str]:
    """Serve the reason's waiting app as the container does and yield its
    origin."""
    with tempfile.TemporaryDirectory() as directory:
        certificate, key = _certificate(Path(directory))
        port = ReservedPort()
        origin = f"https://127.0.0.1:{port.number}"
        dispatcher = MutableRuntimeDispatcher(
            RuntimeGeneration(
                create_upgrade_waiting_app(
                    reason,
                    canonical_origin=origin,
                    trusted_proxy_ips=(),
                    require_forwarding=False,
                )
            )
        )
        dispatcher.start()
        server = uvicorn.Server(
            uvicorn.Config(
                dispatcher,
                host="127.0.0.1",
                port=port.number,
                log_level="error",
                access_log=False,
                ssl_certfile=str(certificate),
                ssl_keyfile=str(key),
                proxy_headers=False,
            )
        )
        port.release()
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started and thread.is_alive() and time.monotonic() < deadline:
            time.sleep(0.01)
        if not server.started:
            raise RuntimeError("the waiting page did not start")
        try:
            yield origin
        finally:
            server.should_exit = True
            thread.join(timeout=5)


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with sync_playwright() as playwright:
        launched = playwright.chromium.launch(headless=True)
        try:
            yield launched
        finally:
            launched.close()


def _open(
    browser: Browser,
    origin: str,
    *,
    width: int,
    scheme: Literal["light", "dark"],
    saved: str | None,
    errors: list[str],
) -> Page:
    context = browser.new_context(
        ignore_https_errors=True,
        viewport={"width": width, "height": 900},
        color_scheme=scheme,
    )
    if saved is not None:
        context.add_cookies([{"name": "ml_theme", "value": saved, "url": origin}])
    page = context.new_page()
    address = origin + "/review/queue"

    def console(message: ConsoleMessage) -> None:
        # Chromium logs the page's own 503 as a failed load; that status is
        # the page's answer, so only another error counts.
        if message.type == "error" and not (
            message.location.get("url") == address
            and message.text.startswith("Failed to load resource:")
            and "status of 503" in message.text
        ):
            errors.append(message.text)

    page.on("console", console)
    page.on("pageerror", lambda error: errors.append(str(error)))
    response = page.goto(address)
    assert response is not None and response.status == 503
    return page


@pytest.mark.parametrize("reason", _REASONS, ids=[reason.value for reason in _REASONS])
def test_the_waiting_page_reads_at_every_width_theme_and_text_size(
    browser: Browser, reason: Waiting
) -> None:
    errors: list[str] = []
    with _served(reason) as origin:
        for width in (320, 390, 1440):
            for scheme, saved, colour in _THEMES:
                page = _open(
                    browser,
                    origin,
                    width=width,
                    scheme=scheme,
                    saved=saved,
                    errors=errors,
                )
                try:
                    expect(page).to_have_title(COPY["title"])
                    heading = page.get_by_role("heading", level=1)
                    expect(heading).to_have_count(1)
                    expect(heading).to_have_text(COPY["heading"])
                    expect(page.locator("main p")).to_have_text(COPY[reason])
                    expect(page.get_by_role("banner")).to_contain_text(COPY["brand"])
                    expect(page.get_by_role("main")).to_have_count(1)
                    assert page.evaluate(_PAGE_COLOUR) == colour
                    guide = page.locator("main p a")
                    if reason in {Waiting.NEWER_BUILD, Waiting.COMMAND}:
                        expect(guide).to_have_text(COPY["guide"])
                        expect(guide).to_have_attribute("href", _GUIDE)
                        expect(guide).to_have_attribute("rel", "noreferrer")
                    else:
                        expect(guide).to_have_count(0)
                    for size in ("", "200%"):
                        set_root_text(page, size)
                        assert page.evaluate(_NO_SIDEWAYS_SCROLL), (width, size)
                        assert page.locator("main p").is_visible()
                        assert page.evaluate(_BRAND_CONTAINED), (width, size)
                        if reason is Waiting.COMMAND:
                            assert page.evaluate(_COMMA_WITH_COMMAND), (width, size)
                        lines = page.evaluate(_COMMAND_LINES)
                        if reason is Waiting.COMMAND and not size:
                            # At the default text size every word fits the
                            # card, so none is split; at 200% a word wider
                            # than the card may break.
                            assert set(lines.values()) == {1}, (width, size, lines)
                            assert {"--rm", "mechanical-librarian"} <= set(lines)
                finally:
                    page.context.close()
        ready = browser.new_context(ignore_https_errors=True)
        try:
            answer = ready.request.get(origin + "/health/ready")
            assert (answer.status, answer.text()) == (503, "upgrade_waiting\n")
        finally:
            ready.close()
    assert errors == []
