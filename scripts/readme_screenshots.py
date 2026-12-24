#!/usr/bin/env python3
"""Take the README screenshots from this checkout's build.

The service runs against the synthetic public-domain demo library in
`tests/support/readme_demo.py`. Setup is completed through the real pages,
write permission is given for the demo library, and each screen is saved at a
fixed size in light and dark. The owner's choices are made between the two
rounds of shots, so Activity shows both automatic changes and the owner's, and
an edit made in Audiobookshelf meanwhile leaves Pride and Prejudice asked
again.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# ruff: noqa: E402
# The demo lives in `tests/support`, which is importable only from the
# repository root inserted above.

from PIL import Image
from playwright.sync_api import (
    Browser,
    BrowserContext,
    Locator,
    Page,
    StorageState,
    ViewportSize,
    sync_playwright,
)
from playwright.sync_api import Error as PlaywrightError
from scripts.build_frontend import FrontendBuildError, build_frontend
from tests.support.readme_demo import (
    AUDIOBOOKSHELF_KEY,
    CONTACT_EMAIL,
    GOOGLE_BOOKS_KEY,
    OUTSIDE_TITLE,
    OWNER_PASSWORD,
    RunningDemo,
    running_demo,
)

from mechanical_librarian.interfaces.web.react_assets import (
    ReactAssetError,
    load_react_asset_bundle,
)

DESKTOP: ViewportSize = {"width": 1280, "height": 860}
PHONE: ViewportSize = {"width": 390, "height": 844}
SCALE = 2
THEMES = ("light", "dark")
SHEET_BACKGROUND = {"light": (236, 233, 226), "dark": (24, 26, 27)}
ACTIVITY = "/activity?eventType=review&rangeDays=30&page=1&pageSize=25"
COVERS = "/library?lens=all&view=covers&tab=decide"
# Sources the demo does not answer for, turned off on the sources step.
UNUSED_SOURCES = (
    "inventaire",
    "hardcover",
    "itunes",
    "audible",
    "audnexus",
    "audiosilo",
)


class CaptureError(RuntimeError):
    """A capture that cannot finish, said without paths or values."""


class Shots:
    """One browser, the owner's signed-in state and every page error seen."""

    def __init__(
        self, browser: Browser, origin: str, output: Path, scratch: Path
    ) -> None:
        self.browser = browser
        self.origin = origin
        self.output = output
        self.scratch = scratch
        self.state: StorageState | None = None
        self.errors: list[PlaywrightError] = []

    def context(self, viewport: ViewportSize, theme: str = "light") -> BrowserContext:
        context = self.browser.new_context(
            storage_state=self.state,
            viewport=viewport,
            device_scale_factor=SCALE,
            color_scheme="dark" if theme == "dark" else "light",
            reduced_motion="reduce",
        )
        context.on("weberror", lambda error: self.errors.append(error.error))
        return context

    def open(self, page: Page, path: str) -> None:
        page.goto(self.origin + path)
        self.settle(page)

    def settle(self, page: Page) -> None:
        page.wait_for_load_state("networkidle")
        page.wait_for_timeout(1200)
        if self.errors:
            raise CaptureError(f"A page failed: {self.errors[0].message}")

    def save(self, page: Page, path: Path) -> None:
        page.screenshot(path=str(path), animations="disabled", caret="hide")


def _scroll_to(locator: Locator, offset: int) -> None:
    """Scroll so the element's top sits `offset` px below the viewport top."""

    locator.evaluate(
        f"e => window.scrollTo(0, e.getBoundingClientRect().top + window.scrollY - {offset})"
    )
    locator.page.wait_for_timeout(400)


def _case_id(page: Page, origin: str, item: str) -> str:
    for _ in range(60):
        items = page.request.get(origin + "/api/v1/attention").json()["items"]
        found = [value["review_case_id"] for value in items if value["item"] == item]
        if found:
            return str(found[0])
        time.sleep(1)
    raise CaptureError(f"Attention did not list {item}")


