"""What the owner reads after an upgrade's regeneration, in the built shell
(#2039, T-B; ADR-0108).

Each server here serves a real store: the asked-again sentence, the upgrade
notice and the History kept-from line come from the real `regenerate-derived`
and the question check on each book's first new case; the failed-Resume line
and the Policy page's Retry come from the cheapest real store that reaches
them. Dates are read in en-GB and UTC, so the earlier answers' day, which is
not this year, reads with its year.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
import uvicorn
from argon2 import PasswordHasher
from playwright.sync_api import Page, Route, expect, sync_playwright
from scripts.verify_playwright_browser import verify_playwright_browser

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence import ledger_migrations, schema
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.ledger_migrations import (
    LedgerMigration,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.review_sessions import (
    SQLiteReviewSessionRepository,
)
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.owner_settings import OwnerSettingsOperations
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.interfaces.web.react_assets import ReactAssetLoader
from tests.browser.text_size import set_root_text
from tests.support import consent_upgrade
from tests.support.browser_session import _PASSWORD, _certificate, _login
from tests.support.confirmed_reset import _confirmed_start
from tests.support.ledger_chain import chain
from tests.support.ledger_fixture import FIXTURE
from tests.support.ledger_partition import regenerate
from tests.support.owner_answers_across_reset import (
    _A,
    _AFTER,
    _B,
    _B_AGAIN,
    _C,
    _CONFIGURED,
    _NOW,
    _answer_six_fields,
    _proposed_title,
    _store,
)
from tests.support.owner_field_record import request_resume
from tests.support.owner_field_writes import _regenerated
from tests.support.policy_activations import _draft
from tests.support.ports import ReservedPort
from tests.support.restore_point_days import _KEPT_UNTIL, _TAKEN
from tests.support.review_cases import _report as _policy_report
from tests.support.review_web_doubles import idle_preparation
from tests.support.seeded_review_server import _DEFAULT_SETTINGS_DOCUMENT, _owner_search
from tests.unit.review_app_fixture import create_transport_test_app

# 1_699_990_000 and the few seconds after it, in en-GB and UTC.
_EARLIER_DAY = "Tue, 14 Nov 2023"
_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"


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
def _served(
    root: Path,
    *,
    policy: bool = False,
    prepared: bool = False,
    database_name: str = "owner.sqlite",
    cover_considerations: object = None,
    repository: SQLiteMetadataReportRepository | None = None,
) -> Iterator[str]:
    """Serve the store at ``root/owner.sqlite`` (or ``database_name``) as
    `_server` serves its own, at the time after the regeneration, and yield
    the origin. With ``prepared``, an idle preparation lane reads the store's
    library, so the upgrade notice counts its answers not yet checked as the
    server does. ``cover_considerations`` projects the store's covers, over
    ``repository`` when given: the store is open once, as the product opens
    it, and the caller closes it."""
    database = root / database_name
    hash_path = root / "owner.hash"
    if not hash_path.exists():
        hash_path.write_text(PasswordHasher().hash(_PASSWORD), encoding="utf-8")
        hash_path.chmod(0o600)
    certificate, key = _certificate(root)
    given = repository
    if repository is None:
        repository = open_repository(database, cross_thread=True)
    connection = repository._connection
    if connection.execute("SELECT count(*) FROM owner_settings").fetchone() == (0,):
        with connection:
            connection.execute(
                "INSERT INTO owner_settings VALUES(1,?,?)",
                (
                    _DEFAULT_SETTINGS_DOCUMENT.revision,
                    _canonical_json(_DEFAULT_SETTINGS_DOCUMENT.model_dump()),
                ),
            )
            connection.executemany(
                "INSERT INTO owner_setting_secrets(field_id,value) VALUES(?,?)",
                [
                    (f"connection.{item.name}.key", f"synthetic-{item.name}-secret")
                    for item in _DEFAULT_SETTINGS_DOCUMENT.connections
                ],
            )
    activity = ContinuousGuardedApplication(
        repository,
        {},
        {},
        PersistedFieldEffectAuthority(repository),
        (("primary", "ebooks"),),
        lambda: _NOW,
        lambda *_: None,
        activity_only=True,
    )
    sessions = SQLiteReviewSessionRepository.open(root / "review-sessions.sqlite")
    port = ReservedPort()
    origin = f"https://127.0.0.1:{port.number}"
    app = create_transport_test_app(
        repository,
        ReviewWebConfiguration(
            tls_certificate_file=str(certificate),
            tls_private_key_file=str(key),
            canonical_origin=origin,
            owner_password_hash_file=str(hash_path),
        ),
        session_store=sessions,
        clock=lambda: _NOW,
        close_repository=given is None,
        owner_search=_owner_search(repository),
        policy_libraries=(("ebooks", None),) if policy else (),
        activity_projection=activity,
        review_preparation=idle_preparation("primary", "ebooks") if prepared else None,
        react_asset_loader=ReactAssetLoader(Path(os.environ["ML_REACT_ASSET_DIR"])),
        settings=OwnerSettingsOperations(repository.owner_settings_store()),
        cover_considerations=cover_considerations,
    )
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port.number,
            log_level="error",
            access_log=False,
            ssl_certfile=str(certificate),
            ssl_keyfile=str(key),
            proxy_headers=False,
            timeout_keep_alive=30,
        )
    )
    port.release()
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.01)
    if not server.started:
        raise RuntimeError("synthetic review server did not start")
    try:
        yield origin
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        if thread.is_alive():
            server.force_exit = True
            thread.join(timeout=5)
        sessions.close()


@contextmanager
def _page(width: int = 1440, scale: int = 1) -> Iterator[Page]:
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                ignore_https_errors=True,
                locale="en-GB",
                timezone_id="UTC",
                viewport={"width": width, "height": 900},
                device_scale_factor=scale,
            )
            yield context.new_page()
            context.close()
        finally:
            browser.close()


def _regenerated_library(root: Path) -> dict[str, str]:
    """Book A's kept ISBN is carried to its first new case; book B's accepted
    title meets other choices there and is asked again. Returns the books'
    new cases."""
    store = _store(root)
    store.publish(_A)
    store.decide("keep_current", destination="isbn")
    store.publish(_B)
    store.decide("accept", _proposed_title(store))
    store = _regenerated(store)
    store.ticks = _AFTER
    try:
        cases = {
            report.target.item: store.publish(report).review_case_id
            for report in (_A, _B_AGAIN)
        }
        notice = store.repository.regeneration_notice_store().read_regeneration_notice(
            frozenset({(_A.target.connection, _A.target.library)})
        )
        assert notice is not None
        assert (notice.kept, notice.asked_again, notice.not_yet_checked) == (1, 1, 0)
    finally:
        store.close()
    return cases


_ASKED_AGAIN = f"The choices changed since you chose “Birch Title” on {_EARLIER_DAY}."


@pytest.mark.parametrize("width", (1440, 390))
def test_an_answer_asked_again_says_why_under_the_question_and_in_attention(
    width: int,
) -> None:
    """V20: the case page says why under the title's question, and the
    Attention rail's row says the same sentence, with the earlier answer and
    its day."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cases = _regenerated_library(root)
        with _served(root) as origin, _page(width) as page:
            _login(page, origin)
            page.goto(
                f"{origin}/library?lens=all&preview={cases['item-b']}&field=title"
            )
            question = page.get_by_role(
                "heading", name="Which title should this work use?"
            )
            expect(question).to_be_visible()
            # The one line under the question.
            reason = page.locator(
                "header:has(h3.decision-question) p", has_text=_ASKED_AGAIN
            )
            expect(reason).to_have_count(1)
            expect(reason).to_have_text(_ASKED_AGAIN)
            disclosure = page.locator("dl.asked-again-explanation")
            summary = page.get_by_role("button", name="Why again?", exact=True)
            expect(summary).to_have_text("Why again?")
            expect(summary).to_have_attribute("aria-expanded", "false")
            page.wait_for_function(
                "() => document.getAnimations().every(animation => "
                "animation.playState !== 'running' || "
                "animation.effect?.getTiming().iterations === Infinity)"
            )
            summary.focus()
            button_position = summary.bounding_box()
            summary.press("Enter")
            assert summary.bounding_box() == button_position
            expect(summary).to_have_attribute("aria-expanded", "true")
            expect(reason.locator(".asked-again-short-reason")).to_be_hidden()
            expect(disclosure.locator("dt")).to_have_text(
                ["Earlier", "Now", "What now"]
            )
            expect(disclosure.locator("dd").nth(0)).to_have_text(
                f"You chose “Birch Title” on {_EARLIER_DAY}."
            )
            expect(disclosure.locator("dd").nth(1)).to_have_text(
                "The choices offered for this field changed."
            )
            expect(disclosure.locator("dd").nth(2)).to_have_text(
                "Keep the current title or choose another one."
            )
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), width
            summary.press("Space")
            expect(summary).to_have_attribute("aria-expanded", "false")
            expect(summary).to_be_focused()
            expect(reason.locator(".asked-again-short-reason")).to_be_visible()

            page.goto(f"{origin}/library?lens=all&attention=open")
            rail = page.get_by_label("Attention queue", exact=True)
            row = rail.locator("button.attention-queue-item", has_text=_ASKED_AGAIN)
            expect(row).to_have_count(1)
            expect(row).to_contain_text(f"Title · {_ASKED_AGAIN}")
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), width


