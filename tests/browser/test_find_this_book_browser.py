"""Find this book, in the exact built shell (#1477 increment 2).

The selected work's header offers Find this book on a work with a case and
on a Not matched work, and nothing on a Could not finish work. The dialog
searches one source, shows its cards (with the results it could not show and
whether there are more), confirms a record with what contradicts it, and
links the work with one request that carries an Idempotency-Key. The link's
pill opens the link view, where Change searches again and Withdraw asks
first. While no preparation has read the link, the open case shows its current
value and one waiting line, and its new options come in place (#2219). More
holds History. The header's entry comes with the Library row, so
it is there in the header's first frame and the link view is read only to
open the dialog. Find this book and its pill keep the field tabs where they
were, and every state reads whole at 320 pixels with 200% text in both themes.

The served shell and cohort are `_serve_cohort`'s; the owner-link reads and
writes are answered here on top, in the wire shapes the server sends.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from playwright.sync_api import Browser, Locator, Page, Route, expect, sync_playwright

from mechanical_librarian.application.review_web import (
    OWNER_LINK_VIEW_SCHEMA,
    REVIEW_REPORT_DETAIL_SCHEMA,
)
from tests.browser.cohort_page import serve_cohort as _serve_cohort
from tests.browser.fidelity_cohort import rich_payload, synthetic_preview
from tests.browser.text_size import set_root_text

_ORIGIN = "https://react-platform.invalid"
_CASE_URL = f"{_ORIGIN}/library?lens=all&preview=case-1"
_CASE = "/api/v1/review-cases/case-1"
_ROW = "owner_link_" + "a" * 64
_NO_SIDEWAYS_SCROLL = "() => document.documentElement.scrollWidth <= window.innerWidth"
_KEY = re.compile(r"^[\x21-\x7e]{16,128}$")
_PROPOSED = "The Clockmaker's Cartography"
# The case, and the title it proposes, once a preparation has read the link.
_PREPARED_CASE = "review_case_" + "c" * 64
_PREPARED = "Dune"

# The cohort's Not matched work (Plato) and its Could not finish work
# (Catalogue-only work), each opened through its report.
_NOT_MATCHED = {
    "work_id": f"library_work_{19:064d}",
    "item": "synthetic-item-19",
    "library": "Google Books catalogue",
    "title": "Plato",
    "lens": "not_matched",
}
_COULD_NOT_FINISH = {
    "work_id": f"library_work_{6:064d}",
    "item": "synthetic-item-6",
    "library": "Household ebooks",
    "title": "Catalogue-only work",
    "lens": "preparation_failed",
}

_SOURCES = [
    {"lanes": ["title_authors", "isbn"], "marketplaces": None, "provider": "hardcover"},
    {
        "lanes": ["title_authors", "isbn"],
        "marketplaces": None,
        "provider": "open_library",
    },
    {
        "lanes": ["title_authors", "asin"],
        "marketplaces": ["us", "uk", "de"],
        "provider": "audible_catalog",
    },
]


def _current(**overrides: Any) -> dict[str, Any]:
    return {
        "creators": ["Frank Herbert"],
        "identifier": None,
        "link_row_id": _ROW,
        "paused": False,
        "provider": "hardcover",
        "reason": None,
        "retry_at": None,
        "scope": "work",
        "source": "search",
        "state": "linked",
        "title": "Dune",
    } | overrides


def _view(
    link: dict[str, Any] | None = None, *, offered: bool = True
) -> dict[str, Any]:
    return {
        "link": link,
        "offered": offered,
        "prefill": {
            "asin": None,
            "authors": ["Frank Herbert"],
            "isbn": None,
            "title": "Dune",
        },
        "schema_version": OWNER_LINK_VIEW_SCHEMA,
        "sources": _SOURCES if offered else [],
    }


def _card(position: int, **overrides: Any) -> dict[str, Any]:
    return {
        "asin": None,
        "choosable": True,
        "contradictions": [],
        "creators": ["Frank Herbert"],
        "isbn": "9780441172719",
        "language": "en",
        "narrators": [],
        "position": position,
        "preview": True,
        "publisher": "Ace",
        "runtime_seconds": None,
        "scopes": ["work", "edition"],
        "subtitle": None,
        "title": "Dune",
        "withheld": [],
        "year": 1990,
    } | overrides


def _search(cards: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    return {
        "cards": cards,
        "dropped": 0,
        "lane": "title_authors",
        "marketplace": None,
        "more": False,
        "provider": "hardcover",
        "schema_version": "owner-search-v1",
        "search_id": "search-1",
    } | overrides


_RESULTS = _search(
    [
        _card(0),
        _card(1, title="Dune Messiah", year=1969, isbn="9780441172696", preview=False),
        _card(
            2,
            title="Dune: Deluxe Edition",
            publisher="Penguin Galaxy",
            year=2016,
            isbn=None,
            scopes=["work"],
            withheld=[{"scope": "edition", "reason": "no_isbn"}],
        ),
        _card(
            3,
            title="The Dune Encyclopedia",
            creators=["Willis E. McNelly"],
            choosable=False,
            scopes=[],
            year=1984,
            isbn=None,
            contradictions=[
                {
                    "code": "compilation",
                    "identifier": None,
                    "language": None,
                    "record": None,
                    "work": None,
                }
            ],
        ),
    ],
    dropped=2,
    more=True,
)
_CONFIRM = _search(
    [
        _card(
            0,
            title="Der Wüstenplanet",
            language="de",
            publisher="Heyne",
            isbn="9783453317178",
            scopes=["work"],
            withheld=[{"scope": "edition", "reason": "format_print"}],
            contradictions=[
                {
                    "code": "identifier",
                    "identifier": "isbn",
                    "language": None,
                    "record": "9783453317178",
                    "work": "9780441172719",
                },
                {
                    "code": "language",
                    "identifier": None,
                    "language": "de",
                    "record": None,
                    "work": None,
                },
            ],
        )
    ]
)


def _refusal(code: str, **extra: Any) -> dict[str, Any]:
    return {"error": {"code": code, **extra}, "schema_version": "review-error-v1"}


def _report_url(work: dict[str, str]) -> str:
    query = urlencode(
        {"connection": "synthetic", "library": work["library"], "item": work["item"]}
    )
    return f"/api/v1/library/report?{query}"


def _report(query: dict[str, list[str]], title: str) -> dict[str, Any]:
    """`GET /api/v1/library/report` 200, as `frontend/tests/wireFixtures.ts`
    builds it."""
    return {
        "audiobook_review_scope": None,
        "chapters": [],
        "chapters_truncated": False,
        "connection": query["connection"][0],
        "embedded_cover": {"present": False, "surface": None},
        "evidence": [],
        "evidence_truncated": False,
        "item": query["item"][0],
        "library": query["library"][0],
        "library_display_name": None,
        "media_health": [],
        "sidecars_set_aside": [],
        "media_kind": "epub",
        "provider_evidence": [],
        "provider_evidence_truncated": False,
        "provider_sources": [],
        "recording_admission_basis": None,
        "recording_identity_basis": None,
        "report_id": "report_" + "a" * 64,
        "schema_version": REVIEW_REPORT_DETAIL_SCHEMA,
        "title": title,
    }


_OWNER_KEPT: dict[str, Any] = {
    "classification": "human_recorded",
    "classification_cause": "human_decided",
    "automatic_decision": None,
    "human_decision": {
        "actor": "owner",
        "application": "apply",
        "application_reason": None,
        "decision_id": "decision-synthetic-kept",
        "occurred_at": 1_700_000_000,
        "outcome": "keep_current",
        "proposal_id": "proposal-synthetic-kept",
        "review_case_id": "case-1",
        "selected_value": None,
        "target_fingerprint": "fingerprint-synthetic",
    },
}


@dataclass
class _Served:
    """What the owner-link routes answer, and every write they were sent."""

    view: dict[str, Any] = field(default_factory=_view)
    # A view per catalogue item, before `view`.
    views: dict[str, dict[str, Any]] = field(default_factory=dict)
    search: tuple[int, dict[str, Any]] = (200, _RESULTS)
    decision: tuple[int, dict[str, Any]] | None = None
    # The view a write leaves behind, read by the dialog's refetch.
    after_write: dict[str, Any] | None = None
    searches: list[dict[str, Any]] = field(default_factory=list)
    writes: list[tuple[str, dict[str, str], dict[str, Any]]] = field(
        default_factory=list
    )
    link_reads: int = 0
    # The case work's title on its Library row, in place of the cohort's.
    case_title: str | None = None
    # Its file's format, where a test needs an audiobook.
    case_media_kind: str | None = None
    # `link_pending` on the case, while no preparation has read its link.
    pending: dict[str, Any] | None = None
    # A field the owner decided, keeping its current value.
    decided: str | None = None
    # `link_pending` after a write, with `after_write`.
    pending_after_write: dict[str, Any] | None = None
    # The case a preparation left in case-1's place, once it has read the link.
    successor: str | None = None
    paused: bool = False
    # The case work's `preparation` on its Library row.
    preparation: dict[str, Any] | None = None
    # Where the owner opens the Audiobookshelf the works are in, if set.
    browser_address: str | None = None


def _fulfill(route: Route, body: Any, status: int = 200) -> None:
    route.fulfill(status=status, content_type="application/json", body=json.dumps(body))


def _serve(page: Page, served: _Served) -> None:
    _serve_cohort(page)
    titles = {work["title"] for work in (_NOT_MATCHED, _COULD_NOT_FINISH)}

    def handler(route: Route) -> None:
        request = route.request
        parts = urlsplit(request.url)
        path, query = parts.path, parse_qs(parts.query)
        if path == "/api/v1/library" and request.method == "GET":
            payload = cast("dict[str, Any]", rich_payload(request.url))
            for work in payload["items"]:
                # The row says what the work's link view says, as the server's
                # row and view do: the header shows its entry from the row.
                view = served.views.get(work["item"], served.view)
                work["find_offered"] = view["offered"]
                work["link"] = (
                    None
                    if view["link"] is None
                    else {
                        "state": view["link"]["state"],
                        "source": view["link"]["source"],
                        "provider": view["link"]["provider"],
                    }
                )
                if work.get("review_case_id") == "case-1":
                    work["title"] = served.case_title or work["title"]
                    if served.case_media_kind:
                        work["media_kind"] = served.case_media_kind
                    work["preparation"] = served.preparation
                    if served.successor:
                        work["review_case_id"] = served.successor
                        work["detail_url"] = f"/review/{served.successor}"
                for chosen in (_NOT_MATCHED, _COULD_NOT_FINISH):
                    if work["work_id"] == chosen["work_id"]:
                        work["detail_kind"] = "report"
                        work["detail_url"] = _report_url(chosen)
            _fulfill(route, payload)
        elif path == "/api/v1/settings" and served.browser_address:
            settings = cast("dict[str, Any]", rich_payload(request.url))
            (primary,) = settings["document"]["connections"]
            primary["browser_address"] = served.browser_address
            # The cohort's works are not all in one connection.
            settings["document"]["connections"].append(primary | {"name": "synthetic"})
            _fulfill(route, settings)
        elif path == _CASE + "/successor":
            _fulfill(route, {"review_case_id": served.successor})
        elif path == _CASE and served.successor:
            _fulfill(route, _refusal("stale"), 409)
        elif path == _CASE:
            detail = cast("dict[str, Any]", rich_payload(request.url))
            for value in detail["fields"]:
                if value["destination"] == served.decided:
                    value |= _OWNER_KEPT
                    value["human_decision"] |= {"destination": served.decided}
            _fulfill(route, detail | {"link_pending": served.pending})
        elif path == f"/api/v1/review-cases/{served.successor}":
            # What the new preparation found: the same fields, another title.
            detail = cast("dict[str, Any]", rich_payload(f"{_ORIGIN}{_CASE}")) | {
                "review_case_id": served.successor
            }
            detail["fields"][0]["proposed_values"][0]["value"] = _PREPARED
            _fulfill(route, detail)
        elif path == "/api/v1/review-preparation" and request.method == "GET":
            preparation = cast("dict[str, Any]", rich_payload(request.url))
            # No connection check holds the work's own connection, so only the
            # owner's pause holds its options (#2601).
            _fulfill(route, preparation | {"paused": served.paused, "connections": []})
        elif path == "/api/v1/library/report":
            item = query["item"][0]
            title = next(
                (
                    w["title"]
                    for w in (_NOT_MATCHED, _COULD_NOT_FINISH)
                    if w["item"] == item
                ),
                "Recorded work",
            )
            assert title in titles
            _fulfill(route, _report(query, title))
        elif path == "/api/v1/library/link":
            served.link_reads += 1
            _fulfill(route, served.views.get(query["item"][0], served.view))
        elif path == "/api/v1/library/find/searches" and request.method == "POST":
            sent = json.loads(request.post_data or "{}")
            served.searches.append(sent)
            status, body = served.search
            if status == 200:
                body = body | {
                    "provider": sent["provider"],
                    "lane": sent["lane"],
                    "marketplace": sent.get("marketplace"),
                }
            _fulfill(route, body, status)
        elif "/previews/" in path:
            route.fulfill(
                content_type="image/png", body=synthetic_preview("cover-ref-choice")
            )
        elif path.endswith("/choice") or path == "/api/v1/library/link/withdraw":
            withdraw = path.endswith("withdraw")
            served.writes.append(
                (path, dict(request.headers), json.loads(request.post_data or "{}"))
            )
            if served.after_write is not None:
                served.view = served.after_write
                served.pending = served.pending_after_write
            _fulfill(
                route,
                {
                    "action": "withdraw" if withdraw else "link",
                    "link_row_id": _ROW,
                    "scan_requested": True,
                    "schema_version": "owner-link-change-v1",
                },
            )
        elif (
            path == _CASE + "/decisions"
            and request.method == "POST"
            and served.decision is not None
        ):
            served.writes.append(
                (path, dict(request.headers), json.loads(request.post_data or "{}"))
            )
            status, body = served.decision
            _fulfill(route, body, status)
        else:
            route.fallback()

    # Registered after the cohort, so it is asked first.
    page.route("**/api/v1/**", handler)


@pytest.fixture(scope="module")
def browser() -> Iterator[Browser]:
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        launched = playwright.chromium.launch(headless=True)
        stack.callback(launched.close)
        yield launched


def _page(
    browser: Browser,
    served: _Served,
    width: int = 1440,
    height: int = 900,
    scheme: str = "light",
) -> Page:
    page = browser.new_page(
        viewport={"width": width, "height": height},
        locale="en-US",
        timezone_id="UTC",
        color_scheme=cast("Any", scheme),
    )
    _serve(page, served)
    return page


def _actions(page: Page) -> Locator:
    return page.get_by_role("navigation", name="Work actions")


def _dialog(page: Page) -> Locator:
    return page.locator("dialog.find-book-dialog")


def _open_case(page: Page, url: str = _CASE_URL) -> None:
    page.goto(url)
    page.locator(".field-filmstrip").wait_for()


# Every state the Work actions nav is committed in, before it is painted: the
# number of its actions and whether the link view had been read by then.
_WATCH_ACTIONS = """() => {
  window.__workActions = []
  const seen = () => {
    const nav = document.querySelector('nav[aria-label="Work actions"]')
    if (!nav) return
    const names = Array.from(
      nav.querySelectorAll(':scope > a, :scope > button, :scope > div > button.work-action'),
      (node) => node.textContent.trim(),
    )
    const last = window.__workActions.at(-1)
    if (last === undefined || last.join('|') !== names.join('|')) window.__workActions.push(names)
  }
  new MutationObserver(seen).observe(document, { childList: true, subtree: true })
}"""


def _open_find(page: Page) -> Locator:
    _actions(page).get_by_role("button", name="Find this book", exact=True).click()
    dialog = _dialog(page)
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role("heading", name="Find this book")).to_be_focused()
    return dialog


def _search_now(dialog: Locator) -> None:
    dialog.get_by_role("button", name="Search", exact=True).click()


def _work_url(work: dict[str, str]) -> str:
    return f"{_ORIGIN}/library?lens={work['lens']}&work={work['work_id']}"


def test_a_case_work_and_a_not_matched_work_offer_find_this_book_and_could_not_finish_does_not(
    browser: Browser,
) -> None:
    served = _Served(views={_COULD_NOT_FINISH["item"]: _view(offered=False)})
    page = _page(browser, served)
    try:
        page.add_init_script(f"({_WATCH_ACTIONS})()")
        _open_case(page)
        find = _actions(page).get_by_role("button", name="Find this book", exact=True)
        expect(find).to_be_visible()
        expect(find).to_have_attribute("aria-haspopup", "dialog")
        # The entry is in the nav's first committed state, before any paint,
        # and nothing read the link view to decide it (#1477).
        assert page.evaluate("() => window.__workActions") == [
            ["Evidence", "Find this book", "More"]
        ]
        assert served.link_reads == 0

        page.goto(_work_url(_NOT_MATCHED))
        expect(page.get_by_role("heading", name="Plato", exact=True)).to_be_visible()
        find = _actions(page).get_by_role("button", name="Find this book", exact=True)
        expect(find).to_be_visible()
        # There at once here too. An open work with no case reads its own link
        # in the background, to know when a case comes of it (#2219).
        assert page.evaluate("() => window.__workActions") == [["Find this book"]]
        with page.expect_response(
            lambda r: urlsplit(r.url).path == "/api/v1/library/link"
        ) as read:
            find.click()
        assert parse_qs(urlsplit(read.value.url).query)["item"] == [
            _NOT_MATCHED["item"]
        ]
        expect(
            _dialog(page).get_by_role("heading", name="Find this book")
        ).to_be_focused()
        _dialog(page).get_by_role("button", name="Close", exact=True).click()
        expect(_dialog(page)).to_have_count(0)
        expect(find).to_be_focused()

        # A work that could not finish offers no Find this book. Like any open
        # work with no case it reads its own link in the background, to know
        # when a case comes of it (#2219), and that read offers nothing either.
        # It is awaited, so the page is checked after it, not before it lands.
        with page.expect_response(
            lambda r: (
                urlsplit(r.url).path == "/api/v1/library/link"
                and parse_qs(urlsplit(r.url).query)["item"]
                == [_COULD_NOT_FINISH["item"]]
            )
        ) as followed:
            page.goto(_work_url(_COULD_NOT_FINISH))
        assert followed.value.request.headers["x-ml-work-class"] == "background"
        expect(
            page.get_by_role("heading", name="Catalogue-only work", exact=True)
        ).to_be_visible()
        page.evaluate(
            "() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"
        )
        expect(page.get_by_role("button", name="Find this book")).to_have_count(0)
        expect(_actions(page)).to_have_count(0)
    finally:
        page.close()


def test_results_show_their_cards_what_was_dropped_and_that_there_are_more(
    browser: Browser,
) -> None:
    served = _Served()
    page = _page(browser, served)
    try:
        _open_case(page)
        dialog = _open_find(page)
        expect(dialog.get_by_label("Title", exact=True)).to_have_value("Dune")
        expect(dialog.get_by_role("textbox", name="Author 1")).to_have_value(
            "Frank Herbert"
        )
        expect(
            dialog.get_by_text("Search sends the title and authors to Hardcover.")
        ).to_be_visible()
        _search_now(dialog)
        results = dialog.get_by_role("region", name="Results")
        count = results.get_by_role("status")
        expect(count).to_have_text("4 results")
        expect(count).to_be_focused()
        assert served.searches == [
            {
                "connection": served.searches[0]["connection"],
                "library": served.searches[0]["library"],
                "item": served.searches[0]["item"],
                "provider": "hardcover",
                "lane": "title_authors",
                "title": "Dune",
                "authors": ["Frank Herbert"],
            }
        ]
        expect(results.get_by_role("listitem")).to_have_count(4)
        expect(
            results.get_by_role("button", name=re.compile("^Choose "))
        ).to_have_count(3)
        expect(
            results.get_by_role("button", name="Choose The Dune Encyclopedia")
        ).to_have_count(0)
        expect(
            results.get_by_text(
                "Hardcover lists no ISBN or ID for this record, so it cannot be linked."
            )
        ).to_be_visible()
        expect(results.get_by_text("More results. Refine the search.")).to_be_visible()
        expect(results.get_by_text("2 results could not be shown.")).to_be_visible()
        # The disclosure has been read once a search was sent.
        expect(dialog.get_by_text("Search sends the title")).to_have_count(0)
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
    finally:
        page.close()


def test_the_confirmation_says_what_contradicts_the_record_and_offers_only_its_scopes(
    browser: Browser,
) -> None:
    served = _Served(search=(200, _CONFIRM))
    page = _page(browser, served)
    try:
        _open_case(page)
        dialog = _open_find(page)
        _search_now(dialog)
        dialog.get_by_role("button", name="Choose Der Wüstenplanet").click()
        confirm = dialog.get_by_role("region", name="Confirm the link")
        question = confirm.get_by_text(
            "Link this work to Der Wüstenplanet by Frank Herbert from Hardcover?"
        )
        expect(question).to_be_focused()
        expect(confirm.locator(".find-book-differs li")).to_have_text(
            [
                "The record lists ISBN 9783453317178. This work has ISBN 9780441172719.",
                "The record is in German (de), which is not one of this library’s"
                " languages.",
            ]
        )
        expect(
            confirm.get_by_text(
                "This edition is not offered because Hardcover lists it as a print"
                " edition."
            )
        ).to_be_visible()
        scopes = confirm.get_by_role("group", name="Link as")
        expect(scopes.get_by_role("button")).to_have_text(
            ["This book", "Back to results"]
        )
        scopes.get_by_role("button", name="Back to results").click()
        expect(
            dialog.get_by_role("region", name="Results").get_by_role("status")
        ).to_be_focused()
        assert served.writes == []
    finally:
        page.close()


def test_none_of_these_closes_without_a_request_and_returns_focus(
    browser: Browser,
) -> None:
    served = _Served()
    page = _page(browser, served)
    try:
        _open_case(page)
        dialog = _open_find(page)
        _search_now(dialog)
        dialog.get_by_role("button", name="None of these", exact=True).click()
        expect(_dialog(page)).to_have_count(0)
        expect(
            _actions(page).get_by_role("button", name="Find this book", exact=True)
        ).to_be_focused()
        assert served.writes == []
        assert len(served.searches) == 1
    finally:
        page.close()


# Where focus is after a Tab: a control in the dialog, the browser's own
# controls (the page's body holds it), or something on the page behind.
_FOCUS_PLACE = """() => {
  const active = document.activeElement
  if (active === null || active === document.body) return 'browser'
  return active.closest('dialog.find-book-dialog') ? 'dialog' : 'page'
}"""


def test_tab_never_leaves_the_dialog_for_the_page_behind_it(browser: Browser) -> None:
    served = _Served()
    page = _page(browser, served)
    try:
        _open_case(page)
        dialog = _open_find(page)
        close = dialog.get_by_role("button", name="Close", exact=True)
        # The modal dialog leaves the page behind it inert. Past its last
        # control focus may go to the browser's own controls, then comes back
        # to the dialog's first; it never reaches the page, either way round.
        closes = 0
        for _ in range(24):
            page.keyboard.press("Tab")
            assert page.evaluate(_FOCUS_PLACE) != "page"
            closes += close.evaluate("e => e === document.activeElement")
        # Close is first, and focus came round to it again.
        assert closes >= 2
        for _ in range(24):
            page.keyboard.press("Shift+Tab")
            assert page.evaluate(_FOCUS_PLACE) != "page"
    finally:
        page.close()


def test_choosing_sends_only_position_and_scope_under_an_idempotency_key(
    browser: Browser,
) -> None:
    served = _Served(
        after_write=_view(_current(scope="edition", identifier="9780441172719"))
    )
    page = _page(browser, served)
    try:
        _open_case(page)
        dialog = _open_find(page)
        _search_now(dialog)
        dialog.get_by_role("button", name="Choose Dune", exact=True).click()
        scopes = dialog.get_by_role("group", name="Link as")
        expect(scopes.get_by_role("button")).to_have_text(
            ["This book", "This edition", "Back to results"]
        )
        scopes.get_by_role("button", name="This edition", exact=True).click()
        expect(_dialog(page)).to_have_count(0)
        pill = _actions(page).get_by_role(
            "button", name="Linked on Hardcover", exact=True
        )
        expect(pill).to_be_focused()
        expect(
            _actions(page).get_by_role("button", name="Find this book")
        ).to_have_count(0)
        assert len(served.writes) == 1
        path, headers, body = served.writes[0]
        assert path == "/api/v1/library/find/searches/search-1/choice"
        assert _KEY.match(headers["idempotency-key"]), headers
        assert body == {"position": 0, "scope": "edition"}
    finally:
        page.close()


def test_the_pill_opens_the_link_where_change_searches_and_withdraw_asks_first(
    browser: Browser,
) -> None:
    served = _Served(view=_view(_current()), after_write=_view())
    page = _page(browser, served)
    try:
        _open_case(page)
        pill = _actions(page).get_by_role(
            "button", name="Linked on Hardcover", exact=True
        )
        expect(pill).to_have_attribute("aria-haspopup", "dialog")
        pill.click()
        dialog = _dialog(page)
        expect(dialog.get_by_role("heading", name="Book link")).to_be_focused()
        link = dialog.get_by_role("region", name="Book link")
        expect(
            link.get_by_text("Linked to Dune by Frank Herbert on Hardcover")
        ).to_be_visible()
        expect(link.get_by_text("As this book", exact=True)).to_be_visible()

        # Change: the search form, in the same dialog.
        link.get_by_role("button", name="Change the link").click()
        expect(dialog.get_by_role("heading", name="Find this book")).to_be_focused()
        expect(dialog.get_by_role("form", name="Search")).to_be_visible()
        page.keyboard.press("Escape")
        expect(_dialog(page)).to_have_count(0)
        expect(pill).to_be_focused()

        # Withdraw asks in the dialog; Keep the link hands focus back.
        pill.click()
        withdraw = dialog.get_by_role("button", name="Withdraw the link")
        withdraw.click()
        question = dialog.get_by_text(
            "Withdraw the link to Dune? Its evidence leaves this work at the next"
            " preparation."
        )
        expect(question).to_be_focused()
        dialog.get_by_role("button", name="Keep the link").click()
        expect(withdraw).to_be_focused()
        assert served.writes == []

        withdraw.click()
        dialog.get_by_role("group").get_by_role(
            "button", name="Withdraw", exact=True
        ).click()
        expect(_dialog(page)).to_have_count(0)
        find = _actions(page).get_by_role("button", name="Find this book", exact=True)
        expect(find).to_be_focused()
        expect(
            page.get_by_role("status").filter(has_text="Link withdrawn.")
        ).to_have_count(1)
        assert len(served.writes) == 1
        path, headers, body = served.writes[0]
        assert path == "/api/v1/library/link/withdraw"
        assert _KEY.match(headers["idempotency-key"]), headers
        assert set(body) == {"connection", "library", "item", "link_row_id"}
        assert body["link_row_id"] == _ROW
    finally:
        page.close()


_RETRY_AT = 1_800_000_000


@pytest.mark.parametrize(
    ("status", "body", "said"),
    [
        (
            503,
            _refusal("provider_busy"),
            re.compile(
                r"^Hardcover is busy with other lookups\. Search again in a minute\.$"
            ),
        ),
        (
            429,
            _refusal("provider_deferred", reason="rate_limited", retry_at=_RETRY_AT),
            re.compile(r"^Hardcover is limiting requests\. Search again after .+\.$"),
        ),
        (
            429,
            _refusal("provider_deferred", reason="quota_exhausted", retry_at=_RETRY_AT),
            re.compile(
                r"^Hardcover’s request quota is used up\. Search again after .+\.$"
            ),
        ),
        (
            429,
            _refusal("search_limit", retry_at=_RETRY_AT),
            re.compile(
                r"^Hardcover has been searched 30 times in the last hour\."
                r" Search again after .+\.$"
            ),
        ),
    ],
    ids=["busy", "deferred", "quota-exhausted", "search-limit"],
)
def test_a_refused_search_says_why_beside_search(
    browser: Browser, status: int, body: dict[str, Any], said: re.Pattern[str]
) -> None:
    served = _Served(search=(status, body))
    page = _page(browser, served)
    try:
        _open_case(page)
        dialog = _open_find(page)
        _search_now(dialog)
        alert = dialog.get_by_role("form", name="Search").get_by_role("alert")
        expect(alert).to_have_text(said)
        expect(dialog.get_by_role("region", name="Results")).to_have_count(0)
        expect(dialog.get_by_role("button", name="Search", exact=True)).to_be_visible()
        # Sent once, never repeated on its own.
        assert len(served.searches) == 1
        assert served.writes == []
    finally:
        page.close()


def test_more_holds_history_and_answers_the_keyboard(browser: Browser) -> None:
    served = _Served()
    page = _page(browser, served)
    try:
        _open_case(page)
        actions = _actions(page)
        expect(actions.get_by_role("button", name="Find this book")).to_be_visible()
        # Evidence first, then Find this book, then More (WORK_ACTIONS).
        assert actions.evaluate(
            "nav => Array.from(nav.children, node =>"
            " (node.querySelector(':scope > button') ?? node).textContent.trim())"
            ".filter(Boolean)"
        ) == ["Evidence", "Find this book", "More"]
        more = actions.get_by_role("button", name="More for this work")
        history = actions.get_by_role("link", name="History", exact=True)
        expect(more).to_have_attribute("aria-expanded", "false")
        expect(history).to_be_hidden()
        more.focus()
        page.keyboard.press("Enter")
        expect(more).to_have_attribute("aria-expanded", "true")
        expect(history).to_be_visible()
        page.keyboard.press("Escape")
        expect(history).to_be_hidden()
        expect(more).to_have_attribute("aria-expanded", "false")
        expect(more).to_be_focused()
        page.keyboard.press("Enter")
        expect(history).to_be_visible()
        page.keyboard.press("Tab")
        expect(history).to_be_focused()
        page.keyboard.press("Enter")
        page.get_by_role("heading", name="History", exact=True).wait_for()
        query = parse_qs(urlsplit(page.url).query)
        assert urlsplit(page.url).path == "/review/case-1"
        assert query["subview"] == ["history"]
    finally:
        page.close()


def _open_more(page: Page) -> dict[str, float]:
    """Open More, check History can be read, and give the list's box."""
    _actions(page).get_by_role("button", name="More for this work").click()
    menu = page.locator(".work-more-list")
    expect(menu.get_by_role("link", name="History", exact=True)).to_be_visible()
    box = menu.bounding_box()
    assert box is not None
    page.keyboard.press("Escape")
    return cast("dict[str, float]", box)


