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

import itertools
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

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import (
    FakeBackupReadiness,
    FakeCapabilityObserver,
    FakeDependencyCurrentness,
    FakeForwardReevaluation,
    FakeTargetService,
    PrivateCoverRecoveryStore,
)
from mechanical_librarian.adapters.field_effect_runtime import PersistedEffectConsent
from mechanical_librarian.application.configuration import LibraryConfiguration
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    CapabilityObservation,
    GuardedFieldApplication,
    TargetObservation,
    TargetServiceUnavailable,
)
from mechanical_librarian.application.genre_lists import GenreListChangeRequest
from mechanical_librarian.application.owner_settings import (
    FileOwnerSettingsRepository,
    OwnerSettingsOperations,
)
from mechanical_librarian.application.review_web import RecordHumanDecision
from mechanical_librarian.domain.field_effect import FieldEffectPlan
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.interfaces.web.react_assets import ReactAssetLoader
from tests.browser.text_size import set_root_text
from tests.support.genre_list_store import LIBRARY, genre_store, name_token
from tests.support.review_web_doubles import idle_preparation
from tests.support.signed_in_app import NOW, ORIGIN, _Live, _signed_in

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


_CAPABILITY = "c" * 64


class _Observer(FakeCapabilityObserver):
    """The connection as the worker observes it: lost for a work in `down`
    once a read of it went unanswered, so its write waits for Try again
    rather than being planned again at once."""

    def __init__(self, library: _Library) -> None:
        super().__init__(_CAPABILITY)
        self.library = library

    def observe(self, plan: FieldEffectPlan) -> CapabilityObservation:
        if plan.work_id in self.library.down & self.library.unanswered:
            return CapabilityObservation("connection_unavailable", self.digest, False)
        return super().observe(plan)


class _Library(FakeTargetService):
    """A fake Audiobookshelf whose works hold the genres their reports read,
    and whose connection does not answer for the works in `down`."""

    def __init__(self) -> None:
        super().__init__()
        self.down: set[str] = set()
        # The works in `down` whose read went unanswered.
        self.unanswered: set[str] = set()
        self.worker: ContinuousGuardedApplication | None = None

    def read(self, plan: FieldEffectPlan) -> TargetObservation:
        if plan.work_id in self.down:
            self.unanswered.add(plan.work_id)
            raise TargetServiceUnavailable("connection")
        with self._lock:
            if self._key(plan) not in self._values:
                self.seed(plan)
        return super().read(plan)

    def application(self, repository: Any, root: Path) -> ContinuousGuardedApplication:
        """The write worker over this library, with genres consented."""
        repository.bind_consent_library_ids(
            (
                LibraryConfiguration(
                    LIBRARY, "primary", "library-id", "ebook", LIBRARY, ()
                ),
            )
        )
        repository.grant_field_effect_consents("primary", (LIBRARY,), ("genres",), NOW)
        ticks = [NOW]

        def clock() -> int:
            ticks[0] += 1
            return ticks[0]

        observer = _Observer(self)
        authority = PersistedFieldEffectAuthority(repository)
        served = ("primary", LIBRARY)
        self.worker = ContinuousGuardedApplication(
            repository,
            {
                served: GuardedFieldApplication(
                    repository,
                    self,
                    FakeBackupReadiness(),
                    observer,
                    authority,
                    FakeDependencyCurrentness(),
                    PersistedEffectConsent(repository),
                    PrivateCoverRecoveryStore(root / "recovery", lambda _: b""),
                    FakeForwardReevaluation(),
                    clock,
                )
            },
            {served: observer},
            authority,
            (served,),
            clock,
            lambda *_: None,
        )
        return self.worker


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
    # Live update frames the next subscribe is answered with.
    frames: list[str]
    # The fake Audiobookshelf the application writes genres to, when it writes.
    library: _Library | None = None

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


_SEQUENCE = itertools.count(1)


def _frame(topic: str, subject: str | None = None) -> str:
    """One live update frame, each its own sequence as the stream numbers
    them."""
    sequence = next(_SEQUENCE)
    data = json.dumps({"sequence": sequence, "subject": subject, "topic": topic})
    return f"retry: 200\nid: test-{sequence}\nevent: {topic}\ndata: {data}\n\n"