_NOTICE = "1 of your answers is asked again after the upgrade. The other one was kept."
# The restore point the run kept, with the day the server deletes it (#2187),
# as Settings says it: on one line, in en-GB and UTC.
_RESTORE_LINE = (
    "A copy of the database from before the latest upgrade is kept until "
    f"{_KEPT_UNTIL.replace(' ', chr(0xA0))}. "
    "Delete it in Settings once you are satisfied."
)
# The Attention rail says only the first sentence, with Dismiss beside it.
_NOTICE_BRIEF = "1 of your answers is asked again after the upgrade."
_BESIDE_DISMISS = """(notice) => {
  const text = notice.querySelector('p').getBoundingClientRect()
  const button = notice.querySelector('button').getBoundingClientRect()
  return button.top < text.bottom && text.top < button.bottom
    && button.left >= text.right
}"""


def test_the_upgrade_notice_shows_on_activity_and_in_attention_until_dismissed() -> (
    None
):
    """V21: the notice is under the Activity heading and in the Attention
    rail; Dismiss in one place hides it in both, and it stays dismissed.
    Activity's notice says the day the restore point is deleted (#2187)."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        _regenerated_library(root)
        # The run's copy was taken 10 days ago, so the server deletes it in
        # 20; its list records the store's clock, which is earlier.
        (copy,) = (root / "regeneration-backup").glob("epoch-*.sqlite3")
        os.utime(copy, (_TAKEN, _TAKEN))
        with _served(root) as origin, _page() as page:
            _login(page, origin)
            page.goto(f"{origin}/activity#activity-library-progress")
            heading = page.get_by_role("heading", name="Activity", level=1)
            expect(heading).to_be_visible()
            notice = page.locator(".cm-upgrade-notice")
            expect(notice).to_have_count(1)
            expect(notice).to_contain_text(_NOTICE)
            restore = notice.locator("p", has_text="A copy of the database")
            expect(restore).to_have_count(1)
            assert restore.text_content() == _RESTORE_LINE
            # Directly under the heading's header.
            assert page.evaluate(
                """() => {
                  const notice = document.querySelector('.cm-upgrade-notice')
                  const heading = [...document.querySelectorAll('h1')]
                    .find(node => node.textContent.trim() === 'Activity')
                  return heading.getBoundingClientRect().bottom
                    <= notice.getBoundingClientRect().top
                }"""
            )

            page.goto(f"{origin}/library?lens=all&attention=open")
            rail = page.get_by_label("Attention queue", exact=True)
            in_rail = rail.locator(".cm-upgrade-notice")
            expect(in_rail.locator("p")).to_have_text(_NOTICE_BRIEF)
            assert in_rail.evaluate(_BESIDE_DISMISS)
            in_rail.get_by_role("button", name="Dismiss", exact=True).click()
            expect(in_rail).to_have_count(0)
            # Focus goes to the rail's heading, not to the page.
            expect(rail.get_by_role("heading", name="Attention")).to_be_focused()

            # In the same page, Activity no longer shows it either.
            page.get_by_role("navigation", name="Primary workspace").get_by_role(
                "link", name="Activity"
            ).click()
            expect(heading).to_be_visible()
            expect(page.locator(".cm-upgrade-notice")).to_have_count(0)
            # Read again from the server, with the page's session: the
            # dismissal stands. (The body of the page's own read after a
            # reload was not always still available to the test in CI.)
            page.reload()
            expect(heading).to_be_visible()
            expect(page.locator(".cm-upgrade-notice")).to_have_count(0)
            answer = page.request.get(f"{origin}/api/v1/upgrade-notice")
            assert answer.ok
            assert answer.json()["notice"] is None
        with closing(sqlite3.connect(root / "owner.sqlite")) as connection:
            assert connection.execute(
                "SELECT count(*) FROM regeneration_notice_dismissals"
            ).fetchone() == (1,)


@pytest.mark.parametrize("width", (1440, 390))
def test_an_idle_notice_with_answers_not_yet_checked_says_no_total(
    width: int,
) -> None:
    """Only book B is read again and nothing is preparing: one answer was
    kept, one is asked again and four are not yet checked. Activity says the
    two counts with no total; the rail says the same one sentence beside
    Dismiss, and Dismiss on Activity leaves focus on its heading."""
    sentence = "1 of your answers is asked again after the upgrade and 1 was kept."
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        store = _store(root)
        _answer_six_fields(store)
        store = _regenerated(store)
        store.ticks = _AFTER
        try:
            store.publish(_B_AGAIN)
            notice = (
                store.repository.regeneration_notice_store().read_regeneration_notice(
                    _CONFIGURED
                )
            )
            assert notice is not None
            assert (notice.kept, notice.asked_again, notice.not_yet_checked) == (
                1,
                1,
                4,
            )
        finally:
            store.close()
        with _served(root, prepared=True) as origin, _page(width) as page:
            _login(page, origin)
            page.goto(f"{origin}/library?lens=all&attention=open")
            rail = page.get_by_label("Attention queue", exact=True)
            in_rail = rail.locator(".cm-upgrade-notice")
            expect(in_rail.locator("p")).to_have_text(sentence)
            assert in_rail.evaluate(_BESIDE_DISMISS), width
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), width

            page.goto(f"{origin}/activity#activity-library-progress")
            heading = page.get_by_role("heading", name="Activity", level=1)
            expect(heading).to_be_visible()
            on_activity = page.locator(".cm-upgrade-notice")
            # The counts lead; the restore point the run kept follows (#2155).
            expect(on_activity.locator("p").first).to_have_text(sentence)
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), width
            on_activity.get_by_role("button", name="Dismiss", exact=True).click()
            expect(on_activity).to_have_count(0)
            expect(page.locator("header[data-route-focus]")).to_be_focused()


@pytest.mark.parametrize("width", (1440, 390))
def test_the_notice_names_a_field_the_upgrade_allowed_on_activity_and_in_the_rail(
    width: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upgrade from a format that did not write `explicit` carries the
    library's write permission and allows it (#2184). With no answers to
    count, Activity says the sentence that names it, before the restore
    point's, and the rail says it alone, beside Dismiss, with no sideways
    scroll."""
    sentence = (
        "Mechanical Librarian now also writes the explicit content in each "
        "library with write permission."
    )
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "owner.sqlite"
        open_repository(path).close()
        consent_upgrade.earlier_consents(path, monkeypatch)
        consent_upgrade.from_the_earlier_format(monkeypatch)
        regenerate(path)
        with _served(root) as origin, _page(width) as page:
            _login(page, origin)
            page.goto(f"{origin}/activity#activity-library-progress")
            expect(
                page.get_by_role("heading", name="Activity", level=1)
            ).to_be_visible()
            on_activity = page.locator(".cm-upgrade-notice")
            # Its paragraph goes on to the restore point the run kept.
            expect(on_activity.locator("p")).to_contain_text(sentence)
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), width

            page.goto(f"{origin}/library?lens=all&attention=open")
            rail = page.get_by_label("Attention queue", exact=True)
            in_rail = rail.locator(".cm-upgrade-notice")
            expect(in_rail.locator("p")).to_have_text(sentence)
            assert in_rail.evaluate(_BESIDE_DISMISS), width
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), width


