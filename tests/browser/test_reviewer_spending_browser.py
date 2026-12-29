"""Settings → Reviewer asks first at a model change whose estimate does not
fit what is left of the monthly limit (ADR-0120 decision 16, #2278).

With a $30 limit, $11.60 left and a $27 estimate for the typed cover model,
"Use for cover reviews" opens the modal dialog instead of saving. Tab and
Shift+Tab stay inside it, the page behind it cannot be clicked, Escape is
Cancel and focus returns to the button, and nothing is saved. At 390 px the
dialog is not cut off.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import Mock

from argon2 import PasswordHasher
from playwright.sync_api import Browser, Page, expect, sync_playwright

from tests.support.browser_session import (
    _PASSWORD,
    _certificate,
    _closing_context,
    _login,
)
from tests.support.ports import ReservedPort
from tests.support.reviewer_spending_double import (
    estimate,
    reviewer_double,
    spending,
)
from tests.support.seeded_review_server import _server

_TITLE = "Estimate is more than is left this month"
_BODY = (
    "example/new compares the covers of your 1,722 works again, an estimated"
    " $27. $11.60 of your $30 monthly limit is left. At the limit, books are"
    " prepared without the remaining comparisons."
)


@contextmanager
def _spending_server() -> Iterator[tuple[Browser, str, list[Mock]]]:
    doubles: list[Mock] = []
    configure = reviewer_double(
        spending(estimates=[estimate("cover_observation", "example/new", 27)])
    )

    def kept(double: Mock) -> Mock:
        doubles.append(configure(double))
        return double

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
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
                reviewer_double=kept,
            ) as (origin, _case_id),
        ):
            browser = playwright.chromium.launch(headless=True)
            try:
                yield browser, origin, doubles
            finally:
                browser.close()


def _open_dialog(page: Page, origin: str) -> None:
    _login(page, origin)
    page.goto(f"{origin}/settings?group=reviewer")
    model = page.get_by_role("textbox", name="Cover model ID")
    if model.count() == 0:
        page.get_by_role("combobox", name="Cover model").click()
        page.get_by_role("option", name="Custom model ID").click()
    model.fill("example/new")
    expect(page.get_by_text("Estimate for your 1,722 works: about $27")).to_be_visible()
    page.get_by_role("button", name="Use for cover reviews").click()
    expect(page.get_by_role("dialog", name=_TITLE)).to_be_visible()


def _focus_in_dialog(page: Page) -> bool:
    return bool(
        page.evaluate(
            "() => document.activeElement?.closest('dialog[open]') !== null"
            " && document.activeElement !== document.body"
        )
    )


def test_a_model_change_that_does_not_fit_asks_first_in_a_modal_dialog() -> None:
    with _spending_server() as (browser, origin, doubles):
        context = browser.new_context(
            ignore_https_errors=True,
            viewport={"width": 1440, "height": 900},
            locale="en-GB",
            timezone_id="UTC",
        )
        with _closing_context(context):
            page = context.new_page()
            _open_dialog(page, origin)
            dialog = page.get_by_role("dialog", name=_TITLE)
            expect(dialog.get_by_text(_BODY)).to_be_visible()
            expect(
                dialog.get_by_role("button", name="Ask until the limit")
            ).to_be_focused()
            # Tab and Shift+Tab stay among the dialog's own controls.
            for key in ("Tab",) * 4 + ("Shift+Tab",) * 5:
                page.keyboard.press(key)
                assert _focus_in_dialog(page), key
            # The page behind is inert: a click on its button reaches the dialog.
            behind = page.get_by_role("button", name="Use for cover reviews")
            assert page.evaluate(
                "() => document.querySelector('dialog').matches(':modal')"
            )
            box = behind.bounding_box()
            assert box is not None
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            expect(dialog).to_be_visible()
            # Escape is Cancel: nothing is saved and focus returns.
            page.keyboard.press("Escape")
            expect(page.get_by_role("dialog")).to_have_count(0)
            expect(behind).to_be_focused()
            assert all(
                double.configure_openrouter.call_count == 0 for double in doubles
            )


def test_the_dialog_fits_a_390_px_window() -> None:
    with _spending_server() as (browser, origin, _doubles):
        for scheme in ("light", "dark"):
            context = browser.new_context(
                ignore_https_errors=True,
                viewport={"width": 390, "height": 844},
                locale="en-GB",
                timezone_id="UTC",
                color_scheme=scheme,
            )
            with _closing_context(context):
                page = context.new_page()
                _open_dialog(page, origin)
                dialog = page.get_by_role("dialog", name=_TITLE)
                box = dialog.bounding_box()
                assert box is not None
                assert box["x"] >= 0 and box["x"] + box["width"] <= 390, box
                assert page.evaluate(
                    "() => { const d = document.querySelector('dialog');"
                    " return d.scrollWidth <= d.clientWidth }"
                )
                for name in (
                    "Ask until the limit",
                    "Change model without new questions",
                    "Cancel",
                ):
                    button = dialog.get_by_role("button", name=name)
                    expect(button).to_be_in_viewport()
                    inner = button.bounding_box()
                    assert inner is not None
                    assert inner["x"] + inner["width"] <= 390, (name, inner)