@pytest.mark.parametrize("width", [320, 390, 430])
def test_more_stays_on_screen_with_text_at_200_percent(
    browser: Browser, width: int
) -> None:
    """The open menu lies wholly on a phone's screen at twice the text size,
    wherever More sits in the wrapped row, and is the width it always was at
    the usual size (#2353, WCAG 1.4.4 and 1.4.10)."""
    served = _Served()
    page = _page(browser, served, width=width, height=700)
    try:
        _open_case(page)
        usual = _open_more(page)
        assert usual["width"] == pytest.approx(192, abs=0.5), usual
        assert usual["x"] >= 0 and usual["x"] + usual["width"] <= width, usual
        set_root_text(page, "200%")
        enlarged = _open_more(page)
        assert enlarged["x"] >= 0, enlarged
        assert enlarged["x"] + enlarged["width"] <= width, enlarged
    finally:
        page.close()


# All four painted edges matter: a box alone would not show that an ancestor
# or the viewport cuts the list off.
_LIST_EDGES_PAINTED = """list => {
  const box = list.getBoundingClientRect()
  const at = (x, y) => list.contains(document.elementFromPoint(x, y))
  const y = box.top + box.height / 2
  const x = box.left + box.width / 2
  return at(box.left + 0.5, y) && at(box.right - 0.5, y)
    && at(x, box.top + 0.5) && at(x, box.bottom - 0.5)
}"""


