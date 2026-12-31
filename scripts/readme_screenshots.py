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
import json
import re
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Any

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
    DemoStartError,
    RunningDemo,
    running_demo,
)

from mechanical_librarian.domain.preparation_presentation import PreparationRunState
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
# Each wait is bounded, so one stall stops the capture with a named reason.
# A whole run in the browser tier takes about 85 s of the 180 s it may take.
PREPARATION_SECONDS = 120
PERMISSION_SECONDS = 60
WRITES_SECONDS = 60
SCAN_SECONDS = 60
ATTENTION_SECONDS = 30
ACTION_MILLISECONDS = 30_000
LOG_LINES = 20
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
    """A capture that cannot finish, as a short reason. A browser failure adds
    the first line of the browser's own message, which can name a page of the
    local demo service.

    `log` is the end of the demo service's log, without the claim token and
    with the folders of paths it recognises removed.
    """

    def __init__(self, reason: str, log: str = "") -> None:
        super().__init__(reason)
        self.log = log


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
        self.written: list[Path] = []

    def context(self, viewport: ViewportSize, theme: str = "light") -> BrowserContext:
        context = self.browser.new_context(
            storage_state=self.state,
            viewport=viewport,
            device_scale_factor=SCALE,
            color_scheme="dark" if theme == "dark" else "light",
            reduced_motion="reduce",
        )
        context.set_default_timeout(ACTION_MILLISECONDS)
        context.on("weberror", lambda error: self._refuse(error.error))
        return context

    def _refuse(self, error: PlaywrightError) -> None:
        if not self._is_cancelled_read(error.message):
            self.errors.append(error)

    def _is_cancelled_read(self, message: str) -> bool:
        """Whether WebKit names a read of the service that a navigation cancelled.

        It reports one as an uncaught error with these words. They cannot mean a
        cross-origin refusal here, because the address is the page's own origin.
        """

        if self.browser.browser_type.name != "webkit":
            return False
        host = re.escape(self.origin.partition("://")[2])
        return (
            re.fullmatch(rf"/{host}/\S+ due to access control checks\.", message)
            is not None
        )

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
        if path.parent == self.output:
            self.written.append(path)


def _scroll_to(locator: Locator, offset: int) -> None:
    """Scroll so the element's top sits `offset` px below the viewport top."""

    locator.evaluate(
        f"e => window.scrollTo(0, e.getBoundingClientRect().top + window.scrollY - {offset})"
    )
    locator.page.wait_for_timeout(400)


def _case_id(page: Page, origin: str, item: str) -> str:
    deadline = time.monotonic() + ATTENTION_SECONDS
    while time.monotonic() < deadline:
        items = page.request.get(origin + "/api/v1/attention").json()["items"]
        found = [value["review_case_id"] for value in items if value["item"] == item]
        if found:
            return str(found[0])
        time.sleep(1)
    raise CaptureError(f"Attention did not list {item}")


# Preparation ends other than a clean one, and the reason each gives. Blocked
# is not an end: a pause or a connection check clears and the run goes on.
_UNCLEAN_ENDS: Mapping[str, str] = {
    PreparationRunState.COMPLETED_WITH_FAILURES: "Preparation finished with failures",
    PreparationRunState.DISMISSED: "Preparation was dismissed",
}


def _wait_for_preparation(page: Page, origin: str) -> None:
    """Wait until the first preparation has finished."""

    deadline = time.monotonic() + PREPARATION_SECONDS
    while time.monotonic() < deadline:
        response = page.request.get(origin + "/api/v1/review-preparation")
        if response.ok:
            presentation = response.json()["presentation"] or {}
            state = presentation.get("state")
            if state == PreparationRunState.COMPLETED_CLEAN:
                return
            if state in _UNCLEAN_ENDS:
                raise CaptureError(_UNCLEAN_ENDS[state])
        time.sleep(1)
    raise CaptureError("Preparation did not finish")


def _wait_for_writes(page: Page, origin: str) -> None:
    """Wait until no prepared change is waiting, scheduled or being applied."""

    deadline = time.monotonic() + WRITES_SECONDS
    while time.monotonic() < deadline:
        response = page.request.get(origin + "/api/v1/activity/consent-state")
        if response.ok:
            waiting = response.json()["waiting"]
            busy = ("awaiting_permission", "scheduled", "applying", "retrying")
            if not any(waiting[key] for key in busy):
                return
        time.sleep(1)
    raise CaptureError("The demo library's writes did not finish")


def _tickable(answer: dict[str, Any], library: str) -> bool:
    """Whether Activity's permission answer lets the library be ticked."""

    prepared = next(
        (
            item["prepared"] or {}
            for item in answer["configured_libraries"]
            if item["library"] == library
        ),
        {},
    )
    return (
        answer["backup_ready"] is True
        and prepared.get("total", 0) > prepared.get("stale_manifest", 0)
        and any(
            item["library"] == library
            and item["state"] in ("allowed", "partially_allowed")
            for item in answer["capabilities"]
        )
    )