def _wait_for_writes(page: Page, origin: str) -> None:
    """Wait until no prepared change is waiting, scheduled or being applied."""

    for _ in range(180):
        state = page.request.get(origin + "/api/v1/activity/consent-state").json()
        waiting = state["waiting"]
        busy = ("awaiting_permission", "scheduled", "applying", "retrying")
        if not any(waiting[key] for key in busy):
            return
        time.sleep(1)
    raise CaptureError("The demo library's writes did not finish")


def prepare(shots: Shots, demo: RunningDemo) -> Page:
    """Complete setup through the pages and give write permission."""

    page = shots.context(DESKTOP).new_page()
    page.goto(shots.origin)
    page.get_by_label("Setup claim token", exact=True).fill(demo.claim_token)
    page.get_by_label("Owner password", exact=True).fill(OWNER_PASSWORD)
    page.get_by_label("Confirm owner password", exact=True).fill(OWNER_PASSWORD)
    page.get_by_role("button", name="Create your password").click()
    page.get_by_label("Audiobookshelf address").fill(demo.audiobookshelf.endpoint)
    key = page.get_by_role("textbox", name="Audiobookshelf API key")
    key.fill(AUDIOBOOKSHELF_KEY)
    page.get_by_role("button", name="Verify and continue").click()
    page.get_by_role("checkbox", name="Books").check()
    page.get_by_role("button", name="Continue").click()
    page.locator("input[name=open-enabled]").wait_for()
    for name in UNUSED_SOURCES:
        page.locator(f"input[name={name}-enabled]").uncheck()
    email = page.get_by_role("textbox", name="Open Library contact email")
    email.fill(CONTACT_EMAIL)
    google = page.get_by_role("textbox", name="Google Books API key")
    google.fill(GOOGLE_BOOKS_KEY)
    page.get_by_role("button", name="Continue").click()
    page.get_by_role("button", name="Skip for now").click()
    page.get_by_role("button", name="Start", exact=True).click()
    page.get_by_text("Preparation complete").first.wait_for(timeout=180_000)
    page.get_by_role("button", name="Close").click()
    shots.open(page, "/activity#activity-consent")
    page.get_by_role("checkbox", name="Books").check()
    page.get_by_role("button", name="Confirm write permissions").click()
    _wait_for_writes(page, shots.origin)
    shots.state = page.context.storage_state()
    return page


def shoot_before(shots: Shots, themes: Sequence[str], pride: str) -> None:
    """Library, Covers and Policy at desktop size; the phone question and cover."""

    for theme in themes:
        context = shots.context(DESKTOP, theme)
        page = context.new_page()
        shots.open(page, f"/library?lens=all&preview={pride}")
        shots.save(page, shots.output / f"library-{theme}.png")
        shots.open(page, COVERS)
        shots.save(page, shots.output / f"covers-{theme}.png")
        shots.open(page, "/policy?section=identity")
        shots.save(page, shots.output / f"policy-{theme}.png")
        context.close()
        context = shots.context(PHONE, theme)
        page = context.new_page()
        shots.open(page, f"/library?lens=all&preview={pride}")
        question = "Which title should this work use?"
        _scroll_to(page.get_by_role("heading", name=question), 150)
        shots.save(page, shots.scratch / f"question-{theme}.png")
        shots.open(page, COVERS)
        page.get_by_role("button", name="Frankenstein").first.click()
        shots.settle(page)
        _scroll_to(page.get_by_role("heading", name="Frankenstein").last, 150)
        shots.save(page, shots.scratch / f"covers-{theme}.png")
        context.close()