# The rail notice's sentence, measured: its width, the room the notice has
# for it, the root text size, its line count, and whether Dismiss sits
# beside it or under it.
_BRIEF_LAYOUT = """(notice) => {
  const text = notice.querySelector('p')
  const box = text.getBoundingClientRect()
  const button = notice.querySelector('button').getBoundingClientRect()
  const style = getComputedStyle(notice)
  return {
    width: box.width,
    room: notice.clientWidth - parseFloat(style.paddingLeft)
      - parseFloat(style.paddingRight),
    rem: parseFloat(getComputedStyle(document.documentElement).fontSize),
    lines: Math.round(box.height / parseFloat(getComputedStyle(text).lineHeight)),
    beside: button.top < box.bottom && button.left >= box.right,
    under: button.top >= box.bottom,
  }
}"""


@pytest.mark.parametrize(("width", "size"), ((320, "200%"), (1440, "150%")))
def test_the_rail_notice_reads_whole_at_enlarged_text(
    width: int, size: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At enlarged text the rail's notice keeps a readable column: Dismiss
    wraps under the sentence rather than squeezing it to a few letters a
    line, and the sentence stays a short paragraph."""
    sentence = (
        "Mechanical Librarian now also writes the explicit content in each "
        "library with write permission."
    )
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "owner.sqlite"
        open_repository(path).close()
        consent_upgrade.earlier_consents(path, monkeypatch)
        consent_upgrade.from_the_earlier_format(monkeypatch)
        regenerate(path)
        with _served(root) as origin, _page(width) as page:
            _login(page, origin)
            page.goto(f"{origin}/library?lens=all&attention=open")
            in_rail = page.get_by_label("Attention queue", exact=True).locator(
                ".cm-upgrade-notice"
            )
            expect(in_rail.locator("p")).to_have_text(sentence)
            set_root_text(page, size)
            layout = in_rail.evaluate(_BRIEF_LAYOUT)
            assert layout["width"] >= min(10 * layout["rem"], layout["room"] - 1), (
                layout
            )
            assert layout["beside"] or layout["under"], layout
            assert layout["lines"] <= 12, layout
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), width


def _with_set_aside(
    page: Page, cases: dict[str, str], works: int, *, first_title: str | None = None
) -> None:
    """Answer the real notice with ``works`` Resume requests set aside, as a
    run that closed them would list them (#2155). The first and the sixth
    are books with a real case, asked again on their title; the others
    have not been read again. The rest of the notice is the server's."""

    def listed(index: int) -> dict[str, object]:
        case = {0: cases["item-b"], 5: cases["item-a"]}.get(index)
        return {
            "kind": "resume_closed",
            "connection": _A.target.connection,
            "library": _A.target.library,
            "item_id": f"set-aside-{index}",
            "destination": "title",
            "title": (
                first_title
                if index == 0 and first_title is not None
                else f"Set aside work {index + 1}"
            ),
            "review_case_id": case,
        }

    def answer(route: Route) -> None:
        response = route.fetch()
        body = response.json()
        body["notice"] |= {
            "set_aside": [listed(index) for index in range(works)],
            "set_aside_total": works,
        }
        route.fulfill(response=response, json=body)

    page.route("**/api/v1/upgrade-notice", answer)


def test_activity_lists_what_was_set_aside_and_each_work_opens_its_field() -> None:
    """Activity lists the works a run set aside, five until Show all, which
    moves focus to the first work it revealed; a work's title opens the
    field asked again in Library, as Attention does (#2155)."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cases = _regenerated_library(root)
        with _served(root) as origin, _page() as page:
            _login(page, origin)
            _with_set_aside(page, cases, 7)
            page.goto(f"{origin}/activity#activity-library-progress")
            notice = page.locator(".cm-upgrade-notice")
            expect(notice).to_contain_text(
                "The upgrade set aside 7 things you had started. Each is listed below."
            )
            items = notice.locator("li")
            expect(items).to_have_count(5)
            expect(items.first).to_have_text("Set aside work 1, Title")
            # A work not read again since is not a link.
            expect(notice.get_by_role("link", name="Set aside work 2")).to_have_count(0)
            notice.get_by_role("button", name="Show all 7", exact=True).click()
            expect(items).to_have_count(7)
            sixth = notice.get_by_role(
                "link", name="Set aside work 6, Title", exact=True
            )
            expect(sixth).to_be_focused()
            # The next Tab stays in the notice, after the revealed works.
            page.keyboard.press("Tab")
            assert notice.evaluate(
                """(notice) => notice.contains(document.activeElement)
                  && !document.activeElement.closest('li')"""
            )
            assert page.evaluate(_NO_SIDEWAYS_SCROLL)

            notice.get_by_role(
                "link", name="Set aside work 1, Title", exact=True
            ).click()
            expect(page).to_have_url(
                re.compile(
                    rf"/library\?(?=.*preview={cases['item-b']})(?=.*field=title)"
                )
            )
            expect(
                page.get_by_role("heading", name="Which title should this work use?")
            ).to_be_visible()


# Each linked work in the set-aside list is a 44px target, inside the notice,
# and no two overlap; each link is its whole row, the field included; and the
# rows after the first (the long title) are one height, linked or not.
_LINK_TARGETS = """(notice) => {
  const box = notice.getBoundingClientRect()
  const rows = [...notice.querySelectorAll('li')]
  const whole = rows.filter(li => li.querySelector('a'))
    .every(li => li.querySelector('a').textContent === li.textContent
      && li.textContent.endsWith(', Title'))
  const rowHeights = rows.slice(1).map(li => Math.round(li.getBoundingClientRect().height))
  const links = [...notice.querySelectorAll('li a')].map(a => a.getBoundingClientRect())
  const small = links.filter(r => r.width < 44 || r.height < 44)
  const outside = links.filter(r => r.left < box.left - 1 || r.right > box.right + 1)
  const overlapping = links.slice(1).filter((r, i) =>
    r.top < links[i].bottom - 0.5 && links[i].top < r.bottom - 0.5
    && r.left < links[i].right && links[i].left < r.right)
  return {links: links.length, small: small.length, outside: outside.length,
    overlapping: overlapping.length, heights: links.map(r => Math.round(r.height)),
    whole, rowHeights, evenRows: new Set(rowHeights).size === 1}
}"""

_LONG_TITLE = (
    "The Remarkably Long and Winding Chronicle of a Lighthouse Keeper Who"
    " Catalogued Every Ship That Passed"
)


@pytest.mark.parametrize(
    ("width", "text"),
    ((1440, ""), (390, ""), (320, ""), (390, "200%"), (320, "200%")),
    ids=["1440", "390", "320", "390_text_200", "320_text_200"],
)
def test_each_set_aside_work_is_a_44px_target_and_long_titles_wrap(
    width: int, text: str
) -> None:
    """Activity's linked works are 44px targets that never overlap, each the
    whole row with its field, and rows are evenly spaced, linked or not; a
    long title wraps inside its link, field included, rather than widening
    the page (#2155)."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cases = _regenerated_library(root)
        with _served(root) as origin, _page(width) as page:
            _login(page, origin)
            _with_set_aside(page, cases, 7, first_title=_LONG_TITLE)
            page.goto(f"{origin}/activity#activity-library-progress")
            notice = page.locator(".cm-upgrade-notice")
            notice.get_by_role("button", name="Show all 7", exact=True).click()
            expect(notice.locator("li")).to_have_count(7)
            if text:
                set_root_text(page, text)
            measured = notice.evaluate(_LINK_TARGETS)
            assert measured["links"] == 2, measured
            assert measured["whole"], (width, text, measured)
            assert measured["evenRows"], (width, text, measured)
            assert (
                measured["small"],
                measured["outside"],
                measured["overlapping"],
            ) == (
                0,
                0,
                0,
            ), (width, text, measured)
            long_link = notice.get_by_role(
                "link", name=f"{_LONG_TITLE}, Title", exact=True
            )
            line = long_link.evaluate(
                "a => parseFloat(getComputedStyle(a).lineHeight)"
                " || parseFloat(getComputedStyle(a).fontSize) * 1.2"
            )
            if width < 1440 or text:
                # The long title wraps inside its link.
                assert long_link.bounding_box()["height"] > 1.5 * line, (width, text)
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), (width, text)


# Where Dismiss sits against the brief's sentence: beside it on the same
# line, below it, or neither (overlapping it or outside the notice).
_DISMISS_PLACE = """(notice) => {
  const box = notice.getBoundingClientRect()
  const text = notice.querySelector('p').getBoundingClientRect()
  const button = notice.querySelector('button').getBoundingClientRect()
  if (button.left < box.left - 1 || button.right > box.right + 1) return 'outside'
  if (button.top < text.bottom && text.top < button.bottom
      && button.left >= text.right) return 'beside'
  if (button.top >= text.bottom) return 'below'
  return 'overlapping'
}"""

# The brief's sentence keeps a readable width, never a column of single
# letters: at least 5rem, or most of the notice where that is narrower, with
# the notice inside the rail.
_BRIEF_READS_WHOLE = """(notice) => {
  const rail = notice.closest('[aria-label="Attention queue"]').getBoundingClientRect()
  const box = notice.getBoundingClientRect()
  const text = notice.querySelector('p').getBoundingClientRect()
  const rem = parseFloat(getComputedStyle(document.documentElement).fontSize)
  return text.width >= Math.min(5 * rem, box.width * 0.8)
    && box.left >= rail.left - 1 && box.right <= rail.right + 1
}"""


@pytest.mark.parametrize(
    ("width", "text"),
    ((1440, ""), (390, ""), (390, "200%"), (320, "200%")),
    ids=["1440", "390", "390_text_200", "320_text_200"],
)
def test_the_brief_reads_whole_in_the_rail_in_both_themes(
    width: int, text: str
) -> None:
    """The Attention brief stays one sentence inside the rail at every width,
    light and dark, with Dismiss beside it; with 200% text at 390 and 320
    pixels Dismiss wraps below the sentence instead of squeezing it to a
    column (#2155)."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cases = _regenerated_library(root)
        with _served(root) as origin, _page(width) as page:
            _login(page, origin)
            _with_set_aside(page, cases, 7)
            page.goto(f"{origin}/library?lens=all&attention=open")
            rail = page.get_by_label("Attention queue", exact=True)
            brief = rail.locator(".cm-upgrade-notice")
            expect(brief.locator("p")).to_have_count(1)
            expect(brief.locator("p")).to_have_text(
                "The upgrade set aside 7 things you had started. Activity lists them."
            )
            if text:
                set_root_text(page, text)
            light = page.evaluate(
                "() => getComputedStyle(document.body).backgroundColor"
            )
            for scheme in ("light", "dark"):
                if scheme == "dark":
                    page.emulate_media(color_scheme="dark")
                    # The page is drawn in the night colours.
                    page.wait_for_function(
                        "light => getComputedStyle(document.body).backgroundColor"
                        " !== light",
                        arg=light,
                        timeout=5_000,
                    )
                assert brief.evaluate(_BRIEF_READS_WHOLE), (width, text, scheme)
                assert brief.evaluate(_DISMISS_PLACE) == (
                    "below" if text else "beside"
                ), (width, text, scheme)
                assert page.evaluate(_NO_SIDEWAYS_SCROLL), (width, text, scheme)


def test_a_carried_answer_says_in_history_which_choice_it_kept() -> None:
    """V25: the carried ISBN's History item names the day of the choice it
    kept."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cases = _regenerated_library(root)
        with _served(root) as origin, _page() as page:
            _login(page, origin)
            page.goto(f"{origin}/review/{cases['item-a']}?subview=history")
            line = page.get_by_text(
                f"Kept from your choice on {_EARLIER_DAY}, because the same choices "
                "were offered.",
                exact=True,
            )
            expect(line).to_have_count(1)
            expect(line).to_be_visible()
            entry = page.locator("article.diagnostic-entry", has=line)
            expect(entry).to_contain_text("ISBN")
            expect(entry).to_contain_text("You kept the current value.")


_RESUME_FAILED = (
    "Resume automatic handling did not finish. The new check ended with failures."
)


def test_a_failed_resume_is_said_outside_the_resume_offer() -> None:
    """V22: a Resume that failed, read in Preview where Resume is not
    offered, says so once as a status line, with no Resume control."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        store = _store(root)
        try:
            case = store.publish(_C).review_case_id
            store.decide("keep_current")
            request = request_resume(store.repository, case, "title", store.clock())
            assert request is not None
            (scan,) = store.repository._connection.execute(
                "SELECT scan_id FROM owner_field_events WHERE event_id=?", (request,)
            ).fetchone()
            assert store.repository._fail_open_resumes_for_scan(scan, store.clock())
            store.repository._connection.commit()
            assert (
                store.repository.enter_shadow_preview(store.clock(), ("ebooks",))
                == "preview"
            )
            # Leaving Automatic takes the case out of the lineage until the
            # book is read again, which admits the same case.
            assert store.publish(_C).review_case_id == case
            field = next(
                value
                for value in InspectCurrentReviewCase(store.repository).run(case)[
                    "fields"
                ]
                if value["destination"] == "title"
            )
            assert (field["manual_hold"], field["resume_failed"]) == (False, True)
        finally:
            store.close()
        with _served(root) as origin, _page() as page:
            _login(page, origin)
            page.goto(f"{origin}/library?lens=all&preview={case}&field=title")
            page.locator(".workspace-detail").wait_for()
            line = page.get_by_role("status").filter(has_text=_RESUME_FAILED)
            expect(line).to_have_count(1)
            expect(line).to_have_text(_RESUME_FAILED)
            expect(page.locator(".automatic-handling-panel")).to_have_count(0)
            expect(
                page.get_by_role("button", name="Resume automatic handling")
            ).to_have_count(0)


def _policy_store(root: Path) -> None:
    """One policy activation whose one work failed, as
    tests/support/policy_activations.py makes it."""
    repository = open_repository(root / "owner.sqlite", create=True)
    try:
        report = _policy_report()
        repository.publish(report, lambda: True)
        old = evaluate_report(report)
        repository.publish_proposal(old)
        repository.admit_review_case(old)
        draft = _draft()
        repository.create_metadata_policy_draft(draft.canonical_json)
        resolved = resolve_policy(draft, report.target.library)
        transition = repository.activate_metadata_policy(
            draft.policy_id,
            MetadataPolicyProfile.builtin().policy_id,
            ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
            40,
            expected_active_generation=1,
        )
        assert transition is not None
        assert (transition.failed, transition.items_present) == (1, True)
    finally:
        repository.close()


def test_policy_hides_retry_failed_works_once_no_failed_work_is_left() -> None:
    """V-list 7.2: the failed count stays after a regeneration, but its
    per-work rows are gone, so Retry failed works is offered before and not
    after."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        _policy_store(root)

        def read(expect_retry: bool) -> None:
            with _served(root, policy=True) as origin, _page() as page:
                _login(page, origin)
                page.goto(f"{origin}/policy?section=identity")
                expect(
                    page.get_by_role(
                        "heading", name="Activation completed with failures"
                    )
                ).to_be_visible()
                retry = page.get_by_role("button", name="Retry failed works")
                if expect_retry:
                    expect(retry).to_be_visible()
                else:
                    expect(retry).to_have_count(0)

        read(expect_retry=True)
        regenerate(root / "owner.sqlite")
        read(expect_retry=False)


# --- A cover choice after an upgrade (#2154) -------------------------------------

# The cover harness chooses at 11 seconds, in en-GB and UTC.
_COVER_DAY = "Thu, 1 Jan 1970"
_COVER_ASKED = f"The cover choices changed since you chose one on {_COVER_DAY}."
_COVER_KEPT = (
    f"Kept from your choice on {_COVER_DAY}, because the same cover was offered again."
)
_COVER_QUESTION = "Which cover should this work use?"
_COVER_PICTURE = f"The cover you chose on {_COVER_DAY}"
# The first cover card's top, below the question's reason line. The line
# itself is measured from its bottom, because its words wrap by their length
# alone: a held cover's short reason takes one line where the asked sentence
# takes two at a phone's width (#2326).
_FIRST_CARD_OFFSET = """() => {
  const reason = document.querySelector('header:has(h3.decision-question) p')
  const card = document.querySelector('.library-cover-card')
  return card.getBoundingClientRect().top - reason.getBoundingClientRect().bottom
}"""
# Whether the earlier choice's picture sits within the reason line's first
# line, beside the sentence's first word and no taller than the line, rather
# than as a block of its own.
_PICTURE_ON_ITS_LINE = """(picture) => {
  const reason = picture.closest('p')
  const line = parseFloat(getComputedStyle(reason).lineHeight)
  const walker = document.createTreeWalker(reason, NodeFilter.SHOW_TEXT)
  let text = walker.nextNode()
  while (text && !text.data.trim()) text = walker.nextNode()
  const range = document.createRange()
  const start = text.data.search(/\\S/)
  range.setStart(text, start)
  range.setEnd(text, start + 1)
  const word = range.getBoundingClientRect()
  const box = picture.getBoundingClientRect()
  const middle = (word.top + word.bottom) / 2
  return box.height <= line + 1 && box.top <= middle && middle <= box.bottom
}"""


def _asked_cover(page: Page, screen: str) -> float:
    """The cover question's header holds its one reason line; the first
    cover card's offset below it. With `ML_SCREENSHOT_DIR` set, the field is
    saved there as `screen`.png for the owner (#2154, Q2 B)."""
    expect(page.get_by_role("heading", name=_COVER_QUESTION)).to_be_visible()
    expect(page.locator("header:has(h3.decision-question) p")).to_have_count(1)
    expect(page.locator(".library-cover-card").first).to_be_visible()
    screens = os.environ.get("ML_SCREENSHOT_DIR")
    if screens:
        page.locator("article.decision-canvas").screenshot(
            path=str(Path(screens) / f"{screen}.png")
        )
    return float(page.evaluate(_FIRST_CARD_OFFSET))


def _cover_offset(
    root: Path,
    repository: SQLiteMetadataReportRepository,
    service: object,
    case_id: str,
    width: int,
) -> float:
    """The first cover card's offset below the question's reason line on the case page."""
    with (
        _served(
            root,
            database_name="reports.sqlite",
            cover_considerations=service,
            repository=repository,
        ) as origin,
        _page(width, scale=2) as page,
    ):
        _login(page, origin)
        page.goto(f"{origin}/library?lens=all&preview={case_id}&field=cover")
        return _asked_cover(page, f"waiting-{width}")


@pytest.mark.parametrize("width", (1440, 390))
def test_a_cover_asked_again_says_its_day_and_keeps_the_choices_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    """C6 and C9: the owner's cover choice, gone after the upgrade, is asked
    again with its day under the question and in Attention, and the cover
    cards sit no lower than on a cover waiting for its first answer: the
    reason is the question's one line, not another block."""
    import dataclasses

    from mechanical_librarian.domain import cover_qualification_policy
    from tests.support import carried_cover_choices as covers
    from tests.support import cover_rule_changes
    from tests.support.audiobook_covers import SYNTHETIC_MEASURED_RECORD
    from tests.support.cover_producers import incumbent_identity

    # The baseline waits for the owner's first answer under the same switching
    # policy: a current cover whose sources name another book is held, so the
    # field asks the question with one reason line, and nobody chose before.
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    baseline_root = tmp_path / "baseline"
    baseline_root.mkdir(mode=0o700)
    with incumbent_identity("conflict", ("edition_work_contradiction",)):
        with cover_rule_changes._prepared(
            baseline_root, duplicate_size=(1200, 1800)
        ) as prepared:
            cover_rule_changes._service(prepared)
            case_id = prepared.review_case_id
            prepared.repository.close()
        reopened = open_repository(baseline_root / "reports.sqlite", cross_thread=True)
        try:
            service = cover_rule_changes._service(
                dataclasses.replace(prepared, repository=reopened)
            )
            baseline = _cover_offset(baseline_root, reopened, service, case_id, width)
        finally:
            reopened.close()

    asked_root = tmp_path / "asked"
    asked_root.mkdir(mode=0o700)
    with covers._upgraded(
        asked_root, monkeypatch, retire_pending=False, gone=True
    ) as upgraded:
        later = upgraded.later.review_case_id
        with (
            _served(
                asked_root,
                database_name="reports.sqlite",
                cover_considerations=upgraded.service,
                repository=upgraded.later.repository,
            ) as origin,
            _page(width, scale=2) as page,
        ):
            _login(page, origin)
            page.goto(f"{origin}/library?lens=all&preview={later}&field=cover")
            reason = page.locator("header:has(h3.decision-question) p")
            # Q2 B: the earlier choice's picture, loaded, on the reason line.
            picture = reason.get_by_role("img", name=_COVER_PICTURE, exact=True)
            expect(picture).to_have_count(1)
            page.wait_for_function(
                "(image) => image.complete && image.naturalWidth > 0",
                arg=picture.element_handle(),
            )
            offset = _asked_cover(page, f"asked-{width}")
            expect(reason).to_have_text(_COVER_ASKED)
            # The asked sentence and its picture add nothing between the
            # reason line and the cards that a waiting cover's own reason line
            # does not, at either width, and the picture keeps to its line.
            print(f"cover offsets at {width}: asked {offset}, waiting {baseline}")
            assert offset <= baseline + 1, (offset, baseline)
            assert page.evaluate(_PICTURE_ON_ITS_LINE, picture.element_handle())
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), width
            # No internal name reaches the owner.
            assert "cover_" not in reason.inner_text()

            page.goto(f"{origin}/library?lens=all&attention=open")
            rail = page.get_by_label("Attention queue", exact=True)
            row = rail.locator("button.attention-queue-item", has_text=_COVER_ASKED)
            expect(row).to_have_count(1)
            expect(row).to_contain_text(f"Cover · {_COVER_ASKED}")
            # The picture is the work page's only: Attention keeps its line.
            expect(row.get_by_role("img")).to_have_count(0)
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), width