def _wait_for_permission(page: Page, origin: str, library: str) -> None:
    """Wait until the library can be given write permission.

    The first preparation ends before the backup is read, the connection's
    permissions are known and the first change is prepared, and the page reads
    all three when it opens. The answer names the demo's libraries and counts,
    and nothing private, so a failure prints it.
    """

    deadline = time.monotonic() + PERMISSION_SECONDS
    said = "no answer"
    while time.monotonic() < deadline:
        response = page.request.get(origin + "/api/v1/activity/permission-readiness")
        said = f"status {response.status}"
        if response.ok:
            answer = response.json()
            if _tickable(answer, library):
                return
            said = json.dumps(
                {
                    key: answer[key]
                    for key in ("backup_ready", "capabilities", "configured_libraries")
                }
            )
        time.sleep(1)
    raise CaptureError(f"{library} could not be given write permission: {said}")


def _scan_library(page: Page, origin: str) -> None:
    """Press Scan now on the open page and wait until the library is read.

    The answer to the press says the scan is owed, so the first reading that
    owes none comes after it, also where another scan was already running.
    """

    page.locator("button.status-trigger").click()
    activity = page.get_by_role("region", name="Background activity")
    with page.expect_response(re.compile(r"/scan$")) as pressed:
        activity.get_by_role("button", name="Scan now", exact=True).click()
    if not pressed.value.ok:
        raise CaptureError(f"Scan now was refused ({pressed.value.status})")
    page.keyboard.press("Escape")
    deadline = time.monotonic() + SCAN_SECONDS
    while time.monotonic() < deadline:
        response = page.request.get(origin + "/api/v1/review-preparation")
        if response.ok:
            (library,) = response.json()["libraries"]
            if library["state"] == "completed" and not library["rescan_requested"]:
                return
            if library["state"] == "completed_with_failures":
                raise CaptureError("The scan finished with failures")
        time.sleep(1)
    raise CaptureError("The scan did not finish")


def _settled_step(page: Page, title: str) -> None:
    """Wait until a setup step's heading has taken the focus.

    It does so one frame after the step is drawn. Text typed before that goes
    to the heading, and the field stays empty.
    """

    page.locator("h2:focus", has_text=title).wait_for()


def prepare(shots: Shots, demo: RunningDemo) -> Page:
    """Complete setup through the pages and give write permission."""

    page = shots.context(DESKTOP).new_page()
    page.goto(shots.origin)
    _settled_step(page, "Create your password")
    page.get_by_label("Setup claim token", exact=True).fill(demo.claim_token)
    page.get_by_label("Owner password", exact=True).fill(OWNER_PASSWORD)
    page.get_by_label("Confirm owner password", exact=True).fill(OWNER_PASSWORD)
    page.get_by_role("button", name="Create your password").click()
    _settled_step(page, "Connect Audiobookshelf")
    page.get_by_label("Audiobookshelf address").fill(demo.audiobookshelf.endpoint)
    key = page.get_by_role("textbox", name="Audiobookshelf API key")
    key.fill(AUDIOBOOKSHELF_KEY)
    page.get_by_role("button", name="Verify and continue").click()
    page.get_by_role("checkbox", name="Books").check()
    page.get_by_role("button", name="Continue").click()
    _settled_step(page, "Choose metadata sources")
    # The step ticks the suited sources a moment after it is drawn.
    page.locator("input[name=open-enabled]:checked").wait_for()
    for name in UNUSED_SOURCES:
        page.locator(f"input[name={name}-enabled]").uncheck()
    email = page.get_by_role("textbox", name="Open Library contact email")
    email.fill(CONTACT_EMAIL)
    google = page.get_by_role("textbox", name="Google Books API key")
    google.fill(GOOGLE_BOOKS_KEY)
    page.get_by_role("button", name="Continue").click()
    page.get_by_role("button", name="Skip for now").click()
    page.get_by_role("button", name="Start", exact=True).click()
    page.wait_for_url(re.compile(r"/library\?"))
    # The open preparation page can take a minute or more to notice that the
    # run finished, so the run is read from the API and the page reloaded.
    _wait_for_preparation(page, shots.origin)
    page.reload()
    page.get_by_text("Preparation complete").first.wait_for()
    page.get_by_role("button", name="Close").click()
    _wait_for_permission(page, shots.origin, "books")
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


def owner_choices(shots: Shots, page: Page, demo: RunningDemo) -> None:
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
    _wait_for_writes(page, origin)
    # A written cover asks for a scan by itself. It has to be over before the
    # outside edit: it could read the book before the edit or after it (#3010).
    _scan_library(page, origin)
    # Someone edits the book in Audiobookshelf before the owner's choice is
    # written, so that write stops. The question is asked again when the book
    # is next read, which on its own is at the next check of the library.
    pride = _case_id(page, origin, "li_pride")
    shots.open(page, f"/library?lens=all&preview={pride}")
    demo.audiobookshelf.edit_on_next_read("li_pride", OUTSIDE_TITLE)
    page.get_by_text("Pride and Prejudice", exact=True).first.click()
    shots.settle(page)
    _wait_for_writes(page, origin)
    _scan_library(page, origin)
    deadline = time.monotonic() + ATTENTION_SECONDS
    while time.monotonic() < deadline:
        items = page.request.get(origin + "/api/v1/attention").json()["items"]
        if any(value["item"] == "li_pride" and value["asked_again"] for value in items):
            return
        time.sleep(1)
    raise CaptureError(
        "Pride and Prejudice was not asked again: "
        + _title_state(page, origin, "li_pride")
    )