def owner_choices(shots: Shots, page: Page, demo: RunningDemo, pride: str) -> None:
    """A source's title, a kept file title and a cover switch; Pride stops."""

    origin = shots.origin
    choices = (
        ("li_alice", "Alice's Adventures in Wonderland"),
        ("li_moby", "Moby-Dick; or, The Whale"),
    )
    for item, title in choices:
        shots.open(page, f"/library?lens=all&preview={_case_id(page, origin, item)}")
        page.get_by_text(title, exact=True).first.click()
        shots.settle(page)
    shots.open(page, COVERS)
    page.get_by_text("Suggested", exact=True).first.click()
    shots.settle(page)
    # Someone edits the book in Audiobookshelf before the owner's choice is
    # written, so that write stops and the question is asked again.
    shots.open(page, f"/library?lens=all&preview={pride}")
    demo.audiobookshelf.edit_on_next_read("li_pride", OUTSIDE_TITLE)
    page.get_by_text("Pride and Prejudice", exact=True).first.click()
    shots.settle(page)
    _wait_for_writes(page, origin)
    for _ in range(60):
        items = page.request.get(origin + "/api/v1/attention").json()["items"]
        if any(value["item"] == "li_pride" and value["asked_again"] for value in items):
            return
        time.sleep(1)
    raise CaptureError("Pride and Prejudice was not asked again")


def shoot_after(shots: Shots, themes: Sequence[str]) -> None:
    """Activity at both sizes, then the three phone screens on one sheet."""

    for theme in themes:
        for viewport, offset in ((DESKTOP, 96), (PHONE, 150)):
            context = shots.context(viewport, theme)
            page = context.new_page()
            shots.open(page, ACTIVITY)
            _scroll_to(page.get_by_role("heading", name="Ledger"), offset)
            folder = shots.output if viewport is DESKTOP else shots.scratch
            shots.save(page, folder / f"activity-{theme}.png")
            context.close()
        names = ("question", "covers", "activity")
        images = [
            Image.open(shots.scratch / f"{name}-{theme}.png").convert("RGB")
            for name in names
        ]
        gap = 48
        width = sum(image.width for image in images) + gap * (len(images) + 1)
        height = max(image.height for image in images) + gap * 2
        sheet = Image.new("RGB", (width, height), SHEET_BACKGROUND[theme])
        left = gap
        for image in images:
            sheet.paste(image, (left, gap))
            left += image.width + gap
        sheet.save(shots.output / f"phones-{theme}.png")


def capture(output: Path, assets: Path, themes: Sequence[str] = THEMES) -> list[Path]:
    """Run the demo, take every screen in each theme and name the files."""

    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ml-readme-") as directory:
        work = Path(directory)
        scratch = work / "phone"
        scratch.mkdir()
        with running_demo(work / "demo", assets) as demo, sync_playwright() as driver:
            browser = driver.chromium.launch(headless=True)
            try:
                shots = Shots(browser, demo.origin, output, scratch)
                page = prepare(shots, demo)
                pride = _case_id(page, demo.origin, "li_pride")
                shoot_before(shots, themes, pride)
                owner_choices(shots, page, demo, pride)
                shoot_after(shots, themes)
            finally:
                browser.close()
    return sorted(output.glob("*.png"))


def _validated_assets(assets: Path) -> None:
    try:
        load_react_asset_bundle(assets)
    except ReactAssetError as error:
        raise SystemExit(f"The frontend build cannot be used: {error.code}.") from None
    except OSError:
        raise SystemExit(
            "The frontend build cannot be read. Check that it has review-assets-v1.json."
        ) from None


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Take the README screenshots. The service runs from this checkout "
            "against a synthetic library of six public-domain books."
        )
    )
    parser.add_argument(
        "output",
        type=Path,
        metavar="OUTPUT_DIR",
        help=(
            "Directory the PNG files are written to. Files with the same "
            "names are overwritten."
        ),
    )
    parser.add_argument(
        "--assets",
        type=Path,
        help=(
            "Directory of an existing frontend build. Without it, the "
            "frontend is built first."
        ),
    )
    values = parser.parse_args(arguments)
    with tempfile.TemporaryDirectory(prefix="ml-readme-assets-") as directory:
        assets = values.assets
        if assets is None:
            assets = Path(directory) / "assets"
            try:
                build_frontend(ROOT, assets)
            except FrontendBuildError as error:
                raise SystemExit(f"The frontend could not be built: {error}.") from None
        _validated_assets(assets)
        try:
            written = capture(values.output, assets)
        except CaptureError as error:
            raise SystemExit(f"The screenshots were not taken. {error}.") from None
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