def test_a_kept_cover_says_in_history_which_choice_it_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C10: the carried cover's History item names the day of the choice it
    kept."""
    root = tmp_path / "kept"
    root.mkdir(mode=0o700)
    from tests.support import carried_cover_choices as covers

    with covers._upgraded(root, monkeypatch, retire_pending=False) as upgraded:
        later = upgraded.later.review_case_id
        with (
            _served(
                root,
                database_name="reports.sqlite",
                cover_considerations=upgraded.service,
                repository=upgraded.later.repository,
            ) as origin,
            _page() as page,
        ):
            _login(page, origin)
            page.goto(f"{origin}/review/{later}?subview=history")
            line = page.get_by_text(_COVER_KEPT, exact=True)
            expect(line).to_have_count(1)
            expect(line).to_be_visible()
            entry = page.locator("article.diagnostic-entry", has=line)
            expect(entry).to_contain_text("Cover")
            # A cover's values are internal ids, so the entry shows none (#2177).
            expect(entry).not_to_contain_text("cover_")
            expect(entry.locator(".diagnostic-value")).to_have_count(0)
            # The owner's Cover entry names no picture; the carried choice's
            # comparison entry shows the cover it chose, loaded (#2276).
            expect(entry.get_by_role("img")).to_have_count(0)
            chosen = page.locator(
                "article.diagnostic-entry",
                has=page.get_by_role("heading", name="Cover chosen", exact=True),
            )
            expect(chosen).to_have_count(1)
            picture = chosen.get_by_role("img", name="The cover you chose", exact=True)
            expect(picture).to_have_count(1)
            expect(chosen.get_by_role("img")).to_have_count(1)
            page.wait_for_function(
                "(image) => image.complete && image.naturalWidth > 0",
                arg=picture.element_handle(),
            )
            for width in (1440, 390, 320):
                page.set_viewport_size({"width": width, "height": 900})
                assert page.evaluate(_NO_SIDEWAYS_SCROLL), width
                # The picture sits at the entry's start, its text beside it.
                frame = picture.bounding_box()
                text = chosen.get_by_role("heading", name="Cover chosen").bounding_box()
                assert frame is not None and text is not None
                assert frame["x"] + frame["width"] <= text["x"], width


_RESET_WORDS = ("the test shelf and its labels", "notes you made on test items")


@pytest.mark.parametrize("width", (1440, 390))
def test_the_notice_lists_what_a_confirmed_reset_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    """#2156: after the owner confirmed a start whose ledger migration reset
    two test tables, Activity lists the step's words under "The upgrade
    reset:", first, and the Attention rail counts them in one sentence
    beside Dismiss, with no sideways scroll."""
    root = tmp_path / "reset"
    root.mkdir(mode=0o700)
    database = root / "application.sqlite3"
    database.write_bytes(FIXTURE.read_bytes())
    database.chmod(0o600)
    current = schema.LEDGER_FORMAT_VERSION
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        LedgerMigration(
            current,
            lambda _connection: None,
            resets=("cover_taste_profile_versions", "cover_taste_builds"),
            reset_words=_RESET_WORDS,
        ),
        current=current + 1,
    )
    _confirmed_start(database, _NOW - 60)
    with (
        _served(root, database_name=database.name) as origin,
        _page(width) as page,
    ):
        _login(page, origin)
        page.goto(f"{origin}/activity#activity-library-progress")
        notice = page.locator(".cm-upgrade-notice")
        expect(notice).to_have_count(1)
        listed = notice.locator(".cm-upgrade-notice-reset")
        expect(listed.locator("p")).to_have_text("The upgrade reset:")
        expect(listed.locator("li")).to_have_text(list(_RESET_WORDS))
        assert notice.evaluate(
            "(notice) => notice.querySelector('div > *') === "
            "notice.querySelector('.cm-upgrade-notice-reset')"
        )
        for size in ("", "200%"):
            set_root_text(page, size)
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), (width, size)
        set_root_text(page, "")

        page.goto(f"{origin}/library?lens=all&attention=open")
        rail = page.get_by_label("Attention queue", exact=True)
        in_rail = rail.locator(".cm-upgrade-notice")
        expect(in_rail.locator("p")).to_have_text(
            "The upgrade reset 2 things. Activity lists them."
        )
        expect(in_rail.locator("li")).to_have_count(0)
        assert in_rail.evaluate(_BESIDE_DISMISS), width
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), width