@pytest.mark.parametrize("width", [390, 800])
def test_more_stays_on_screen_on_a_work_with_no_find_this_book(
    browser: Browser, width: int
) -> None:
    """With no Find this book the row is Evidence and More, and More sits near
    the left edge: its list still opens on screen and whole, also where the
    workspace cuts off what lies outside it (#2353)."""
    served = _Served(view=_view(offered=False))
    page = _page(browser, served, width=width, height=700)
    try:
        _open_case(page)
        expect(
            _actions(page).get_by_role("button", name="Find this book")
        ).to_have_count(0)
        _actions(page).get_by_role("button", name="More for this work").click()
        menu = page.locator(".work-more-list")
        expect(menu.get_by_role("link", name="History", exact=True)).to_be_visible()
        box = menu.bounding_box()
        assert box is not None
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, box
        assert box["y"] >= 0 and box["y"] + box["height"] <= 700, box
        assert menu.evaluate(_LIST_EDGES_PAINTED), box
    finally:
        page.close()


@pytest.mark.parametrize("width", [390, 800])
@pytest.mark.parametrize("activation", ["keyboard", "click"])
def test_more_opens_above_near_viewport_bottom_and_resets_on_resize(
    browser: Browser, width: int, activation: str
) -> None:
    page = _page(browser, _Served(view=_view(offered=False)), width=width, height=1200)
    try:
        _open_case(page)
        more = _actions(page).get_by_role("button", name="More for this work")
        more.click()
        menu = page.locator(".work-more-list")
        expect(menu.get_by_role("link", name="History", exact=True)).to_be_visible()
        trigger = more.bounding_box()
        assert trigger is not None
        # Derive the short viewport from this engine's font metrics, leaving
        # the trigger visible but too little space for the list underneath.
        height = int(trigger["y"] + trigger["height"]) + 8
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_function(
            """() => document.querySelector('.work-more-list').getBoundingClientRect().bottom
              <= document.querySelector('.work-more > button').getBoundingClientRect().top"""
        )
        trigger = more.bounding_box()
        box = menu.bounding_box()
        assert trigger is not None and box is not None
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, box
        assert box["y"] >= 0 and box["y"] + box["height"] <= height, box
        assert box["y"] + box["height"] <= trigger["y"], (box, trigger)
        assert menu.evaluate(_LIST_EDGES_PAINTED), box
        geometry = """node => { const box = node.getBoundingClientRect(); return {
          x: box.x + scrollX, y: box.y + scrollY, width: box.width, height: box.height,
          scrollX, scrollY, viewportY: box.y
        } }"""
        workspace = page.locator(".workspace-detail")
        before = workspace.evaluate(geometry)
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()
        expect(more).to_be_focused()
        assert workspace.evaluate(geometry) == before
        if activation == "keyboard":
            page.keyboard.press("Enter")
        else:
            more.click()
        expect(menu.get_by_role("link", name="History", exact=True)).to_be_visible()
        reopened = workspace.evaluate(geometry)
        # Keyboard reopening must not scroll or move the workspace. A
        # Playwright click may scroll its target into view, so compare
        # document-space geometry independently from viewport scrolling.
        if activation == "keyboard":
            assert reopened == before
        assert {k: before[k] for k in ("x", "y", "width", "height")} == {
            k: reopened[k] for k in ("x", "y", "width", "height")
        }
        trigger = more.bounding_box()
        box = menu.bounding_box()
        assert trigger is not None and box is not None
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, box
        assert box["y"] >= 0 and box["y"] + box["height"] <= height, box
        assert box["y"] + box["height"] <= trigger["y"], (box, trigger)
        assert menu.evaluate(_LIST_EDGES_PAINTED), box
        page.set_viewport_size({"width": width, "height": 1200})
        page.wait_for_function(
            """() => document.querySelector('.work-more-list').getBoundingClientRect().top
              > document.querySelector('.work-more > button').getBoundingClientRect().top"""
        )
        box = menu.bounding_box()
        assert box is not None
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, box
        assert box["y"] >= 0 and box["y"] + box["height"] <= 1200, box
        assert menu.evaluate(_LIST_EDGES_PAINTED), box
    finally:
        page.close()


