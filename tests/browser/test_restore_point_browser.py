"""Settings deletes the restore point an upgrade keeps, in file and store
mode, and shows nothing while none is kept (#2164); the server deletes it on
its own 30 days after it was taken, and the row says on which day (#2187).

The server's `/data` holds a private `regeneration-backup` with a whole copy
of its database, as `regenerate-derived` leaves it. Access and diagnostics
shows the row after Other browsers, with the day; Delete restore point asks
once more, Keep restore point leaves it, and the second Delete removes the
folder and says so. A reload then offers nothing. A copy 31 days old when the
server starts is gone before the first read. The row fits a 320 px window at
200% text in both themes, and the whole delete is done with the keyboard.
After a password change while one is kept, Settings offers the delete, which
opens the row's question (#2770).
"""

from __future__ import annotations

import calendar
import os
import re
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest
from argon2 import PasswordHasher
from playwright.sync_api import (
    Browser,
    BrowserContext,
    ConsoleMessage,
    Page,
    expect,
    sync_playwright,
)

from tests.browser.test_review_browser import (
    _PASSWORD,
    _certificate,
    _closing_context,
    _login,
    _server,
)
from tests.browser.text_size import set_root_text
from tests.support.ports import ReservedPort

# The copy is deleted at noon UTC 40 days from now, a day still ahead, which
# the browser, in en-GB and UTC, reads with the year only in another year
# ("Sun 20 Dec", "Sun, 3 Jan 2027"). It is past the 30 days a copy made now
# keeps from its arrival (#2769), so the copy's file time decides the day.
# en-GB writes September "Sept" where Python writes "Sep", so a day in
# September moves 30 days on, into October.
_TODAY = datetime.now(UTC)
_DELETES_AT = calendar.timegm((_TODAY.year, _TODAY.month, _TODAY.day, 12, 0, 0)) + (
    40 * 86_400
)
if datetime.fromtimestamp(_DELETES_AT, UTC).month == 9:
    _DELETES_AT += 30 * 86_400
_TAKEN = _DELETES_AT - 30 * 86_400
_DAY = datetime.fromtimestamp(_DELETES_AT, UTC)
_KEPT_UNTIL = (
    f"{_DAY:%a} {_DAY.day} {_DAY:%b}"
    if _DAY.year == _TODAY.year
    else f"{_DAY:%a}, {_DAY.day} {_DAY:%b} {_DAY.year}"
)
# Playwright's text match reads the day's no-break spaces as spaces.
_DESCRIPTION = (
    f"A copy of the database from before an upgrade, kept until {_KEPT_UNTIL}."
)
_QUESTION = "Delete the restore point? It cannot be undone."
_DONE = "The restore point was deleted."
_PASSWORD_OFFER = (
    f"Until {_KEPT_UNTIL}, a database put back from the restore point uses the"
    " password from before the upgrade. Without it you cannot put back the"
    " database from before that upgrade."
)


@contextmanager
def _restore_point_server(
    mode: Literal["file", "store"],
    *,
    before_start: Callable[[Path], object] = lambda _root: None,
    lapse_at: int | None = None,
) -> Iterator[tuple[Browser, str, Path]]:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        before_start(root)
        hash_path = root / "owner.hash"
        hash_path.write_text(PasswordHasher().hash(_PASSWORD), encoding="utf-8")
        os.chmod(hash_path, 0o600)
        certificate, key = _certificate(root)
        with (
            sync_playwright() as playwright,
            closing(ReservedPort()) as reserved_port,
            _server(
                database=root / "review.sqlite3",
                hash_path=hash_path,
                certificate=certificate,
                key=key,
                port=reserved_port,
                owner_password=mode,
                restore_point_lapse_at=lapse_at,
            ) as (origin, _case_id),
        ):
            browser = playwright.chromium.launch(headless=True)
            try:
                yield browser, origin, root
            finally:
                browser.close()


def _keep_restore_point(root: Path) -> Path:
    """`regeneration-backup` as the command leaves it: a private folder with
    one whole copy of the database."""
    folder = root / "regeneration-backup"
    folder.mkdir(mode=0o700)
    copy = folder / "epoch-0.sqlite3"
    source = sqlite3.connect(f"file:{root / 'review.sqlite3'}?mode=ro", uri=True)
    target = sqlite3.connect(copy)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    copy.chmod(0o600)
    os.utime(copy, (_TAKEN, _TAKEN))
    return folder


