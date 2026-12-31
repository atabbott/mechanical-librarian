#!/usr/bin/env python3
"""Measure how fast the owner's pages answer on a running install (#2341).

Drives headless Chromium through the owner interactions that
``tests/slow/test_owner_browser_responsiveness.py`` times, against a live
deployment, and prints one ``owner-latency-report-v1`` JSON document: p50, p95
and maximum for each interaction, cold and warm. Cold is a new browser with an
empty cache; the probe never restarts the install.

Read-only. The browser may send only reads of the given origin, the sign-in
and the sign-out. Any other request is stopped before it leaves the browser
and counted, so no choice, setting, write, scan, provider lookup or reviewer
request can start. The report holds no title, address, search term or library
name.

Usage:
    uv run python scripts/owner_latency_probe.py http://192.0.2.10:8080

It asks for the owner password, or reads it as one line of standard input.
"""

from __future__ import annotations

import argparse
import getpass
import json
import math
import re
import statistics
import sys
import unicodedata
from collections.abc import Callable
from contextlib import closing, suppress
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    # The release workflow reads this module's report schema without the
    # development dependencies, so Playwright is imported only where it runs.
    from playwright.sync_api import Browser, Page, Route

OWNER_LATENCY_REPORT_SCHEMA = "owner-latency-report-v1"

_LOGIN = "/api/v1/session/login"
_LOGOUT = "/api/v1/session/logout"
_NO_SUCH_WORK = "zz-no-such-work-zz"
_NEEDS_EVENTS = (
    "activity_search",
    "activity_negative",
    "activity_clear",
    "activity_filter",
    "activity_range",
    "activity_deep",
    "activity_expansion",
)

# When each interaction is ready for the owner, read after every change of the
# page. An interaction starts at the owner's press or keystroke.
_TIMING = """
(() => {
    const shown = element => !!element && element.getClientRects().length > 0;
    const one = selector => document.querySelector(selector);
    const exact = (selector, text) => Array.from(document.querySelectorAll(selector))
        .some(element => shown(element) && element.textContent.trim() === text);
    const query = name => new URL(location.href).searchParams.get(name);
    const count = () => {
        const line = one('.library-works .library-works-heading>span');
        return shown(line) && !line.hasAttribute('aria-busy') ? line.textContent.trim() : '';
    };
    const works = () => /^[0-9,]+ works?/.test(count());
    const events = () => shown(one('.cm-activity-events article'));
    const settled = () => events() || shown(one('.cm-activity-empty'));
    const tests = {
        sign_in_page: () => exact('button', 'Sign in'),
        library: () => works(),
        negative_search: () => query('q') !== null && exact('p', 'No works match this search.'),
        clear_search: () => query('q') === null && works(),
        search: () => query('q') !== null && count().startsWith('Found '),
        pagination: () => exact('.library-pager span', 'Page 2') && !one('.library-pager[aria-busy]'),
        // A work the round opened: one with a review case or, for a work that
        // matched nothing, its report. The pressed row is current once the
        // page has rendered its selection, so the work open before it cannot
        // answer for it.
        selected_detail: () => (query('preview') ?? query('work')) !== null
            && probe.pressed?.getAttribute('aria-current') === 'true'
            && shown(one('.workspace-detail .selected-work-header'))
            && !one('.library-work-summary-reason[role=alert]')
            && !one('.workspace-detail .stale-build-read')
            && !Array.from(document.querySelectorAll('.workspace-detail [role=status]'))
                .some(element => element.textContent.trim().startsWith('Loading')),
        activity_navigation: () => exact('h1,h2,h3', 'Events') && settled(),
        activity_negative: () => query('q') !== null && exact('strong', 'No activity matches these filters'),
        // Asked from the empty answer above, so any event is this answer's.
        activity_search: () => query('q') !== null && events(),
        activity_clear: () => query('q') === null && events(),
        // The address changes before the answer; the control follows the answer.
        activity_filter: () => exact('button[aria-pressed=true]', 'Your choices') && settled(),
        activity_unfiltered: () => exact('button[aria-pressed=true]', 'All') && events(),
        activity_range: () => settled() && one('[aria-label="Activity date range"]')
            ?.textContent.includes('Last 90 days'),
        activity_deep: () => shown(one('.cm-activity-pagination-nav button:last-child:disabled')) && events(),
        activity_expansion: () => shown(one('.cm-activity-evidence')),
        policy_navigation: () => exact('h1,h2', 'Library policy'),
        settings_navigation: () => exact('h1,h2', 'Settings'),
        attention_status: () => shown(one('.attention-rail h2')) && !one('.attention-rail>p[role]'),
        preparation_status: () => shown(one('.preparation-popover h2')),
    };
    const probe = window.__ownerProbe = {
        test: null, started: null, ready: null, first: {}, pressed: null,
        arm(test) { this.test = test; this.started = null; this.ready = null; },
    };
    for (const type of ['pointerdown', 'keydown', 'input']) addEventListener(type, event => {
        if (probe.test && probe.started === null) {
            probe.started = event.timeStamp;
            probe.pressed = event.target.closest?.('.library-work-row') ?? null;
        }
    }, true);
    new MutationObserver(() => {
        const now = performance.now();
        for (const name of ['sign_in_page', 'library'])
            if (!(name in probe.first) && tests[name]()) probe.first[name] = now;
        if (probe.test && probe.started !== null && probe.ready === null && tests[probe.test]())
            probe.ready = now;
    }).observe(document, {
        subtree: true, childList: true, characterData: true, attributes: true,
    });
})();
"""