def test_more_scrolls_into_view_when_neither_initial_side_fits(
    browser: Browser,
) -> None:
    page = _page(browser, _Served(browser_address=_ADDRESS), width=1440, height=1200)
    try:
        _open_case(page)
        more = _actions(page).get_by_role("button", name="More for this work")
        more.click()
        menu = page.locator(".work-more-list")
        expect(menu.get_by_role("link")).to_have_count(2)
        box = menu.bounding_box()
        trigger = more.bounding_box()
        assert box is not None and trigger is not None
        page.keyboard.press("Escape")
        height = int(trigger["y"] + trigger["height"]) + 8
        page.set_viewport_size({"width": 1440, "height": height})
        trigger = more.bounding_box()
        header = page.locator(".selected-work-header").bounding_box()
        assert trigger is not None and header is not None
        # The normal list exceeds the viewport; above would leave its clipped
        # header. Opening must scroll the normal placement into usable view.
        assert trigger["y"] + trigger["height"] + box["height"] - 4 > height
        assert trigger["y"] - box["height"] - 4 < header["y"]
        expect(more).to_be_focused()
        page.keyboard.press("Enter")
        expect(menu.get_by_role("link", name="History", exact=True)).to_be_in_viewport(
            ratio=1
        )
        expect(
            menu.get_by_role("link", name="Open in Audiobookshelf")
        ).to_be_in_viewport(ratio=1)
        box = menu.bounding_box()
        assert box is not None
        assert box["y"] >= 0 and box["y"] + box["height"] <= height, box
        assert menu.evaluate(_LIST_EDGES_PAINTED), box
        page.keyboard.press("Tab")
        expect(menu.get_by_role("link", name="History", exact=True)).to_be_focused()
    finally:
        page.close()


