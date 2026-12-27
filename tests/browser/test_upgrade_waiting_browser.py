"""The upgrade waiting page in a real browser (#2163).

Each reason's page is served the way the container serves it: the waiting app
behind the runtime dispatcher on a TLS uvicorn. The page must read at 320,
390 and 1440 px, in light and dark from the system or a saved choice, and
with text at 200%, without sideways scrolling, console errors or a refused
style or script. A reset's page (#2156) also takes the owner password in
keyboard order, refuses a wrong one and finishes with the right one, its
form sending the page's Origin.
"""

from __future__ import annotations

import json
import os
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
    FinishUpdate,
    ResetPending,
    Waiting,
    create_upgrade_waiting_app,
)
from tests.browser.test_review_browser import _certificate
from tests.browser.text_size import set_root_text
from tests.support.ports import ReservedPort

_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"
_PAGE_COLOUR = "() => getComputedStyle(document.body).backgroundColor"
# The mark keeps its 32 px and its initials stay inside it.
_BRAND_CONTAINED = """() => {
  const mark = document.querySelector('.brand-mark');
  return mark.scrollWidth <= mark.clientWidth && mark.scrollHeight <= mark.clientHeight
    && mark.getBoundingClientRect().width === 32;
}"""
# The space between each paragraph of the card and the next.
_PARAGRAPH_GAPS = """() => {
  const paragraphs = [...document.querySelectorAll('.login-card > p')];
  return paragraphs.slice(1).map((paragraph, index) =>
    paragraph.getBoundingClientRect().top
      - paragraphs[index].getBoundingClientRect().bottom);
}"""
_ROOT_PIXELS = "() => parseFloat(getComputedStyle(document.documentElement).fontSize)"
# A colour token of the sign-in stylesheet, as the page computes it.
_TOKEN_COLOUR = """token => {
  const probe = document.createElement('p');
  probe.style.color = `var(${token})`;
  document.body.append(probe);
  const colour = getComputedStyle(probe).color;
  probe.remove();
  return colour;
}"""
_GUIDE = (
    "https://github.com/atabbott/mechanical-librarian/blob/main/docs/operations/"
    "upgrades.md#the-waiting-page"
)
# The paper and night `--page` tokens of the sign-in stylesheet.
_PAPER = "rgb(244, 242, 236)"
_NIGHT = "rgb(15, 21, 18)"
# The reasons with one fixed page; a reset's page takes a confirmation.
_REASONS = [reason for reason in Waiting if reason is not Waiting.RESET]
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
def _served(reason: Waiting | FinishUpdate) -> Iterator[str]:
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
                    expect(page.locator("main p")).to_have_text(
                        COPY[reason].replace("{uid}", str(os.geteuid()))
                    )
                    expect(page.get_by_role("banner")).to_contain_text(COPY["brand"])
                    expect(page.get_by_role("main")).to_have_count(1)
                    assert page.evaluate(_PAGE_COLOUR) == colour
                    guide = page.locator("main p a")
                    if reason in {Waiting.NEWER_BUILD, Waiting.NO_ACCESS}:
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
                        # No reason names a command since #2155.
                        expect(page.locator("main code")).to_have_count(0)
                finally:
                    page.context.close()
        ready = browser.new_context(ignore_https_errors=True)
        try:
            answer = ready.request.get(origin + "/health/ready")
            assert (answer.status, answer.text()) == (503, "upgrade_waiting\n")
        finally:
            ready.close()
    assert errors == []


_PASSWORD = "correct horse battery"