@contextmanager
def _served(
    browser: Browser,
    tmp_path: Path,
    width: int = 1440,
    scheme: str = "light",
    works: tuple[tuple[tuple[str, ...], tuple[str, ...] | None], ...] | None = None,
    url: Callable[[list[Any]], str] | None = None,
    prepare: Callable[[Any, list[Any]], None] | None = None,
    writes: bool = False,
) -> Iterator[_Served]:
    """A signed-in page on the real application over a real genre store.

    By default item 0 holds Weird West and is offered it with Fantasy, item 1
    is offered Weird West, item 2 holds Ghosts and item 3 Dark Academia.
    `prepare` changes the store before the page opens. With `writes`, genres
    may be written and the application's own write worker writes them to a
    fake Audiobookshelf, through every guard a write has.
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
    if prepare is not None:
        prepare(repository, published)
    library = _Library() if writes else None
    composition: dict[str, Any] = (
        {}
        if library is None
        else {"field_application": library.application(repository, tmp_path)}
    )
    try:
        with _signed_in(
            tmp_path,
            repository,
            settings=_settings(),
            review_preparation=idle_preparation("primary", LIBRARY),
            react_asset_loader=ReactAssetLoader(Path(os.environ["ML_REACT_ASSET_DIR"])),
            **composition,
        ) as live:
            if library is not None and library.worker is not None:
                publish = library.worker._announce

                def announce(topic: str, subject: str | None) -> None:
                    publish(topic, subject)
                    frames.append(_frame(topic, subject))

                library.worker.attach_updates(announce)

            def forward(route: Route) -> None:
                request = route.request
                path = request.url.removeprefix(ORIGIN)
                if path.startswith("/api/v1/updates"):
                    # Each answer ends the stream, and the browser connects
                    # again after `retry`, so the page stays live and a frame
                    # queued meanwhile arrives within that time.
                    # The write worker queues frames from its own thread, so
                    # only what this answer carries is taken.
                    queued = [frames.pop(0) for _ in range(len(frames))]
                    route.fulfill(
                        status=200,
                        headers={"Content-Type": "text/event-stream"},
                        body="retry: 300\n\n" + "".join(queued),
                    )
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
                    library,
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
    served.frames.append(_frame("library", successor))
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
        expect(page.get_by_role("combobox", name="Library", exact=True)).to_be_visible()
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


_NAME = "Weird West"


def _answered(repository: Any, published: list[Any]) -> None:
    """Weird West means Horror, so the works that hold it can be answered."""
    repository.record_genre_list_change(
        GenreListChangeRequest(LIBRARY, 0, "map_name", name=_NAME, genres=(_HORROR,)),
        "a" * 64,
        NOW,
    )


def _hold(repository: Any, case_id: str, outcome: str) -> None:
    """The owner's own answer on one work's genres, as the case page records it."""
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "genres"
    )
    RecordHumanDecision(repository, lambda: NOW).run(
        case_id,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="genres",
        actor="owner",
        outcome=outcome,
        selected_value=None,
        idempotency_key=f"genre-browser-{outcome}-{case_id[-12:]}",
    )


def _name_url(published: list[Any]) -> str:
    return f"{_VIEW_URL}&open=name:{name_token(_NAME)}"


def _holding(count: int) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
    return tuple((("Fantasy",), ("Drama", _NAME)) for _ in range(count))


def _settled(served: _Served, changed: int = 0) -> dict[str, Any]:
    """Wait until no work of the latest press is still writing and at least
    `changed` of them are written. The worker's own frames tell the page.

    A write tried again can stay counted as stopped until the worker plans it
    anew, so after Try again the test names the count it waits for."""
    for _ in range(200):
        _, _, _, works = served.live.call(
            "GET",
            f"/api/v1/library/genres/works?library={LIBRARY}&name={name_token(_NAME)}",
        )
        latest = cast("dict[str, Any]", works)["apply"]["latest"]
        if (
            latest is not None
            and latest["writing"] == 0
            and latest["changed"] >= changed
        ):
            return cast("dict[str, Any]", latest)
        served.page.wait_for_timeout(50)
    raise AssertionError("the press's writes did not settle")


def _result(page: Page) -> Any:
    return page.locator(".genres-result")


def test_an_answer_applies_to_several_works_and_skips_the_ones_the_owner_holds(
    browser: Browser, tmp_path: Path
) -> None:
    """Four works hold Weird West, one pinned and one the owner answered: the
    press asks first, Escape takes it back, and once pressed the two others
    are written to the library and the two held are skipped and kept."""

    def prepare(repository: Any, published: list[Any]) -> None:
        _answered(repository, published)
        _hold(repository, published[0][1], "pin")
        _hold(repository, published[1][1], "keep_current")

    with _served(
        browser,
        tmp_path,
        works=_holding(4),
        url=_name_url,
        prepare=prepare,
        writes=True,
    ) as served:
        page = served.page
        expect(_heading(page, re.compile(rf"^{_NAME}"))).to_be_visible()
        expect(
            page.get_by_text("No work has changed. 4 still hold Weird West.")
        ).to_be_visible()
        apply = page.get_by_role("button", name="Apply to 4 works", exact=True)
        apply.click()
        ask = page.get_by_role("group", name="Apply to 4 works")
        expect(ask).to_be_focused()
        expect(ask).to_contain_text(
            "Write Horror in place of Weird West on 4 works? Pinned works and"
            " works you changed are skipped."
        )
        page.keyboard.press("Escape")
        expect(apply).to_be_focused()

        apply.click()
        ask.get_by_role("button", name="Apply to 4 works").click()
        result = _result(page)
        expect(result).to_be_focused()
        expect(result).to_contain_text("Skipped 1 pinned and 1 you changed.")
        latest = _settled(served)
        assert (latest["changed"], latest["skipped"]["pinned"]) == (2, 1)
        assert latest["skipped"]["yours"] == 1
        expect(result).to_have_text(
            "Changed 2 works. Skipped 1 pinned and 1 you changed."
        )
        # Written to the library in place of the name; the held works are not.
        assert served.library is not None
        written = sorted(
            tuple(cast("list[str]", value))
            for key, value in served.library._values.items()
            if key[2] in {"item-2", "item-3"}
        )
        assert written == [("Drama", "Horror"), ("Drama", "Horror")]
        assert not {key[2] for key in served.library._values} & {"item-0", "item-1"}
        assert served.errors == []


def test_a_press_stopped_part_way_says_so_and_try_again_finishes_it(
    browser: Browser, tmp_path: Path
) -> None:
    """Audiobookshelf does not answer for one of three works: the line says
    how far the press got, and its button tries that work again once
    Audiobookshelf answers, which the worker takes up at once."""
    with _served(
        browser,
        tmp_path,
        works=_holding(3),
        url=_name_url,
        prepare=_answered,
        writes=True,
    ) as served:
        page = served.page
        assert served.library is not None
        served.library.down = {"item-2"}
        page.get_by_role("button", name="Apply to 3 works", exact=True).click()
        page.get_by_role("group", name="Apply to 3 works").get_by_role(
            "button", name="Apply to 3 works"
        ).click()
        latest = _settled(served)
        assert (latest["changed"], latest["stopped_connection"]) == (2, 1)
        result = _result(page)
        expect(result).to_have_text(
            "Changed 2 of 3 works, then Audiobookshelf did not answer."
        )
        retry = page.locator(".genres-apply").get_by_role(
            "button", name="Apply to 1 work", exact=True
        )
        served.library.down = set()
        retry.click()
        expect(result).to_be_focused()
        latest = _settled(served, changed=3)
        assert (latest["changed"], latest["stopped_connection"]) == (3, 0)
        expect(result).to_have_text("Changed 3 works.")
        expect(retry).to_have_count(0)
        assert served.errors == []


def test_a_name_on_more_than_200_works_is_answered_200_at_a_time(
    browser: Browser, tmp_path: Path
) -> None:
    with _served(
        browser, tmp_path, works=_holding(201), url=_name_url, prepare=_answered
    ) as served:
        page = served.page
        expect(
            page.get_by_text(
                "No work has changed. 201 still hold Weird West, and one answer"
                " reaches 200."
            )
        ).to_be_visible()
        expect(
            page.get_by_role("button", name="Apply to 200 works", exact=True)
        ).to_be_visible()
        links = page.locator(".genres-works").get_by_role("link")
        expect(links).to_have_count(4)
        page.get_by_role("button", name="Show 4 more works").click()
        expect(links).to_have_count(8)
        expect(links.nth(4)).to_be_focused()
        page.get_by_role("button", name="Show fewer works").click()
        expect(links).to_have_count(4)
        expect(
            page.get_by_role("button", name="Apply to 200 works", exact=True)
        ).to_be_visible()
        assert served.errors == []


@pytest.mark.parametrize(("width", "text"), [(1440, "100%"), (390, "200%")])
def test_an_answer_is_applied_by_keyboard_alone(
    browser: Browser, tmp_path: Path, width: int, text: str
) -> None:
    """From the name's heading, Tab reaches Apply, Enter asks, Tab and Enter
    press it, and focus lands on the result; at 390 pixels with 200% text
    nothing scrolls sideways or is cut off on the way."""
    with _served(
        browser,
        tmp_path,
        width=width,
        works=_holding(2),
        url=_name_url,
        prepare=_answered,
        writes=True,
    ) as served:
        page = served.page
        set_root_text(page, text)
        heading = _heading(page, re.compile(rf"^{_NAME}"))
        expect(heading).to_be_visible()
        heading.focus()
        apply = page.get_by_role("button", name="Apply to 2 works", exact=True)
        for _ in range(30):
            if apply.evaluate("button => button === document.activeElement"):
                break
            page.keyboard.press("Tab")
        expect(apply).to_be_focused()
        page.keyboard.press("Enter")
        ask = page.get_by_role("group", name="Apply to 2 works")
        expect(ask).to_be_focused()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert page.evaluate(_CUT_OFF) == []
        page.keyboard.press("Tab")
        expect(ask.get_by_role("button", name="Apply to 2 works")).to_be_focused()
        page.keyboard.press("Enter")
        result = _result(page)
        expect(result).to_be_focused()
        _settled(served)
        expect(result).to_have_text("Changed 2 works.")
        expect(result).to_be_focused()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert page.evaluate(_CUT_OFF) == []
        assert served.errors == []


_APPLY = "/api/v1/library/genres/apply"
# How long a settled press may take to reach the line: the live frame waits
# for the browser to connect again, and a busy machine slows both.
_SETTLE_MS = 15_000
# Counts each animation frame in which focus sits on the page body, from the
# first frame focus is anywhere else. A control that leaves and hands focus on
# within the same commit is never counted.
_WATCH_BODY = """() => {
  window.__bodyFrames = 0
  let started = false
  const tick = () => {
    const body = document.activeElement === document.body || !document.activeElement
    if (!body) started = true
    else if (started) window.__bodyFrames += 1
    requestAnimationFrame(tick)
  }
  requestAnimationFrame(tick)
}"""


def _body_frames(page: Page) -> int:
    return cast("int", page.evaluate("() => window.__bodyFrames"))


def _press(page: Page, button: Any, keyboard: bool) -> None:
    """Press a button by keyboard, or by mouse even when it is aria-disabled."""
    if keyboard:
        button.focus()
        page.keyboard.press("Enter")
    else:
        button.click(force=True)


_WAYS = [
    pytest.param(1440, False, id="1440-mouse"),
    pytest.param(390, True, id="390-keyboard"),
]


@pytest.mark.parametrize(("width", "keyboard"), _WAYS)
def test_a_press_being_sent_cannot_be_cancelled_or_escaped(
    browser: Browser, tmp_path: Path, width: int, keyboard: bool
) -> None:
    """While the request runs, Cancel is disabled and Escape does nothing, so
    the confirmation stays with its status until the answer arrives; focus
    never falls to the page body."""
    with _served(
        browser,
        tmp_path,
        width=width,
        works=_holding(2),
        url=_name_url,
        prepare=_answered,
        writes=True,
    ) as served:
        page = served.page
        held: list[Route] = []
        page.route(f"**{_APPLY}", lambda route: held.append(route))
        page.evaluate(_WATCH_BODY)
        _press(
            page,
            page.get_by_role("button", name="Apply to 2 works", exact=True),
            keyboard,
        )
        ask = page.get_by_role("group", name="Apply to 2 works")
        expect(ask).to_be_focused()
        _press(page, ask.get_by_role("button", name="Apply to 2 works"), keyboard)
        expect(ask.get_by_role("status")).to_have_text("Applying to 2 works…")
        cancel = ask.get_by_role("button", name="Cancel")
        expect(cancel).to_have_attribute("aria-disabled", "true")
        _press(page, cancel, keyboard)
        page.keyboard.press("Escape")
        page.wait_for_timeout(300)
        expect(ask).to_be_visible()
        expect(ask.get_by_role("status")).to_have_text("Applying to 2 works…")
        for label in ("Undo", "Change"):
            expect(
                page.get_by_role("button", name=label, exact=True)
            ).to_have_attribute("aria-disabled", "true")
        assert len(held) == 1
        held[0].fallback()
        result = _result(page)
        expect(result).to_be_focused()
        expect(ask).to_have_count(0)
        _settled(served)
        expect(result).to_have_text("Changed 2 works.", timeout=_SETTLE_MS)
        assert _body_frames(page) == 0
        assert served.errors == []


@pytest.mark.parametrize(("width", "keyboard"), _WAYS)
def test_a_press_that_got_no_answer_goes_on_under_its_own_key(
    browser: Browser, tmp_path: Path, width: int, keyboard: bool
) -> None:
    """The server applies the press but its answer is lost: the page says
    Mechanical Librarian did not answer, and Try again, and Cancel then Apply,
    each send the same request under the same key, which the server answers
    as the one application it already made."""
    with _served(
        browser,
        tmp_path,
        width=width,
        works=_holding(2),
        url=_name_url,
        prepare=_answered,
        writes=True,
    ) as served:
        page = served.page
        sent: list[tuple[str, str]] = []
        lose = [2]
        held: list[Route] = []

        def read(route: Route) -> None:
            # The lost answers did change the works, so reading them again
            # would take Apply away before Cancel and Apply are pressed (#3068).
            if sent and len(sent) < 3:
                held.append(route)
            else:
                route.fallback()

        def apply(route: Route) -> None:
            request = route.request
            sent.append(
                (request.headers.get("idempotency-key", ""), request.post_data or "")
            )
            if len(sent) == 3:
                while held:
                    held.pop().fallback()
            if lose[0]:
                lose[0] -= 1
                # Reaches the server; the answer never reaches the page.
                served.live.client.request(
                    request.method,
                    request.url.removeprefix(ORIGIN),
                    headers={
                        key: value
                        for key, value in request.headers.items()
                        if key.lower() not in {"host", "cookie", "content-length"}
                    },
                    content=request.post_data_buffer,
                )
                route.abort()
                return
            route.fallback()

        page.route("**/api/v1/library/genres**", read)
        page.route(f"**{_APPLY}", apply)
        page.evaluate(_WATCH_BODY)
        _press(
            page,
            page.get_by_role("button", name="Apply to 2 works", exact=True),
            keyboard,
        )
        ask = page.get_by_role("group", name="Apply to 2 works")
        press = ask.get_by_role("button", name="Apply to 2 works")
        _press(page, press, keyboard)
        alert = page.get_by_role("alert")
        expect(alert).to_have_text(
            "Mechanical Librarian did not answer. Try again to finish applying the"
            " answer for Weird West.Try again"
        )
        expect(press).to_be_focused()
        _press(page, alert.get_by_role("button", name="Try again"), keyboard)
        try_again = alert.get_by_role("button", name="Try again")
        for _ in range(100):
            if len(sent) == 2:
                break
            page.wait_for_timeout(50)
        expect(try_again).not_to_have_attribute("aria-disabled", "true")
        expect(alert).to_contain_text("did not answer")
        # Cancel keeps the press; the box's Apply asks, and sends it again.
        _press(page, ask.get_by_role("button", name="Cancel"), keyboard)
        expect(alert).to_contain_text("did not answer")
        _press(
            page,
            page.get_by_role("button", name="Apply to 2 works", exact=True),
            keyboard,
        )
        _press(page, ask.get_by_role("button", name="Apply to 2 works"), keyboard)
        result = _result(page)
        expect(result).to_be_focused()
        expect(alert).to_have_count(0)
        _settled(served)
        expect(result).to_have_text("Changed 2 works.", timeout=_SETTLE_MS)
        assert len(sent) == 3
        assert len(set(sent)) == 1
        applications = served.repository._connection.execute(
            "SELECT COUNT(*) FROM genre_answer_applications"
        ).fetchone()[0]
        assert applications == 1
        assert _body_frames(page) == 0
        # The two answers the test lost, and nothing else.
        assert served.errors == ["Failed to load resource: net::ERR_FAILED"] * 2


@pytest.mark.parametrize(("width", "keyboard"), _WAYS)
def test_the_result_line_keeps_its_place_and_focus_from_part_way_to_done(
    browser: Browser, tmp_path: Path, width: int, keyboard: bool
) -> None:
    """Part way, the line and its button sit in a box; once the button is
    pressed the button goes, the line stays the same element with focus, and
    focus is never on the page body."""
    with _served(
        browser,
        tmp_path,
        width=width,
        works=_holding(3),
        url=_name_url,
        prepare=_answered,
        writes=True,
    ) as served:
        page = served.page
        assert served.library is not None
        served.library.down = {"item-2"}
        _press(
            page,
            page.get_by_role("button", name="Apply to 3 works", exact=True),
            keyboard,
        )
        _press(
            page,
            page.get_by_role("group", name="Apply to 3 works").get_by_role(
                "button", name="Apply to 3 works"
            ),
            keyboard,
        )
        result = _result(page)
        expect(result).to_be_focused()
        _settled(served)
        expect(result).to_have_text(
            "Changed 2 of 3 works, then Audiobookshelf did not answer.",
            timeout=_SETTLE_MS,
        )
        result.evaluate("line => { line.dataset.same = 'yes' }")
        page.evaluate(_WATCH_BODY)
        retry = page.locator(".genres-apply").get_by_role(
            "button", name="Apply to 1 work", exact=True
        )
        served.library.down = set()
        _press(page, retry, keyboard)
        # The button goes once a read finds the write planned again, at the
        # latest with the worker's activity frame.
        _settled(served, changed=3)
        expect(retry).to_have_count(0)
        expect(result).to_be_focused()
        expect(result).to_have_text("Changed 3 works.", timeout=_SETTLE_MS)
        expect(result).to_have_attribute("data-same", "yes")
        expect(result).to_be_focused()
        assert _body_frames(page) == 0
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        assert served.errors == []


@pytest.mark.parametrize("width", [1440, 390])
def test_a_later_unknown_resumes_after_reload_and_back_without_bulk_reads(
    browser: Browser, tmp_path: Path, width: int
) -> None:
    shelves = tuple(f"Shelf {index:03d}" for index in range(105))
    with _served(browser, tmp_path, width=width, works=((shelves, None),)) as served:
        page = served.page
        reads: list[str] = []
        page.on(
            "request",
            lambda request: (
                reads.append(request.url) if "/genres/unknown?" in request.url else None
            ),
        )
        field = page.get_by_role("searchbox", name="Search genres and names")
        field.fill("Shelf 104")
        _row(page, "Names", "Shelf 104").click()
        expect(_heading(page, "Shelf 104")).to_be_visible()
        selected = page.url
        assert "q=" not in selected and "Shelf" not in selected
        page.reload()
        expect(_heading(page, "Shelf 104")).to_be_visible()
        # The filter is retained in the history entry, including on phones
        # where the list is behind the open detail.
        expect(page.locator('.genres-page input[type="search"]')).to_have_value(
            "Shelf 104"
        )
        page.get_by_role("link", name="Policy", exact=True).click()
        page.go_back()
        expect(_heading(page, "Shelf 104")).to_be_visible()
        expect(page.locator('.genres-page input[type="search"]')).to_have_value(
            "Shelf 104"
        )
        assert page.url == selected
        if width == 390:
            page.get_by_role("button", name="All genres", exact=True).click()
            expect(field).to_be_visible()
            expect(field).to_have_value("Shelf 104")
        assert reads and all(
            "name=" + name_token("Shelf 104") in read for read in reads
        )
        assert all("cursor=" not in read for read in reads)
        # A copied link has no filter but still opens exactly the named row.
        page.goto(_VIEW_URL + "&open=name:" + name_token("Shelf 103"))
        expect(_heading(page, "Shelf 103")).to_be_visible()
        page.goto(_VIEW_URL + "&open=name:" + name_token("Gone shelf"))
        expect(
            page.get_by_text("This name is no longer in this library’s unknown names.")
        ).to_be_visible()
        expect(page.get_by_role("button", name="Leave out", exact=True)).to_have_count(
            0
        )
        assert served.changes == []