@pytest.mark.parametrize("width", [390, 800])
def test_lifted_more_flips_on_wheel_scroll_clear_of_masthead(
    browser: Browser, width: int
) -> None:
    page = _page(browser, _Served(view=_view(offered=False)), width=width, height=1200)
    try:
        _open_case(page)
        more = _actions(page).get_by_role("button", name="More for this work")
        more.click()
        menu = page.locator(".work-more-list")
        history = menu.get_by_role("link", name="History", exact=True)
        expect(history).to_be_visible()
        trigger = more.bounding_box()
        assert trigger is not None
        height = int(trigger["y"] + trigger["height"]) + 8
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_function(
            """() => document.querySelector('.work-more-list').getBoundingClientRect().bottom
              <= document.querySelector('.work-more > button').getBoundingClientRect().top"""
        )
        box = menu.bounding_box()
        trigger = more.bounding_box()
        assert box is not None and trigger is not None
        assert box["y"] + box["height"] <= trigger["y"], (box, trigger)
        assert menu.evaluate(_LIST_EDGES_PAINTED), box
        history.focus()
        masthead = page.locator(".masthead")
        sticky = masthead.evaluate(
            "node => getComputedStyle(node).position === 'sticky'"
        )
        if width == 800:
            assert sticky
        clearance = (
            masthead.evaluate("node => node.getBoundingClientRect().bottom")
            if sticky
            else 0
        )
        # Keep More visible, but move its old lifted list across the viewport
        # top (or sticky masthead). The list must flip below without a resize.
        delta = trigger["y"] - clearance - box["height"] / 2
        before = page.evaluate("scrollY")
        page.mouse.move(width - 20, height - 20)
        page.mouse.wheel(0, delta)
        page.wait_for_function(
            "expected => scrollY >= expected - 1", arg=before + delta
        )
        expect(history).to_be_focused()
        expect(more).to_be_in_viewport(ratio=1)
        expect(history).to_be_visible()
        box = menu.bounding_box()
        trigger = more.bounding_box()
        assert box is not None and trigger is not None
        assert box["y"] > trigger["y"], (box, trigger)
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, box
        assert box["y"] >= clearance, box
        assert box["y"] + box["height"] <= height, box
        assert menu.evaluate(_LIST_EDGES_PAINTED), box
    finally:
        page.close()


# Whether each link in the list holds its own words, not only the list its links.
_WORDS_INSIDE_THEIR_LINKS = """() =>
  [...document.querySelectorAll('.work-more-list a')].every((link) => {
    const words = document.createRange()
    words.selectNodeContents(link)
    const [inner, outer] = [words.getBoundingClientRect(), link.getBoundingClientRect()]
    return inner.width > 0 && inner.left >= outer.left && inner.right <= outer.right
  })"""
_ADDRESS = "https://books.example.net/audiobookshelf/"
_ITEM_ADDRESS = "https://books.example.net/audiobookshelf/item/"


def test_more_opens_the_works_page_in_audiobookshelf_in_a_new_tab(
    browser: Browser,
) -> None:
    """Below History, and the page the owner was on stays as it was (#2876)."""
    served = _Served(browser_address=_ADDRESS)
    page = _page(browser, served)
    opened: list[dict[str, str]] = []

    def audiobookshelf(route: Route) -> None:
        opened.append(route.request.headers)
        route.fulfill(content_type="text/html", body="<title>A work</title>")

    page.context.route("https://books.example.net/**", audiobookshelf)
    try:
        _open_case(page)
        _actions(page).get_by_role("button", name="More for this work").click()
        menu = page.locator(".work-more-list")
        expect(menu.get_by_role("link")).to_have_text(
            ["History", "Open in Audiobookshelf"]
        )
        link = menu.get_by_role("link", name="Open in Audiobookshelf")
        with page.context.expect_page() as tab:
            link.click()
        tab.value.wait_for_load_state()
        assert tab.value.url.startswith(_ITEM_ADDRESS)
        assert "/" not in tab.value.url.removeprefix(_ITEM_ADDRESS)
        # It never says which case it was opened from, and gets no handle back.
        assert [headers.get("referer") for headers in opened] == [None]
        assert tab.value.evaluate("window.opener") is None
        assert page.url.startswith(_CASE_URL)
        expect(menu).to_be_hidden()
    finally:
        page.close()


def test_no_browser_address_offers_no_audiobookshelf_link(browser: Browser) -> None:
    page = _page(browser, _Served())
    try:
        with page.expect_response("**/api/v1/settings"):
            _open_case(page)
        _actions(page).get_by_role("button", name="More for this work").click()
        expect(page.locator(".work-more-list").get_by_role("link")).to_have_text(
            ["History"]
        )
        expect(page.locator(".work-more-list > li")).to_have_count(1)
    finally:
        page.close()


def test_a_not_matched_work_opens_in_audiobookshelf_beside_find_this_book(
    browser: Browser,
) -> None:
    """It has no case, so no History and no More to hold the link (#2876)."""
    page = _page(browser, _Served(browser_address=_ADDRESS))
    try:
        page.goto(_work_url(_NOT_MATCHED))
        actions = _actions(page)
        expect(actions.get_by_role("button", name="Find this book")).to_be_visible()
        link = actions.get_by_role("link", name="Open in Audiobookshelf")
        expect(link).to_be_visible()
        expect(link).to_have_attribute("href", _ITEM_ADDRESS + _NOT_MATCHED["item"])
    finally:
        page.close()


def _field_tab_y(browser: Browser, width: int, address: str | None) -> float:
    """Where the first field tab stands, once the link has or has not arrived."""
    page = _page(browser, _Served(browser_address=address), width)
    try:
        with page.expect_response("**/api/v1/settings"):
            _open_case(page)
        page.evaluate("() => document.fonts.ready")
        expect(
            page.locator(".work-more-list a", has_text="Open in Audiobookshelf")
        ).to_have_count(1 if address else 0)
        return float(page.evaluate(_FIELD_TAB_Y))
    finally:
        page.close()


@pytest.mark.parametrize("width", [320, 1440])
def test_the_audiobookshelf_link_moves_no_field_tab(
    browser: Browser, width: int
) -> None:
    assert _field_tab_y(browser, width, _ADDRESS) == _field_tab_y(browser, width, None)


@pytest.mark.parametrize("text", ["100%", "200%"])
@pytest.mark.parametrize("width", [320, 1440])
def test_the_list_with_the_audiobookshelf_link_stays_on_screen(
    browser: Browser, width: int, text: str
) -> None:
    page = _page(browser, _Served(browser_address=_ADDRESS), width)
    try:
        _open_case(page)
        page.evaluate("() => document.fonts.ready")
        expect(
            page.locator(".work-more-list a", has_text="Open in Audiobookshelf")
        ).to_have_count(1)
        set_root_text(page, text)
        box = _open_more(page)
        assert box["x"] >= 0 and box["x"] + box["width"] <= width, box
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        _actions(page).get_by_role("button", name="More for this work").click()
        assert page.evaluate(_WORDS_INSIDE_THEIR_LINKS)
    finally:
        page.close()


_UNDER_CHOICES_IN_VIEW = """notice => {
  const box = notice.getBoundingClientRect()
  return {
    underChoices: notice.previousElementSibling?.classList.contains('direct-choice') ?? false,
    inView: box.top >= 0 && box.bottom <= window.innerHeight,
  }
}"""


def test_a_decision_refused_because_the_link_changed_says_so(
    browser: Browser,
) -> None:
    served = _Served(decision=(409, _refusal("link_changed")))
    page = _page(browser, served)
    try:
        _open_case(page)
        page.get_by_role(
            "radio", name=f"Choose proposed value: {_PROPOSED}", exact=True
        ).click()
        notice = page.get_by_text(
            "Not recorded. The book link changed. Choose again when preparation"
            " has used the link."
        )
        expect(notice).to_be_visible()
        # Said right under the choices and brought into the window, so the
        # owner sees why nothing was chosen.
        expect(notice).to_have_attribute("role", "alert")
        assert notice.evaluate(_UNDER_CHOICES_IN_VIEW) == {
            "underChoices": True,
            "inView": True,
        }
        # One send, never repeated on its own.
        assert len(served.writes) == 1
        # Case-sensitive: the field's reason says it "needs your choice".
        expect(page.get_by_text(re.compile("Your choice"))).to_have_count(0)
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
    finally:
        page.close()


# The page's live stream, sent by the test: no connection is opened.
_STREAM = """() => {
  window.EventSource = class extends EventTarget {
    static CLOSED = 2
    constructor() {
      super()
      this.readyState = 1
      window.__stream = this
      setTimeout(() => {
        this.onopen?.(new Event('open'))
        this.dispatchEvent(new Event('open'))
      }, 0)
    }
    close() { this.readyState = 2 }
  }
  let sequence = 0
  window.__announce = (topic, subject = null) => {
    sequence += 1
    const data = JSON.stringify({ sequence, subject, topic })
    window.__stream.dispatchEvent(
      new MessageEvent(topic, { data, lastEventId: String(sequence) }),
    )
  }
}"""
# Every loading line the work's panel showed, and where the window was.
_WATCH_PANEL = """() => {
  window.__panel = []
  const panel = document.querySelector('.workspace-detail')
  new MutationObserver(() => window.__panel.push(panel.textContent))
    .observe(panel, { childList: true, characterData: true, subtree: true })
}"""
_PANEL_FLASHED = """() => window.__panel.some(
  (text) => /Loading selected work|could not be loaded/.test(text),
)"""
_COLUMNS = """canvas => {
  const [value, options] = [...canvas.querySelectorAll('.link-pending-columns > section')]
    .map((section) => section.getBoundingClientRect())
  return value.bottom <= options.top ? 'stacked' : value.right <= options.left ? 'beside' : 'mixed'
}"""
_DOT = """line => {
  const style = getComputedStyle(line.querySelector('i'))
  return { name: style.animationName, opacity: style.opacity }
}"""
_STILL = {"name": "none", "opacity": "1"}
_FAILED = {
    "attempt": 1,
    "check_given_up": False,
    "diagnostic_reference": "prep-0123456789abcdef",
    "media_health": [],
    "provider": "hardcover-main",
    "reason": "A source refused access.",
    "recovery": "Check the source, then scan this library again.",
    "recovery_attempt": 0,
    "stage": "provider",
    "status": "authentication",
}
_WIDTHS = pytest.mark.parametrize("width", [1440, 390], ids=["1440", "390"])


def _pending(
    link: dict[str, Any] | None, *, recovery: str | None = None
) -> dict[str, Any]:
    return {
        "link": link
        and {key: link[key] for key in ("identifier", "provider", "scope", "title")},
        "recovery": recovery,
    }