def _context(browser: Browser, width: int, height: int) -> BrowserContext:
    """A context that reads dates as the expected lines are written."""
    return browser.new_context(
        ignore_https_errors=True,
        viewport={"width": width, "height": height},
        locale="en-GB",
        timezone_id="UTC",
    )


def _access(page: Page, origin: str) -> None:
    page.goto(f"{origin}/settings?group=access")
    page.get_by_role("heading", name="Access and diagnostics", exact=True).wait_for()
    # The section's own rows are drawn; the restore point read may follow.
    page.get_by_role("button", name="Sign out other browsers").wait_for()


def _console_errors(page: Page) -> list[str]:
    errors: list[str] = []

    def record(message: ConsoleMessage) -> None:
        if message.type == "error":
            errors.append(message.text)

    page.on("console", record)
    page.on("pageerror", lambda error: errors.append(str(error)))
    return errors


@pytest.mark.parametrize("mode", ["file", "store"], ids=["file", "store"])
def test_settings_deletes_the_restore_point(mode: Literal["file", "store"]) -> None:
    with _restore_point_server(mode) as (browser, origin, root):
        context = _context(browser, 1440, 900)
        with _closing_context(context):
            page = context.new_page()
            errors = _console_errors(page)
            _login(page, origin)
            # None kept: no row.
            _access(page, origin)
            page.wait_for_load_state("networkidle")
            expect(page.get_by_text("Restore point", exact=True)).to_have_count(0)
            expect(
                page.get_by_role("button", name="Delete restore point")
            ).to_have_count(0)

            folder = _keep_restore_point(root)
            _access(page, origin)
            trigger = page.get_by_role("button", name="Delete restore point")
            expect(trigger).to_be_visible()
            titles = page.locator(".settings-sheet .settings-field-title")
            other = titles.nth(0 if mode == "file" else 1)
            expect(other).to_have_text("Other browsers")
            expect(titles.nth(1 if mode == "file" else 2)).to_have_text("Restore point")
            description = page.get_by_text(_DESCRIPTION)
            expect(description).to_be_visible()
            # The day stays on one line.
            assert description.text_content() == _DESCRIPTION.replace(
                _KEPT_UNTIL, _KEPT_UNTIL.replace(" ", "\u00a0")
            )

            # Keep leaves it, and focus returns to the button.
            trigger.click()
            group = page.get_by_role("group", name="Confirm delete restore point")
            question = group.get_by_text(_QUESTION)
            expect(question).to_be_focused()
            group.get_by_role("button", name="Keep restore point").click()
            expect(group).to_have_count(0)
            expect(trigger).to_be_focused()
            assert os.listdir(folder) == ["epoch-0.sqlite3"]

            trigger.click()
            group.get_by_role("button", name="Delete restore point").click()
            status = page.get_by_role("status").filter(has_text=_DONE)
            expect(status).to_be_visible()
            expect(status).to_be_focused()
            expect(
                page.get_by_role("button", name="Delete restore point")
            ).to_have_count(0)
            assert not folder.exists()
            assert (root / "review.sqlite3").exists()

            page.reload()
            page.get_by_role(
                "heading", name="Access and diagnostics", exact=True
            ).wait_for()
            page.get_by_role("button", name="Sign out other browsers").wait_for()
            page.wait_for_load_state("networkidle")
            expect(page.get_by_text("Restore point", exact=True)).to_have_count(0)
            assert errors == []