# Records the next press's time in the tab's session storage, which outlives
# the page load a sign-in starts.
_PRESS_KEPT = """() => addEventListener('pointerdown', event => sessionStorage.setItem(
    'ownerProbePressed', String(performance.timeOrigin + event.timeStamp)),
    {capture: true, once: true})"""


class ProbeRefused(Exception):
    """The probe stopped before measuring, with the code it prints."""


def install_origin(value: str) -> str:
    """The install's origin, from the address the owner opens it at."""
    parts = urlsplit(value)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise argparse.ArgumentTypeError("give the address as http://host:port")
    # As a browser writes it: a lower-case host, and no port the scheme implies.
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    implied = parts.port in {None, 443 if parts.scheme == "https" else 80}
    return f"{parts.scheme}://{host}" + ("" if implied else f":{parts.port}")


def request_allowed(origin: str, method: str, url: str) -> bool:
    """Whether the probe's browser may send a request."""
    parts = urlsplit(url)
    if f"{parts.scheme}://{parts.netloc}" != origin:
        return False
    return method in {"GET", "HEAD"} or (
        method == "POST" and parts.path in {_LOGIN, _LOGOUT}
    )


def search_word(label: str) -> str | None:
    """The label's first word of three letters or more, which Activity's
    search finds in the label. Composed first, since an accent stored as a
    mark of its own would end the word before it."""
    words = re.findall(r"\w{3,}", unicodedata.normalize("NFC", label))
    return words[0] if words else None


def summary(values: list[float]) -> dict[str, object]:
    """One interaction's samples as the slow tier summarises them."""
    ordered = sorted(values)
    return {
        "n": len(ordered),
        "p50_ms": round(statistics.median(ordered), 1),
        "p95_ms": round(ordered[math.ceil(len(ordered) * 0.95) - 1], 1),
        "max_ms": round(ordered[-1], 1),
    }