def _open_waiting(browser: Browser, served: _Served, width: int) -> Page:
    page = _page(browser, served, width)
    page.add_init_script(f"({_STREAM})()")
    _open_case(page, f"{_CASE_URL}&field=title")
    page.wait_for_function("() => window.__stream !== undefined")
    return page


def _announce(page: Page, topic: str, subject: str | None = None) -> None:
    page.evaluate(
        "([topic, subject]) => window.__announce(topic, subject)", [topic, subject]
    )


# The header's counts, and where everything beneath them starts.
_HEADER = """() => {
  const counts = document.querySelector('.selected-work-status')
  const box = (selector) => {
    const { x, y, width, height } = document.querySelector(selector).getBoundingClientRect()
    return [x, y + scrollY, width, height]
  }
  return {
    shown: getComputedStyle(counts).visibility === 'visible',
    place: ['.selected-work-header', '.selected-work-diagnostics > a', '.field-filmstrip']
      .map(box),
  }
}"""


def _waiting_line(page: Page) -> Locator:
    return page.locator(".decision-canvas").get_by_role("status")


def _expect_nothing_to_choose(page: Page) -> None:
    canvas = page.locator(".decision-canvas")
    expect(canvas.get_by_role("heading", level=3)).to_have_text("Title")
    expect(canvas.get_by_role("region", name="Title current value")).to_contain_text(
        "Current <script> title"
    )
    expect(canvas.get_by_role("region", name="New values")).to_be_visible()
    expect(canvas.get_by_role("status")).to_have_count(1)
    expect(canvas.locator("button, input, textarea, [role=radio], a")).to_have_count(0)
    expect(page.get_by_text(_PROPOSED, exact=True)).to_have_count(0)


@_WIDTHS
def test_a_chosen_link_hides_the_old_options_until_the_new_ones_come_in_place(
    browser: Browser, width: int
) -> None:
    link = _current()
    served = _Served(
        after_write=_view(_current(state="preparing")),
        pending_after_write=_pending(link),
        decision=(409, _refusal("link_changed")),
    )
    page = _open_waiting(browser, served, width)
    try:
        expect(page.get_by_role("radio", name=_PROPOSED).first).to_be_visible()
        before = page.evaluate(_HEADER)
        assert before["shown"]
        dialog = _open_find(page)
        _search_now(dialog)
        dialog.get_by_role("button", name="Choose Dune", exact=True).click()
        dialog.get_by_role("button", name="This book", exact=True).click()
        expect(dialog).to_have_count(0)
        line = _waiting_line(page)
        expect(line).to_have_text("Finding options for Dune from Hardcover…")
        _expect_nothing_to_choose(page)
        # The counts are of options not shown; only their place is kept.
        waiting = page.evaluate(_HEADER)
        assert waiting == {"shown": False, "place": before["place"]}
        expect(page.get_by_role("term").filter(has_text="Needs you")).to_have_count(0)
        canvas = page.locator(".decision-canvas")
        assert canvas.evaluate(_COLUMNS) == ("beside" if width == 1440 else "stacked")
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        tabs = page.locator(".field-filmstrip > button")
        expect(tabs.filter(has_text="Title")).to_contain_text("Finding options")
        expect(tabs.filter(has_text="Authors")).to_contain_text("Finding options")
        # The dot moves while options are being found, and not when the owner
        # asks for less motion.
        assert line.evaluate(_DOT)["name"] == "live-state-pulse"
        page.emulate_media(reduced_motion="reduce")
        assert line.evaluate(_DOT) == _STILL
        page.emulate_media(reduced_motion="no-preference")

        # No key chooses, enters a value or undoes.
        writes = len(served.writes)
        page.locator(".decision-canvas h3").focus()
        for key in ("1", "2", "e", "u"):
            page.keyboard.press(key)
        _expect_nothing_to_choose(page)
        assert len(served.writes) == writes

        # A preparation reads the link: the options come where the line was.
        pill = _actions(page).get_by_role("button", name=re.compile("^Linked"))
        pill.focus()
        page.evaluate("() => window.scrollTo(0, 120)")
        at = page.evaluate("() => window.scrollY")
        page.evaluate(_WATCH_PANEL)
        served.view = _view(link)
        served.successor = _PREPARED_CASE
        _announce(page, "preparation")
        _announce(page, "library", _PREPARED_CASE)
        expect(page.get_by_role("radio", name=_PREPARED).first).to_be_visible()
        expect(page.locator(".link-pending")).to_have_count(0)
        expect(pill).to_have_text("Linked on Hardcover")
        expect(pill).to_be_focused()
        assert page.evaluate("() => window.scrollY") == at
        assert page.evaluate(_PANEL_FLASHED) is False
        page.evaluate("() => window.scrollTo(0, 0)")
        assert page.evaluate(_HEADER) == before
        query = parse_qs(urlsplit(page.url).query)
        assert (query["preview"], query["field"]) == ([_PREPARED_CASE], ["title"])
    finally:
        page.close()


@_WIDTHS
@pytest.mark.parametrize("held", ["radio", "button"])
def test_focus_in_the_options_goes_to_the_fields_name_as_a_live_change_hides_them(
    browser: Browser, width: int, held: str
) -> None:
    link = _current()
    served = _Served(view=_view(link))
    page = _open_waiting(browser, served, width)
    try:
        options = page.locator(".decision-canvas")
        control = (
            page.get_by_role("radio", name=_PROPOSED)
            if held == "radio"
            else options.get_by_role("button")
        ).first
        control.focus()
        expect(control).to_be_focused()
        at = page.evaluate("() => window.scrollY")
        # The link is changed elsewhere, such as in another tab.
        served.view = _view(_current(state="preparing"))
        served.pending = _pending(link)
        _announce(page, "case")
        expect(_waiting_line(page)).to_be_visible()
        name = options.locator("h3.decision-question")
        expect(name).to_have_text("Title")
        expect(name).to_be_focused()
        # Only a page grown too short for where the window was moves it.
        lowest = page.evaluate(
            "() => document.documentElement.scrollHeight - window.innerHeight"
        )
        at = min(at, lowest)
        assert page.evaluate("() => window.scrollY") == at

        # The new options come to the same field, whose name keeps the focus.
        served.view = _view(link)
        served.successor = _PREPARED_CASE
        _announce(page, "library", _PREPARED_CASE)
        expect(page.get_by_role("radio", name=_PREPARED).first).to_be_visible()
        expect(name).to_be_focused()
        assert page.evaluate("() => window.scrollY") == at
    finally:
        page.close()


@_WIDTHS
def test_new_options_for_a_work_the_owner_left_move_nothing(
    browser: Browser, width: int
) -> None:
    served = _Served(
        view=_view(_current(state="preparing")), pending=_pending(_current())
    )
    page = _open_waiting(browser, served, width)
    try:
        expect(_waiting_line(page)).to_be_visible()
        page.evaluate(
            """() => {
              history.pushState(null, '', '/library?lens=all&preview=case-3')
              dispatchEvent(new PopStateEvent('popstate'))
            }"""
        )
        heading = page.locator(".workspace-detail h2").first
        expect(heading).to_contain_text("Paper Moons over Larkspur Station")
        expect(page.locator(".field-filmstrip")).to_be_visible()
        focused = page.evaluate("() => (window.__held = document.activeElement) && 0")
        assert focused == 0
        at = page.evaluate("() => window.scrollY")
        served.view = _view(_current())
        served.successor = _PREPARED_CASE
        with page.expect_response("**/api/v1/library?*"):
            _announce(page, "library", _PREPARED_CASE)
        page.wait_for_timeout(500)
        expect(heading).to_contain_text("Paper Moons over Larkspur Station")
        assert parse_qs(urlsplit(page.url).query)["preview"] == ["case-3"]
        assert page.evaluate("() => document.activeElement === window.__held")
        assert page.evaluate("() => window.scrollY") == at
    finally:
        page.close()


@_WIDTHS
def test_a_waiting_work_says_paused_and_why_it_could_not_finish(
    browser: Browser, width: int
) -> None:
    served = _Served(
        view=_view(_current(state="preparing")), pending=_pending(_current())
    )
    page = _open_waiting(browser, served, width)
    try:
        line = _waiting_line(page)
        expect(line).to_have_text("Finding options for Dune from Hardcover…")
        served.paused = True
        _announce(page, "preparation")
        expect(line).to_have_text("Options will appear when preparation resumes.")
        assert line.evaluate(_DOT) == _STILL
        notice = page.evaluate(
            """() => {
              const probe = document.createElement('i')
              probe.style.color = 'var(--notice)'
              document.body.append(probe)
              const { color } = getComputedStyle(probe)
              probe.remove()
              return color
            }"""
        )
        assert line.evaluate("line => getComputedStyle(line).color") == notice
        title = page.locator(".field-filmstrip > button").filter(has_text="Title")
        expect(title).to_contain_text("Paused")
        _expect_nothing_to_choose(page)
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)

        served.paused = False
        served.view = _view(_current(state="preparation_failed"))
        served.pending = _pending(_current(), recovery=cast("str", _FAILED["recovery"]))
        served.preparation = _FAILED
        _announce(page, "preparation")
        _announce(page, "library")
        expect(line).to_have_text(
            "Preparation could not finish, so the book link is not used yet."
            " Check the source, then scan this library again."
        )
        assert line.evaluate(_DOT) == _STILL
        expect(title).to_contain_text("No options yet")
        _expect_nothing_to_choose(page)
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
    finally:
        page.close()