@pytest.mark.parametrize("width", [320, 390], ids=["320", "390"])
def test_the_row_fits_small_windows_at_200_percent_text_in_both_themes(
    width: int,
) -> None:
    with _restore_point_server("store") as (browser, origin, root):
        folder = _keep_restore_point(root)
        context = _context(browser, width, 800)
        with _closing_context(context):
            page = context.new_page()
            errors = _console_errors(page)
            _login(page, origin)
            page.goto(f"{origin}/settings")
            page.get_by_role("combobox", name="Settings section").click()
            page.get_by_role(
                "option", name=re.compile("^Access and diagnostics")
            ).click()
            page.get_by_role(
                "heading", name="Access and diagnostics", exact=True
            ).wait_for()
            html = page.locator("html")
            before = page.get_by_role("button", name="Sign out other browsers")
            trigger = page.get_by_role("button", name="Delete restore point")
            expect(trigger).to_be_visible()
            group = page.get_by_role("group", name="Confirm delete restore point")

            def fits(where: str) -> None:
                widths = page.evaluate(
                    "() => [document.documentElement.scrollWidth, window.innerWidth]"
                )
                assert widths[0] <= widths[1], where
                for button in group.get_by_role("button").all() or [trigger]:
                    box = button.bounding_box()
                    assert box is not None, where
                    assert box["height"] >= 44, where
                    assert box["x"] >= 0, where
                    assert box["x"] + box["width"] <= widths[1], where

            for theme in ("light", "dark"):
                if html.get_attribute("data-theme") != theme:
                    page.locator(".theme-toggle").click()
                expect(html).to_have_attribute("data-theme", theme)
                for size in ("", "200%"):
                    set_root_text(page, size)
                    where = f"{theme} at {size or 'default'} text"
                    fits(where)
                    # The keyboard reaches it straight after Other browsers.
                    before.focus()
                    page.keyboard.press("Tab")
                    expect(trigger).to_be_focused()
                    page.keyboard.press("Enter")
                    expect(group.get_by_text(_QUESTION)).to_be_focused()
                    fits(f"{where}, asking")
                    page.keyboard.press("Tab")
                    page.keyboard.press("Tab")
                    expect(
                        group.get_by_role("button", name="Keep restore point")
                    ).to_be_focused()
                    page.keyboard.press("Enter")
                    expect(trigger).to_be_focused()
            # With the keyboard alone: open the question, then delete.
            page.keyboard.press("Enter")
            expect(group.get_by_text(_QUESTION)).to_be_focused()
            page.keyboard.press("Tab")
            expect(
                group.get_by_role("button", name="Delete restore point")
            ).to_be_focused()
            page.keyboard.press("Enter")
            status = page.get_by_role("status").filter(has_text=_DONE)
            expect(status).to_be_visible()
            expect(status).to_be_focused()
            widths = page.evaluate(
                "() => [document.documentElement.scrollWidth, window.innerWidth]"
            )
            assert widths[0] <= widths[1]
            assert not folder.exists()
            assert errors == []


def _old_copy(root: Path) -> None:
    """A copy taken 31 days before the server starts."""
    folder = root / "regeneration-backup"
    folder.mkdir(mode=0o700)
    copy = folder / "epoch-0.sqlite3"
    copy.write_bytes(b"a copy from an upgrade 31 days ago")
    copy.chmod(0o600)
    taken = _DELETES_AT - 31 * 86_400
    os.utime(copy, (taken, taken))


@pytest.mark.parametrize("mode", ["file", "store"], ids=["file", "store"])
def test_the_server_deletes_a_restore_point_30_days_old(
    mode: Literal["file", "store"],
) -> None:
    with _restore_point_server(mode, before_start=_old_copy, lapse_at=_DELETES_AT) as (
        browser,
        origin,
        root,
    ):
        folder = root / "regeneration-backup"
        # The first check runs as the server starts serving.
        deadline = time.monotonic() + 10
        while folder.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not folder.exists()
        context = _context(browser, 1440, 900)
        with _closing_context(context):
            page = context.new_page()
            errors = _console_errors(page)
            _login(page, origin)
            _access(page, origin)
            page.wait_for_load_state("networkidle")
            expect(page.get_by_text("Restore point", exact=True)).to_have_count(0)
            expect(
                page.get_by_role("button", name="Delete restore point")
            ).to_have_count(0)
            assert errors == []


def test_a_password_change_offers_the_delete() -> None:
    with _restore_point_server("store") as (browser, origin, root):
        folder = _keep_restore_point(root)
        context = _context(browser, 1440, 900)
        with _closing_context(context):
            page = context.new_page()
            errors = _console_errors(page)
            _login(page, origin)
            _access(page, origin)
            page.get_by_role("button", name="Change password").click()
            page.get_by_label("Current password", exact=True).fill(_PASSWORD)
            replacement = "another synthetic browser password"
            page.get_by_label("New password", exact=True).fill(replacement)
            page.get_by_label("Confirm new password", exact=True).fill(replacement)
            page.get_by_role("button", name="Change password").click()
            offer = page.get_by_role("region", name="Restore point notice")
            expect(offer.get_by_role("status")).to_have_text(_PASSWORD_OFFER)
            # The offer only opens the row's question.
            offer.get_by_role("button", name="Delete restore point").click()
            expect(offer).to_have_count(0)
            group = page.get_by_role("group", name="Confirm delete restore point")
            expect(group.get_by_text(_QUESTION)).to_be_focused()
            assert os.listdir(folder) == ["epoch-0.sqlite3"]
            group.get_by_role("button", name="Delete restore point").click()
            expect(page.get_by_role("status").filter(has_text=_DONE)).to_be_focused()
            assert not folder.exists()
            assert errors == []