def test_the_reset_page_reads_and_finishes_with_the_owner_password(
    browser: Browser,
) -> None:
    """At every width, theme and text size the reset's page lists what it
    resets without sideways scrolling, each paragraph spaced from the next;
    the password field then the button take focus in order; an empty field
    gets the page's own line, a wrong password and a form from before a
    restart each show theirs with focus back in the field, and the owner
    password shows the finishing page, whose link opens the start page with
    a plain GET, and confirms the page's digest."""
    stopped: list[None] = []
    finish = FinishUpdate(
        ResetPending(
            (
                "the test shelf and its labels",
                "Links to sources in /data/regeneration-backup",
            ),
            "d" * 64,
        ),
        lambda password: password == _PASSWORD,
        None,
        stop=lambda: stopped.append(None),
    )
    errors: list[str] = []
    with _served(finish) as origin:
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
                    expect(page.get_by_role("heading", level=1)).to_have_text(
                        COPY["heading"]
                    )
                    expect(page.locator("main li")).to_have_count(2)
                    expect(page.get_by_label(COPY["password"])).to_be_visible()
                    assert page.evaluate(_PAGE_COLOUR) == colour
                    for size in ("", "200%"):
                        set_root_text(page, size)
                        assert page.evaluate(_NO_SIDEWAYS_SCROLL), (width, size)
                        assert page.evaluate(_BRAND_CONTAINED), (width, size)
                        expect(
                            page.get_by_role("button", name=COPY["finish"])
                        ).to_be_visible()
                        gaps = page.evaluate(_PARAGRAPH_GAPS)
                        rem = page.evaluate(_ROOT_PIXELS)
                        assert len(gaps) == 3, gaps
                        assert min(gaps) >= 0.7 * rem, (width, size, gaps)
                finally:
                    page.context.close()
        page = _open(browser, origin, width=390, scheme="light", saved=None, errors=[])
        try:
            page.keyboard.press("Tab")
            expect(page.get_by_label(COPY["password"])).to_be_focused()
            page.keyboard.press("Tab")
            expect(page.get_by_role("button", name=COPY["finish"])).to_be_focused()
            # An empty field is sent: the page's line, not the browser's.
            with page.expect_response(origin + "/finish-update") as empty:
                page.get_by_role("button", name=COPY["finish"]).click()
            assert empty.value.status == 400
            expect(page.get_by_role("alert")).to_have_text(COPY["enter_password"])
            expect(page.get_by_label(COPY["password"])).to_be_focused()
            page.get_by_label(COPY["password"]).fill("wrong")
            with page.expect_response(origin + "/finish-update") as refused:
                page.get_by_role("button", name=COPY["finish"]).click()
            assert refused.value.status == 401
            expect(page.get_by_role("alert")).to_have_text(COPY["wrong_password"])
            expect(page.get_by_label(COPY["password"])).to_have_attribute(
                "aria-invalid", "true"
            )
            expect(page.get_by_label(COPY["password"])).to_be_focused()
            # A page from before a restart carries another process's token.
            page.locator('input[name="token"]').evaluate(
                "input => { input.value = '0'.repeat(43); }"
            )
            page.get_by_label(COPY["password"]).fill(_PASSWORD)
            with page.expect_response(origin + "/finish-update") as restarted:
                page.get_by_role("button", name=COPY["finish"]).click()
            assert restarted.value.status == 409
            expect(page.get_by_role("alert")).to_have_text(COPY["restarted"])
            expect(page.get_by_label(COPY["password"])).to_be_focused()
            assert stopped == []
            page.get_by_label(COPY["password"]).fill(_PASSWORD)
            with page.expect_response(origin + "/finish-update") as finished:
                page.get_by_role("button", name=COPY["finish"]).click()
            assert finished.value.status == 200
            expect(page).to_have_title(COPY["finishing_title"])
            expect(page.locator(".login-card > p")).to_have_text(
                [COPY["finishing"], COPY["finishing_link"]]
            )
            link = page.get_by_role("link", name=COPY["finishing_link"])
            expect(link).to_have_attribute("href", "/")
            assert link.evaluate("link => getComputedStyle(link).color") == (
                page.evaluate(_TOKEN_COLOUR, "--accent-strong")
            )
            (gap,) = page.evaluate(_PARAGRAPH_GAPS)
            assert gap >= 0.7 * page.evaluate(_ROOT_PIXELS)
            with page.expect_request(origin + "/") as opened:
                link.click()
            assert opened.value.method == "GET"
            assert opened.value.post_data is None
        finally:
            page.context.close()
    assert errors == []
    assert (finish.confirmed, stopped) == ("d" * 64, [None])


@pytest.mark.parametrize(
    ("unavailable", "kept"),
    [
        ("no_password", "reset_kept_no_password"),
        ("password_unusable", "reset_kept"),
        ("hash_unreadable", "reset_kept"),
    ],
    ids=["no_password", "password_unusable", "hash_unreadable"],
)
def test_without_a_verifier_the_reason_reads_as_the_alert(
    browser: Browser, unavailable: str, kept: str
) -> None:
    """With no owner password to check, the page lists the reset, says what
    is kept, and gives the reason as its alert, spaced from the line above
    and styled as the form's status line is: danger colour, bold."""
    finish = FinishUpdate(
        ResetPending(("the test shelf and its labels",), "d" * 64),
        None,
        unavailable,
        stop=lambda: None,
    )
    errors: list[str] = []
    with _served(finish) as origin:
        widths: tuple[tuple[int, Literal["light", "dark"]], ...] = (
            (390, "light"),
            (1440, "dark"),
        )
        for width, scheme in widths:
            page = _open(
                browser, origin, width=width, scheme=scheme, saved=None, errors=errors
            )
            try:
                expect(page.locator(".login-card > p")).to_have_text(
                    [COPY[Waiting.RESET], COPY[kept], COPY[unavailable]]
                )
                alert = page.get_by_role("alert")
                expect(alert).to_have_text(COPY[unavailable])
                expect(page.locator("form")).to_have_count(0)
                style = alert.evaluate(
                    "alert => [getComputedStyle(alert).color,"
                    " getComputedStyle(alert).fontWeight]"
                )
                assert style == [page.evaluate(_TOKEN_COLOUR, "--danger"), "700"]
                for size in ("", "200%"):
                    set_root_text(page, size)
                    assert page.evaluate(_NO_SIDEWAYS_SCROLL), (width, size)
                    gaps = page.evaluate(_PARAGRAPH_GAPS)
                    assert min(gaps) >= 0.7 * page.evaluate(_ROOT_PIXELS), gaps
            finally:
                page.context.close()
    assert errors == []