@_WIDTHS
def test_a_changed_and_a_withdrawn_link_each_say_what_is_being_found(
    browser: Browser, width: int
) -> None:
    emma = _current(provider="open_library", title="Emma", state="preparing")
    served = _Served(view=_view(emma), pending=_pending(emma))
    served.after_write = _view()
    served.pending_after_write = _pending(None)
    page = _open_waiting(browser, served, width)
    try:
        line = _waiting_line(page)
        expect(line).to_have_text("Finding options for Emma from Open Library…")
        # Changed elsewhere: the line names the new link.
        served.view = _view(_current(state="preparing"))
        served.pending = _pending(_current())
        _announce(page, "library")
        expect(line).to_have_text("Finding options for Dune from Hardcover…")
        # The pill still opens the link, and it can still be withdrawn.
        _actions(page).get_by_role("button", name=re.compile("^Linked")).click()
        dialog = _dialog(page)
        dialog.get_by_role("button", name="Withdraw the link", exact=True).click()
        dialog.get_by_role("button", name="Withdraw", exact=True).click()
        expect(line).to_have_text("Link withdrawn. Finding options again…")
        _expect_nothing_to_choose(page)
        served.successor = _PREPARED_CASE
        _announce(page, "library", _PREPARED_CASE)
        expect(page.get_by_role("radio", name=_PREPARED).first).to_be_visible()
    finally:
        page.close()


# Where a waiting field's heading and value start, and the rules about them.
_ANSWER = """(canvas) => {
  const section = canvas.querySelector('.link-pending-columns > section')
  const title = canvas.querySelector('h3').getBoundingClientRect()
  const style = getComputedStyle(section)
  return [
    ...['header strong', ':scope > div'].flatMap((part) => {
      const box = section.querySelector(part).getBoundingClientRect()
      return [box.left - title.left, box.top - title.top]
    }),
    style.borderTopWidth,
    style.borderBottomWidth,
    style.paddingLeft,
  ]
}"""


@_WIDTHS
def test_the_owners_answer_stays_and_what_automatic_chose_does_not(
    browser: Browser, width: int
) -> None:
    served = _Served(
        view=_view(_current(state="preparing")),
        pending=_pending(_current()),
        decided="publishedDate",
    )
    page = _open_waiting(browser, served, width)
    try:
        expect(_waiting_line(page)).to_be_visible()
        canvas = page.locator(".decision-canvas")
        answers: list[Any] = []
        for name, status, region in (
            ("Series", "Finding options", "Series current value"),
            ("Publication date", "Decided", "Publication date recorded outcome"),
        ):
            tab = page.locator(".field-filmstrip > button").filter(has_text=name)
            expect(tab).to_contain_text(status)
            tab.click()
            expect(canvas.get_by_role("heading", level=3)).to_have_text(name)
            expect(canvas.get_by_role("region", name=region)).to_be_visible()
            answers.append(canvas.evaluate(_ANSWER))
            expect(canvas.locator("button, a")).to_have_count(0)
            expect(_waiting_line(page)).to_have_text(
                "Finding options for Dune from Hardcover…"
            )
            assert page.evaluate(_NO_SIDEWAYS_SCROLL)
        # The owner's answer stands where a current value does.
        assert answers[0] == answers[1]
    finally:
        page.close()


_DIALOG_FITS = """() => {
  const dialog = document.querySelector('dialog.find-book-dialog')
  const body = dialog.querySelector('.find-book-body')
  const box = dialog.getBoundingClientRect()
  return {
    dialog: dialog.scrollWidth <= dialog.clientWidth,
    body: body.scrollWidth <= body.clientWidth,
    inside: box.left >= 0 && box.right <= window.innerWidth,
  }
}"""
_FITS = {"dialog": True, "body": True, "inside": True}


@pytest.mark.parametrize("width", [1440, 390], ids=["1440", "390"])
def test_the_confirmation_shows_both_running_times_and_what_each_scope_uses(
    browser: Browser, width: int
) -> None:
    def record(position: int, seconds: int, **overrides: Any) -> dict[str, Any]:
        difference = {
            "code": "runtime",
            "identifier": None,
            "language": None,
            "record": seconds,
            "work": 57_970,
        }
        return _card(
            position,
            isbn=None,
            asin="B0SYNE7P1K",
            narrators=["Ilsa Brandt"],
            runtime_seconds=seconds,
            contradictions=[difference],
            **overrides,
        )

    served = _Served(
        view=_view() | {"sources": _SOURCES[2:]},
        search=(
            200,
            _search(
                [
                    record(0, 58_200, scopes=["work", "recording"]),
                    record(
                        1,
                        43_200,
                        title="Dune Abridged",
                        scopes=["work"],
                        withheld=[{"scope": "recording", "reason": "runtime"}],
                    ),
                ]
            ),
        ),
        case_media_kind="m4b",
    )
    page = _page(browser, served, width)
    try:
        _open_case(page)
        dialog = _open_find(page)
        _search_now(dialog)
        confirm = dialog.get_by_role("region", name="Confirm the link")
        dialog.get_by_role("button", name="Choose Dune", exact=True).click()
        expect(confirm.locator(".find-book-differs li")).to_have_text(
            ["Your files run 16 h 6 min; this listing says 16 h 10 min."]
        )
        book = "This book uses the record’s title, series, and description."
        expect(confirm.locator(".find-book-withheld")).to_have_text(
            [
                book,
                "This recording also uses its subtitle, authors, narrators,"
                " publisher, language, and cover.",
            ]
        )
        scopes = confirm.get_by_role("group", name="Link as")
        expect(scopes.get_by_role("button")).to_have_text(
            ["This book", "This recording", "Back to results"]
        )
        assert page.evaluate(_DIALOG_FITS) == _FITS
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)

        # Past ten minutes the recording is withheld, with both times shown.
        scopes.get_by_role("button", name="Back to results").click()
        dialog.get_by_role("button", name="Choose Dune Abridged").click()
        expect(confirm.locator(".find-book-differs li")).to_have_text(
            ["Your files run 16 h 6 min; this listing says 12 h."]
        )
        expect(confirm.locator(".find-book-withheld")).to_have_text(
            [
                "This recording is not offered because its running time does not"
                " match this audiobook.",
                book,
            ]
        )
        expect(scopes.get_by_role("button")).to_have_text(
            ["This book", "Back to results"]
        )
        assert page.evaluate(_DIALOG_FITS) == _FITS
    finally:
        page.close()


_SCHEMES = pytest.mark.parametrize("scheme", ["light", "dark"], ids=["light", "dark"])


@_SCHEMES
def test_320_pixels_with_200_percent_text_reads_whole_in_the_header_confirmation_and_link(
    browser: Browser, scheme: str
) -> None:
    served = _Served()
    page = _page(browser, served, 320, 900, scheme)
    try:
        _open_case(page)
        set_root_text(page, "200%")
        expect(
            _actions(page).get_by_role("button", name="Find this book")
        ).to_be_visible()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), "header"
        dialog = _open_find(page)
        _search_now(dialog)
        expect(dialog.get_by_role("region", name="Results")).to_be_visible()
        dialog.get_by_role("button", name="Choose Dune", exact=True).click()
        expect(dialog.get_by_role("region", name="Confirm the link")).to_be_visible()
        assert page.evaluate(_DIALOG_FITS) == _FITS, "confirmation"
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), "confirmation"
    finally:
        page.close()

    served = _Served(view=_view(_current(state="waiting", retry_at=_RETRY_AT)))
    page = _page(browser, served, 320, 900, scheme)
    try:
        _open_case(page)
        set_root_text(page, "200%")
        pill = _actions(page).get_by_role(
            "button", name="Linked, waiting for Hardcover", exact=True
        )
        expect(pill).to_be_visible()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), "pill"
        pill.click()
        # The link view is read when the pill is pressed, so the dialog opens
        # once it answers.
        expect(_dialog(page).get_by_role("heading", name="Book link")).to_be_focused()
        assert page.evaluate(_DIALOG_FITS) == _FITS, "link view"
        _dialog(page).get_by_role("button", name="Withdraw the link").click()
        assert page.evaluate(_DIALOG_FITS) == _FITS, "withdraw question"
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), "withdraw question"
    finally:
        page.close()


@_SCHEMES
def test_320_pixels_with_200_percent_text_reads_whole_in_the_search_form_and_results(
    browser: Browser, scheme: str
) -> None:
    served = _Served()
    page = _page(browser, served, 320, 900, scheme)
    try:
        _open_case(page)
        set_root_text(page, "200%")
        dialog = _open_find(page)
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), "form"
        assert page.evaluate(_DIALOG_FITS) == _FITS, "form"
        _search_now(dialog)
        expect(dialog.get_by_role("region", name="Results")).to_be_visible()
        assert page.evaluate(_NO_SIDEWAYS_SCROLL), "results"
        assert page.evaluate(_DIALOG_FITS) == _FITS, "results"
    finally:
        page.close()


_FIELD_TAB_Y = """() => {
  const box = document.querySelector('.field-filmstrip').getBoundingClientRect()
  return box.top + window.scrollY
}"""


_HEADER_STATES = {
    "not-linked": (_view(), "Find this book"),
    "linked": (_view(_current()), "Linked on Hardcover"),
    "not-offered": (_view(offered=False), None),
}


def _field_tab_ys(
    browser: Browser,
    width: int,
    text: str = "",
    *,
    states: dict[str, tuple[dict[str, Any], str | None]] = _HEADER_STATES,
    title: str | None = None,
) -> dict[str, float]:
    measured: dict[str, float] = {}
    for name, (view, control) in states.items():
        page = _page(browser, _Served(view=view, case_title=title), width)
        try:
            _open_case(page)
            if text:
                set_root_text(page, text)
            actions = _actions(page)
            if control is None:
                expect(
                    actions.get_by_role("button", name="More for this work")
                ).to_be_visible()
                expect(actions.locator(".work-action-pill")).to_have_count(0)
                expect(
                    actions.get_by_role("button", name="Find this book")
                ).to_have_count(0)
            else:
                expect(
                    actions.get_by_role("button", name=control, exact=True)
                ).to_be_visible()
            page.evaluate("() => document.fonts.ready")
            measured[name] = page.evaluate(_FIELD_TAB_Y)
        finally:
            page.close()
    return measured