class _Probe:
    def __init__(self, browser: Browser, origin: str, password: str) -> None:
        self._browser = browser
        self._origin = origin
        self._password = password
        self.samples: dict[str, list[float]] = {}
        self.skipped: set[str] = set()
        self.stopped = 0

    def _guard(self, route: Route) -> None:
        if request_allowed(self._origin, route.request.method, route.request.url):
            route.continue_()
        else:
            self.stopped += 1
            route.abort()

    def _record(self, name: str, elapsed: float) -> None:
        self.samples.setdefault(name, []).append(elapsed)

    def _reach(self, page: Page, test: str, act: Callable[[], object]) -> None:
        page.evaluate("test => window.__ownerProbe.arm(test)", test)
        act()
        page.wait_for_function("() => window.__ownerProbe.ready !== null")

    def _measure(
        self, page: Page, name: str, act: Callable[[], object], test: str | None = None
    ) -> None:
        self._reach(page, test or name, act)
        self._record(
            name,
            page.evaluate(
                "() => window.__ownerProbe.ready - window.__ownerProbe.started"
            ),
        )

    def _load(
        self, page: Page, name: str, test: str, act: Callable[[], object]
    ) -> None:
        """A whole page load, from the document's own start."""
        act()
        page.wait_for_function("test => test in window.__ownerProbe.first", arg=test)
        self._record(
            name, page.evaluate("test => window.__ownerProbe.first[test]", test)
        )

    def _sign_in(self, page: Page, name: str) -> None:
        """From the press to the Library's works, across the page load."""
        page.get_by_label("Owner password", exact=True).fill(self._password)
        button = page.get_by_role("button", name="Sign in", exact=True)
        # The press's own time, kept for the tab across the page load that
        # follows it, as every other interaction starts at its input event.
        page.evaluate(_PRESS_KEPT)
        with page.expect_response(
            lambda answer: urlsplit(answer.url).path == _LOGIN
        ) as answered:
            button.click()
        if not answered.value.ok:
            raise ProbeRefused("sign_in_refused")
        page.wait_for_function(
            "() => window.__ownerProbe && 'library' in window.__ownerProbe.first"
        )
        self._record(
            name,
            page.evaluate(
                "() => performance.timeOrigin + window.__ownerProbe.first.library"
                " - Number(sessionStorage.getItem('ownerProbePressed'))"
            ),
        )

    def _sign_out(self, page: Page) -> None:
        page.get_by_role("button", name="Sign out", exact=True).click()
        page.get_by_role("button", name="Sign in", exact=True).wait_for()

    def run(self, cold: int, warm: int, search: str, timeout_ms: int) -> None:
        from playwright.sync_api import Error as PlaywrightError  # noqa: PLC0415

        for start in range(cold):
            with closing(
                self._browser.new_context(
                    viewport={"width": 1440, "height": 900}, service_workers="block"
                )
            ) as context:
                context.route("**/*", self._guard)
                context.add_init_script(_TIMING)
                page = context.new_page()
                page.set_default_timeout(timeout_ms)
                self._load(
                    page,
                    "cold_sign_in_page",
                    "sign_in_page",
                    partial(page.goto, self._origin + "/library?lens=all"),
                )
                try:
                    # Inside, so a sign-in accepted but never shown still ends.
                    self._sign_in(page, "cold_sign_in")
                    self._load(page, "cold_full_reload", "library", page.reload)
                    if start == cold - 1:
                        for sample in range(warm):
                            self._warm(page, sample, search)
                except PlaywrightError:
                    # A round that failed still ends its session if it can.
                    page.set_default_timeout(5_000)
                    with suppress(PlaywrightError):
                        self._sign_out(page)
                    raise
                self._sign_out(page)

    def _warm(self, page: Page, sample: int, search: str) -> None:
        # The Library's own address, so the last round's work is not still open.
        self._load(
            page,
            "warm_full_reload",
            "library",
            partial(page.goto, self._origin + "/library?lens=all"),
        )
        self._library(page, sample, search)
        self._activity(page)
        for name in ("Policy", "Settings"):
            link = page.get_by_role("link", name=name, exact=True)
            self._measure(page, f"{name.lower()}_navigation", link.click)
        library = page.get_by_role("link", name="Library", exact=True)
        self._measure(page, "library_navigation", library.click, "library")
        attention = page.get_by_role("button", name=re.compile(r"^Attention\b"))
        self._measure(page, "attention_status", attention.click)
        page.locator(".attention-rail").get_by_role(
            "button", name="All works", exact=True
        ).click()
        status = page.locator("button.status-trigger")
        if status.count():
            self._measure(page, "preparation_status", status.click)
            status.click()
        else:
            self.skipped.add("preparation_status")
        self._sign_out(page)
        self._sign_in(page, "warm_sign_in")

    def _library(self, page: Page, sample: int, search: str) -> None:
        box = page.locator("#library-query")
        self._measure(page, "negative_search", lambda: box.fill(_NO_SUCH_WORK))
        self._measure(page, "clear_search", lambda: box.fill(""))
        self._measure(page, "search", lambda: box.fill(search))
        # Until the whole Library answers again, the pager and rows may still
        # be the search's.
        self._reach(page, "clear_search", lambda: box.fill(""))
        # A work not already open, so opening it changes the page.
        rows = page.locator("button.library-work-row:not([aria-current])")
        following = page.locator("button.library-pager-next")
        if following.count():
            self._measure(page, "pagination", following.click)
        else:
            self.skipped.add("pagination")
        if rows.count():
            row = rows.nth(sample % rows.count())
            self._measure(page, "selected_detail", row.click)
        else:
            self.skipped.add("selected_detail")

    def _activity(self, page: Page) -> None:
        link = page.get_by_role("link", name="Activity", exact=True)
        self._measure(page, "activity_navigation", link.click)
        if not page.locator(".cm-activity-events article").count():
            self.skipped.update(_NEEDS_EVENTS)
            return
        box = page.get_by_role("searchbox", name="Search activity", exact=True)
        # A word of an event the page shows, so the search finds one.
        label = page.locator(".cm-activity-events article strong").first.inner_text()
        word = search_word(label)
        self._measure(page, "activity_negative", lambda: box.fill(_NO_SUCH_WORK))
        if word is not None:
            self._measure(page, "activity_search", lambda: box.fill(word))
            self._reach(page, "activity_negative", lambda: box.fill(_NO_SUCH_WORK))
        else:
            self.skipped.add("activity_search")
        self._measure(page, "activity_clear", lambda: box.fill(""))
        choices = page.get_by_role("button", name="Your choices", exact=True)
        self._measure(page, "activity_filter", choices.click)
        every = page.get_by_role("button", name="All", exact=True)
        self._reach(page, "activity_unfiltered", every.click)
        page.get_by_role("combobox", name="Activity date range", exact=True).click()
        longest = page.get_by_role("option", name="Last 90 days", exact=True)
        self._measure(page, "activity_range", longest.click)
        last = page.locator(".cm-activity-pagination-nav").get_by_role(
            "button", name="Last", exact=True
        )
        if last.count() and last.is_enabled():
            self._measure(page, "activity_deep", last.click)
        else:
            self.skipped.add("activity_deep")
        # A row's own toggle: a group of automatic checks opens to rows that
        # are still closed.
        details = page.locator('button[aria-controls^="activity-evidence-"]')
        if details.count():
            self._measure(page, "activity_expansion", details.first.click)
        else:
            self.skipped.add("activity_expansion")


