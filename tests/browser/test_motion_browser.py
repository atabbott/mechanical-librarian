"""Purposeful motion keeps real decisions, focus and reduced states authoritative."""

from __future__ import annotations

import os
from contextlib import closing
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from playwright.sync_api import expect, sync_playwright

from mechanical_librarian.interfaces.web import app as web_app
from mechanical_librarian.interfaces.web.react_assets import ReactAssetLoader
from tests.support.browser_session import _PASSWORD, _certificate, _login
from tests.support.owner_responsiveness import running_owner_fixture
from tests.support.ports import ReservedPort
from tests.support.seeded_review_server import _server


@pytest.mark.parametrize("width", [390, 900, 1440])
def test_motion_confirmation_disclosure_and_live_reduction(
    tmp_path: Path, width: int
) -> None:
    """Actual saved settings stop motion; confirmed fields keep their own receipt."""
    os.chmod(tmp_path, 0o700)
    password = tmp_path / "owner.hash"
    password.write_text(PasswordHasher().hash(_PASSWORD), encoding="utf-8")
    os.chmod(password, 0o600)
    certificate, key = _certificate(tmp_path)
    with (
        closing(ReservedPort()) as port,
        _server(
            database=tmp_path / "review.sqlite3",
            hash_path=password,
            certificate=certificate,
            key=key,
            port=port,
            cohort=2,
        ) as (origin, case_id),
        sync_playwright() as playwright,
    ):
        assert port.number != 8080
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            ignore_https_errors=True, viewport={"width": width, "height": 900}
        )
        page = context.new_page()
        _login(page, origin)
        page.goto(f"{origin}/library?lens=all&preview={case_id}")
        choices = page.locator('.decision-canvas [role="radio"]')
        choices.first.wait_for()
        stepped = page.locator(".library-workspace[data-step-to]")
        expect(stepped).to_have_count(0)
        # A mounted identity and ribbon survive the confirmed answer.
        page.locator(".selected-work-header").evaluate(
            "node => node.dataset.motionIdentity = 'kept'"
        )
        page.locator(".field-filmstrip").evaluate(
            "node => node.dataset.motionIdentity = 'kept'"
        )
        field = page.locator(
            '.field-filmstrip [aria-current="true"] strong'
        ).inner_text()
        choices.first.click()
        receipt = page.get_by_text(f"{field} recorded.", exact=True)
        expect(receipt).to_be_visible()
        expect(page.locator(".selected-work-header")).to_have_attribute(
            "data-motion-identity", "kept"
        )
        expect(page.locator(".field-filmstrip")).to_have_attribute(
            "data-motion-identity", "kept"
        )
        # Finishing animation cannot remove persistent feedback.
        receipt.evaluate(
            "node => Promise.allSettled(node.getAnimations().map(animation => animation.finished))"
        )
        expect(receipt).to_be_visible()
        page.reload()
        expect(page.locator(".field-receipt")).to_be_empty()
        if width == 900:
            # Library opens a work of its own here; the owner took no step.
            page.goto(f"{origin}/library?lens=all")
            page.locator(".selected-work-header").wait_for()
            expect(stepped).to_have_count(0)
        if width == 390:
            page.goto(f"{origin}/library?lens=all")
            works = page.locator(".library-works")
            name = "node => getComputedStyle(node).animationName"
            row = page.locator(".library-work-row").first
            row.wait_for()
            # Arriving is not a step between the list and a work.
            assert works.evaluate(name) == "none"
            row.click()
            page.locator(".selected-work-header").wait_for()
            assert page.locator(".workspace-detail").evaluate(name) == "detail-in"
            page.get_by_role("button", name="Back to works", exact=True).click()
            expect(row).to_be_focused()
            assert works.evaluate(name) == "list-in"
        page.goto(f"{origin}/settings?group=appearance")
        page.get_by_role("group", name="Motion", exact=True).get_by_role(
            "button", name="Always reduced", exact=True
        ).click()
        tray = page.locator(".cm-finish-tray")
        expect(tray).to_be_visible()
        page.get_by_role("button", name="Save settings", exact=True).click()
        expect(
            page.get_by_text("Settings saved and in use.", exact=True)
        ).to_be_visible()
        expect(page.locator("html")).to_have_attribute(
            "data-reduced-motion", "always-reduced"
        )
        assert (
            page.locator(".settings-saved").evaluate(
                "node => getComputedStyle(node).animationName"
            )
            == "none"
        )
        page.goto(f"{origin}/library?lens=all&preview={case_id}&attention=open")
        expect(page.locator("html")).to_have_attribute(
            "data-reduced-motion", "always-reduced"
        )
        rail = page.get_by_role("complementary", name="Attention queue")
        expect(rail).to_be_visible()
        assert rail.evaluate("node => getComputedStyle(node).animationName") == "none"
        rail.get_by_role("button", name="All works", exact=True).click()
        expect(rail).to_have_count(0)
        context.close()
        browser.close()


def test_popover_tab_departure_preserves_native_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The closed pixels cannot trap focus or change the browser's Tab target."""
    monkeypatch.setattr(
        web_app,
        "ReactAssetLoader",
        lambda: ReactAssetLoader(Path(os.environ["ML_REACT_ASSET_DIR"])),
    )
    with (
        running_owner_fixture(tmp_path, 5, prepare=True, keep_preparing=True) as (
            _,
            origin,
        ),
        sync_playwright() as playwright,
    ):
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page.goto(origin + "/login")
        page.get_by_label("Password").fill("synthetic-owner")
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.get_by_role("heading", name="Library", exact=True).wait_for()
        trigger = page.locator(".status-trigger")
        trigger.click()
        popover = page.get_by_role("region", name="Background activity", exact=True)
        expect(popover).to_be_visible()
        popover.get_by_role("button", name="Close", exact=True).focus()
        page.keyboard.press("Tab")
        expect(popover).to_have_count(0)
        expect(trigger).not_to_be_focused()
        trigger.click()
        popover.get_by_role("button", name="Scan now", exact=True).first.focus()
        page.keyboard.press("Shift+Tab")
        expect(popover).to_have_count(0)
        expect(trigger).to_be_focused()
        context.close()
        browser.close()