@pytest.mark.parametrize("width", [1440, 390], ids=["1440", "390"])
def test_the_field_tabs_stay_put_whether_the_work_is_linked_and_rise_only_when_not_offered(
    browser: Browser, width: int
) -> None:
    """Find this book and the pill that replaces it hold the tabs still. A work
    that is not offered has one action fewer, so its tabs may sit higher (at
    1440 the cohort's long case-1 title wraps three actions but not two), and
    never lower. Each state is the header's first and only one: the row says
    which, so nothing moves after load (#1477)."""
    measured = _field_tab_ys(browser, width)
    assert measured["linked"] == measured["not-linked"], measured
    assert measured["not-offered"] <= measured["not-linked"], measured


@pytest.mark.parametrize("width", [1280, 1100], ids=["1280", "1100"])
def test_a_long_link_pill_takes_no_width_from_an_ordinary_title(
    browser: Browser, width: int
) -> None:
    """The work actions' column is as wide whatever the link's state, so the
    longest pill, the notice-toned waiting one, wraps inside itself rather than
    narrowing an ordinary title and moving the field tabs (#1477)."""
    measured = _field_tab_ys(
        browser,
        width,
        states={
            "not-linked": _HEADER_STATES["not-linked"],
            "linked": _HEADER_STATES["linked"],
            "waiting": (
                _view(_current(provider="google_books", state="waiting")),
                "Linked, waiting for Google Books",
            ),
        },
        title="The Lighthouse Keeper's Daughter",
    )
    assert measured["waiting"] == measured["linked"] == measured["not-linked"], measured


# The pill's distance below the counts' numbers, how many lines it takes and
# the height of its target.
_PILL_UNDER_COUNTS = """() => {
  const pill = document.querySelector('.selected-work-diagnostics > .work-action-pill')
  const numbers = Array.from(document.querySelectorAll('.selected-work-status dd'))
  const box = pill.getBoundingClientRect()
  const style = getComputedStyle(pill)
  const text = box.height - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom)
  return {
    gap: box.top - Math.max(...numbers.map((number) => number.getBoundingClientRect().bottom)),
    lines: Math.round(text / parseFloat(style.lineHeight)),
    target: parseFloat(getComputedStyle(pill, '::after').height),
  }
}"""


_PILL_STATES = {
    "linked": _HEADER_STATES["linked"],
    "waiting": (
        _view(_current(provider="google_books", state="waiting")),
        "Linked, waiting for Google Books",
    ),
}


@pytest.mark.parametrize("state", list(_PILL_STATES))
@pytest.mark.parametrize(
    ("width", "text"),
    [(1440, ""), (1280, ""), (1024, ""), (1440, "150%")],
    ids=["1440", "1280", "1024", "1440-150%"],
)
def test_a_link_pill_keeps_a_gap_below_the_counts(
    browser: Browser, width: int, text: str, state: str
) -> None:
    """Beside the counts, a link pill never touches the Automatic number above
    it, in its usual state or its longest, also with enlarged text while the
    counts stay beside the title; beside an ordinary title, "Linked on
    Hardcover" takes one line at the default size, and every pill keeps a
    44px target (#2233)."""
    view, control = _PILL_STATES[state]
    page = _page(
        browser,
        _Served(view=view, case_title="The Lighthouse Keeper's Daughter"),
        width,
    )
    try:
        _open_case(page)
        expect(
            _actions(page).get_by_role("button", name=control, exact=True)
        ).to_be_visible()
        if text:
            set_root_text(page, text)
        page.evaluate("() => document.fonts.ready")
        measured = page.evaluate(_PILL_UNDER_COUNTS)
        assert measured["gap"] >= 4, measured
        assert measured["target"] >= 44, measured
        if state == "linked" and not text:
            assert measured["lines"] == 1, measured
    finally:
        page.close()


# Where the pill's own box sits in a header with no counts: its distance above
# the header's line, and from the header's middle and right edge.
_PILL_ALONE = """() => {
  const header = document.querySelector('.selected-work-header')
  const pill = header.querySelector('.selected-work-diagnostics .work-action-pill')
  const box = pill.getBoundingClientRect()
  const outer = header.getBoundingClientRect()
  const padding = parseFloat(getComputedStyle(header).paddingBottom)
  return {
    above: outer.bottom - box.bottom,
    padding,
    middle: (box.top + box.bottom) / 2 - (outer.top + outer.bottom - padding) / 2,
    right: outer.right - box.right,
    target: parseFloat(getComputedStyle(pill, '::after').height),
  }
}"""


@pytest.mark.parametrize("state", list(_PILL_STATES) + ["preparing"])
@pytest.mark.parametrize("width", [1440, 1280, 1100, 390])
def test_a_link_pill_keeps_clear_of_the_line_below_a_work_with_no_counts(
    browser: Browser, width: int, state: str
) -> None:
    """A work with nothing to decide has no counts, so its link pill stands
    alone: level with the title at the header's right on a wide window, and
    never against the line below it."""
    view, control = {
        **_PILL_STATES,
        "preparing": (_view(_current(state="preparing")), "Linked, preparing"),
    }[state]
    page = _page(browser, _Served(views={_NOT_MATCHED["item"]: view}), width)
    try:
        page.goto(_work_url(_NOT_MATCHED))
        expect(
            _actions(page).get_by_role("button", name=control, exact=True)
        ).to_be_visible()
        page.evaluate("() => document.fonts.ready")
        measured = page.evaluate(_PILL_ALONE)
        assert measured["above"] >= measured["padding"], measured
        assert measured["target"] >= 44, measured
        if width > 760:
            assert abs(measured["middle"]) <= 1, measured
            assert abs(measured["right"]) <= 1, measured
    finally:
        page.close()


_ACTION_COLUMNS = """() => {
  const left = (element) => element.getBoundingClientRect().left
  const counts = Array.from(document.querySelectorAll('.selected-work-status > div'), left)
  const actions = Array.from(
    document.querySelectorAll('.selected-work-diagnostics > :not(.sr-only)'),
    (element) => left(element.matches('.work-more') ? element.querySelector('button') : element),
  )
  return {counts, actions}
}"""


_ACTIONS_EDGE = """() => {
  const style = getComputedStyle(document.querySelector('.selected-work-diagnostics'))
  return {borderLeft: style.borderLeftWidth, paddingLeft: style.paddingLeft}
}"""


@pytest.mark.parametrize("width", [1440, 1280, 1200], ids=["1440", "1280", "1200"])
def test_enlarged_text_on_a_wide_window_draws_no_line_before_the_actions(
    browser: Browser, width: int
) -> None:
    """With 200% text the shell is under 50rem, so the header wraps its parts;
    the actions keep no line or indent at their left, whether they start a
    line or follow the counts, as in every other layout (#2071)."""
    page = _page(browser, _Served(), width)
    try:
        _open_case(page)
        set_root_text(page, "200%")
        expect(
            _actions(page).get_by_role("button", name="Find this book")
        ).to_be_visible()
        edge = page.evaluate(_ACTIONS_EDGE)
        assert edge == {"borderLeft": "0px", "paddingLeft": "0px"}, edge
        assert page.evaluate(_NO_SIDEWAYS_SCROLL)
    finally:
        page.close()


@pytest.mark.parametrize("width", [1440, 1280], ids=["1440", "1280"])
def test_the_work_actions_line_up_under_the_counts(
    browser: Browser, width: int
) -> None:
    """Beside the counts, Evidence starts where Needs you starts and Find this
    book, or the longest pill in its place, where Automatic starts (#2057)."""
    states = {
        "not-linked": _HEADER_STATES["not-linked"],
        "waiting": (
            _view(_current(provider="google_books", state="waiting")),
            "Linked, waiting for Google Books",
        ),
    }
    for name, (view, control) in states.items():
        page = _page(browser, _Served(view=view), width)
        try:
            _open_case(page)
            expect(
                _actions(page).get_by_role("button", name=control, exact=True)
            ).to_be_visible()
            page.evaluate("() => document.fonts.ready")
            columns = page.evaluate(_ACTION_COLUMNS)
            counts, actions = columns["counts"], columns["actions"]
            assert len(actions) == 3, (name, columns)
            assert abs(actions[0] - counts[0]) <= 0.5, (name, columns)
            assert abs(actions[1] - counts[1]) <= 0.5, (name, columns)
            assert page.evaluate(_NO_SIDEWAYS_SCROLL), name
        finally:
            page.close()


@_WIDTHS
@pytest.mark.parametrize("step", ["form", "results"])
def test_find_this_book_stays_open_when_the_same_work_gets_a_new_case(
    browser: Browser, width: int, step: str
) -> None:
    served = _Served()
    page = _open_waiting(browser, served, width)
    try:
        page.get_by_role("button", name="Find this book", exact=True).click()
        dialog = page.get_by_role("dialog", name="Find this book", exact=True)
        title = dialog.get_by_role("textbox", name="Title", exact=True)
        title.fill("A corrected title")
        if step == "results":
            dialog.get_by_role("button", name="Search", exact=True).click()
            expect(dialog.get_by_text("Dune Messiah", exact=True)).to_be_visible()
        served.successor = _PREPARED_CASE
        _announce(page, "library", _PREPARED_CASE)
        page.wait_for_url(re.compile(_PREPARED_CASE))
        expect(dialog).to_be_visible()
        if step == "form":
            expect(title).to_have_value("A corrected title")
        else:
            expect(dialog.get_by_text("Dune Messiah", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Close", exact=True).click()
        expect(
            page.get_by_role("button", name="Find this book", exact=True)
        ).to_be_focused()
    finally:
        page.context.close()