def measure(
    origin: str,
    password: str,
    *,
    cold: int,
    warm: int,
    search: str,
    timeout_ms: int = 60_000,
) -> dict[str, object]:
    """Every interaction's percentiles, from the install at ``origin``."""
    from playwright.sync_api import sync_playwright  # noqa: PLC0415

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            probe = _Probe(browser, origin, password)
            probe.run(cold, warm, search, timeout_ms)
            version = browser.version
        finally:
            browser.close()
    return {
        "schema_version": OWNER_LATENCY_REPORT_SCHEMA,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "browser_version": version,
        "interactions": {
            name: summary(values) for name, values in sorted(probe.samples.items())
        },
        "not_measured": sorted(probe.skipped - probe.samples.keys()),
        "requests_stopped": probe.stopped,
    }


def _password() -> str:
    if sys.stdin.isatty():
        return getpass.getpass("Owner password: ")
    return sys.stdin.readline().rstrip("\n")


def _count(value: str) -> int:
    count = int(value)
    if not 1 <= count <= 100:
        raise argparse.ArgumentTypeError("give a number from 1 to 100")
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("origin", type=install_origin)
    parser.add_argument("--cold", type=_count, default=5, help="new browsers")
    parser.add_argument("--warm", type=_count, default=30, help="rounds in one")
    parser.add_argument(
        "--search", default="the", help="a word that finds works in the library"
    )
    arguments = parser.parse_args(argv)
    from playwright.sync_api import Error as PlaywrightError  # noqa: PLC0415
    from playwright.sync_api import (  # noqa: PLC0415
        TimeoutError as PlaywrightTimeoutError,
    )

    try:
        report = measure(
            arguments.origin,
            _password(),
            cold=arguments.cold,
            warm=arguments.warm,
            search=arguments.search,
        )
    except ProbeRefused as refused:
        code = str(refused)
    except PlaywrightTimeoutError:
        code = "page_not_ready"
    except PlaywrightError:
        code = "browser_failed"
    else:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    # The browser's own message can name the address or a title.
    print(json.dumps({"error": code}), file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