def _title_state(page: Page, origin: str, item: str) -> str:
    """What the service holds for a book's title, for a capture that gives up.

    The book's question, the newest events of its title, which carry the
    state of its write, and the library's scan.
    """

    def read(path: str) -> dict[str, Any]:
        response = page.request.get(origin + path)
        return response.json() if response.ok else {}

    asked = [
        "asked again" if value["asked_again"] else "asked"
        for value in read("/api/v1/attention").get("items", ())
        if value["item"] == item and value["destination"] == "title"
    ]
    events = [
        f"{event['event_id'].rpartition('_')[0]} {event['state']}"
        + (f" ({event['failure']})" if event["failure"] else "")
        for event in read("/api/v1/activity?page_size=100").get("events", ())
        if event["work_id"] == item and event["destination"] == "title"
    ]
    scans = [
        f"{library['state']}, {library['ready']} of {library['total']} ready"
        for library in read("/api/v1/review-preparation").get("libraries", ())
    ]
    return "; ".join(
        f"{name} {', '.join(found[:4]) or 'none'}"
        for name, found in (
            ("title question:", asked),
            ("newest title events:", events),
            ("scan:", scans),
        )
    )


def shoot_after(shots: Shots, themes: Sequence[str]) -> None:
    """Activity at both sizes, then the three phone screens on one sheet."""

    for theme in themes:
        for viewport, offset in ((DESKTOP, 96), (PHONE, 150)):
            context = shots.context(viewport, theme)
            page = context.new_page()
            shots.open(page, ACTIVITY)
            _scroll_to(page.get_by_role("heading", name="Events"), offset)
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
        path = shots.output / f"phones-{theme}.png"
        sheet.save(path)
        shots.written.append(path)


def capture(output: Path, assets: Path, themes: Sequence[str] = THEMES) -> list[Path]:
    """Run the demo, take every screen in each theme and name the files."""

    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="ml-readme-") as directory:
        work = Path(directory)
        scratch = work / "phone"
        scratch.mkdir()
        with ExitStack() as stack:
            try:
                demo = stack.enter_context(running_demo(work / "demo", assets))
            except DemoStartError as error:
                log = _service_log(error.log, (work, ROOT))
                raise CaptureError("The demo service did not start", log) from None
            driver = stack.enter_context(sync_playwright())
            browser = driver.chromium.launch(headless=True)
            try:
                shots = Shots(browser, demo.origin, output, scratch)
                page = _step("Setup did not finish", prepare, shots, demo)
                pride = _step(
                    "Setup did not finish", _case_id, page, demo.origin, "li_pride"
                )
                _step(
                    "The capture stopped at the first screens",
                    shoot_before,
                    shots,
                    themes,
                    pride,
                )
                _step(
                    "The owner's choices were not made",
                    owner_choices,
                    shots,
                    page,
                    demo,
                )
                _step(
                    "The capture stopped at the last screens",
                    shoot_after,
                    shots,
                    themes,
                )
            except CaptureError as error:
                log = _service_log(demo.log, (work, ROOT))
                raise CaptureError(str(error), log) from None
            finally:
                browser.close()
    return sorted(shots.written)


def _step[**P, R](
    reason: str, function: Callable[P, R], *args: P.args, **kwargs: P.kwargs
) -> R:
    """Run one part of the capture; a browser failure is named by its reason."""

    try:
        return function(*args, **kwargs)
    except PlaywrightError as error:
        first = error.message.splitlines()[0].rstrip(".") if error.message else ""
        raise CaptureError(f"{reason} ({first})" if first else reason) from None


# An absolute path's folders, wherever a path can start in a log line.
_FOLDERS = re.compile(r"""(?<![^\s"'(=])/(?:[^\s/"']+/)+""")


def _root_pattern(root: Path) -> re.Pattern[str]:
    """Match the folder itself, or a path inside it, but not a longer name."""

    return re.compile(re.escape(str(root)) + r"(?:/|(?![\w.-]))")


def _relative(match: re.Match[str]) -> str:
    return "" if match.group().endswith("/") else "."


def _service_log(log: Path, roots: Sequence[Path]) -> str:
    """The end of the service's log without the claim token, the run's own
    folders, or the folders of any other absolute path it recognises."""

    try:
        lines = log.read_text(errors="replace").splitlines()
    except OSError:
        return ""
    kept = []
    for line in lines:
        if "claim token" in line:
            continue
        for root in roots:
            line = _root_pattern(root).sub(_relative, line)
        kept.append(_FOLDERS.sub("", line))
    return "\n".join(kept[-LOG_LINES:])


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
            message = f"The screenshots were not taken. {error}."
            if error.log:
                message += f"\nThe demo service's log ends with:\n{error.log}"
            raise SystemExit(message) from None
    for path in written:
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
