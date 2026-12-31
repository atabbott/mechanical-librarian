from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Page, Route, expect, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from mechanical_librarian.application.reviewer_access import REVIEWER_ACCESS_VIEW_SCHEMA
from mechanical_librarian.interfaces.web.react_assets import (
    ReactAssetBundle,
    load_react_asset_bundle,
)
from tests.browser import fidelity_cohort
from tests.browser.cohort_page import (
    WRITES_OFF_CONSENT as _WRITES_OFF_CONSENT,
)
from tests.browser.cohort_page import (
    asset_type as _asset_type,
)
from tests.browser.cohort_page import (
    serve_cohort as _serve_cohort,
)
from tests.browser.fidelity_cohort import (
    BUILD_IDENTITY as _BUILD_IDENTITY,
)
from tests.browser.fidelity_cohort import (
    HOSTILE_TEXT as _HOSTILE,
)
from tests.browser.fidelity_cohort import (
    LIBRARY_PROGRESS_STATES,
    LONG_TITLE,
    TERMINAL_FAILURE_COPY,
    UNBROKEN_TITLE_SEGMENT,
    finished_preparation,
    rich_payload,
    synthetic_preview,
    synthetic_preview_key,
)
from tests.browser.text_size import set_root_text
from tests.support.cover_images import synthetic_image
from tests.support.page_measures import _FOCUSED, _POLICY_MID_WORD, _TWO_FRAMES
from tests.support.widened_text import _ROW_PROMISES, _WIDER_TEXT

# The outcome the review controller renders when a decision request is lost
# before any response, which is the only outcome an aborted request can reach.
_AMBIGUOUS_NOTICE = (
    "No answer came back. Check whether your choice was recorded before choosing again."
)
_ACTIVE_ELEMENT = """() => {
  const node = document.activeElement
  if (!node) return 'none'
  return [node.tagName, node.id || '-', node.className || '-'].join(' ')
}"""
# A decision request is dispatched from the activation handler itself, so it is
# observable in milliseconds whenever a handler ran at all. This window is far
# longer than that and far shorter than the locator timeout it protects, so it
# separates "no handler ran" from "the outcome rendered differently" without
# ever failing an activation that merely had not been serviced yet.
_LOST_ACTIVATION_MILLISECONDS = 5_000


def _wire_body(name: str) -> Any:
    """A captured server answer the browser decoder accepts."""
    path = Path(__file__).resolve().parents[2] / f"frontend/tests/wire/{name}.200.json"
    return json.loads(path.read_text(encoding="utf-8"))["body"]


_LABS_VIEW = _wire_body("get-reviewer-access-labs")


def _report(record: dict[str, object]) -> None:
    """Emit one diagnostic record on the only stream that survives the tier.

    `scripts/run_test_tier.py` redirects `sys.stdout` and `sys.stderr` to
    `os.devnull` around `pytest.main`, and `--capture=sys` replaces them again,
    so a diagnostic written to `sys.stderr` reaches nothing: the tier reports
    `report.longreprtext` alone and never the captured sections. Every record
    below existed for a failure no traceback could explain, so each one has to
    reach the same seam as the tier's own stall breadcrumb.
    """

    print(
        json.dumps(record, sort_keys=True, separators=(",", ":")),
        file=sys.__stderr__,
        flush=True,
    )


_CONTENT_OVERFLOW = """
(selector) => {
  const root = document.querySelector(selector);
  if (root === null) return null;
  let worst = 0;
  for (const node of [root, ...root.querySelectorAll('*')]) {
    const style = getComputedStyle(node);
    // Text kept for screen readers alone is clipped to nothing on purpose:
    // what it holds scrolls inside its one pixel and none of it is seen. Its
    // own box is still held inside its parent below.
    const unseen = style.position === 'absolute' &&
      style.clip === 'rect(0px, 0px, 0px, 0px)';
    if (!unseen) worst = Math.max(worst, node.scrollWidth - node.clientWidth);
    const box = node.getBoundingClientRect();
    const right = box.right - parseFloat(style.borderRightWidth || 0) -
      parseFloat(style.paddingRight || 0);
    for (const child of node.children)
      worst = Math.max(worst, Math.round(child.getBoundingClientRect().right - right));
  }
  return worst;
}
"""


def _fits_its_container(page: Page, selector: str, width: int) -> None:
    """Assert a section's content stays inside the box that holds it.

    Measured against the container rather than the document -- both what
    overflows a box and what sticks out past one -- because a document-level
    assertion only notices an overrun once it is already wider than the
    viewport. By then the layout has been wrong for many pixels; this is wrong
    at one. Whether it stays inside when the same text renders wider is proved
    against a real server in `test_live_updates_browser` (#641, #639).
    """
    overflow = page.evaluate(_CONTENT_OVERFLOW, selector)
    assert overflow is not None, f"{selector} is absent at {width}px"
    assert overflow <= 0, (
        f"{selector} overflows its container by {overflow}px at {width}px"
    )


def test_exact_built_shell_supports_every_direct_route_and_client_navigation() -> None:
    # The stage record is emitted from inside the browser context by
    # `report_stage` below, which is the only place the page is still
    # answerable. Anything that fails ahead of that carries its own message.
    _exercise_exact_built_shell_supports_every_direct_route_and_client_navigation(
        ["test-setup"]
    )


def _exercise_exact_built_shell_supports_every_direct_route_and_client_navigation(
    stage: list[str],
) -> None:
    root_value = os.environ.get("ML_REACT_ASSET_DIR")
    assert root_value is not None, "ML_REACT_ASSET_DIR is required"
    bundle = load_react_asset_bundle(Path(root_value or ""))
    assert isinstance(bundle, ReactAssetBundle)
    errors: list[str] = []
    documents = 0
    fail_activity_once = False
    activity_failures = 0
    policy_file_requests: list[str] = []
    transition_failures = 0
    ambiguous_decisions = 0
    fail_policy_persistently = False
    description_mode = False
    return_failed_mode = False
    consent_payloads: list[object] = []
    return_automatic_requests = 0
    connection_state = "paused"
    genres_reappeared = False
    failed_requests: list[tuple[str, str, str | None]] = []

    def fulfill(route: Route) -> None:
        nonlocal activity_failures, ambiguous_decisions, documents, transition_failures
        nonlocal connection_state, genres_reappeared, return_automatic_requests
        parsed = urlsplit(route.request.url)
        path = parsed.path
        if (
            path.startswith("/api/v1/review-cases/")
            and "/cover-considerations/" in path
            and "/images/" in path
        ):
            route.fulfill(
                status=200,
                content_type="image/png",
                body=synthetic_image("PNG", (120, 180)),
            )
            return
        if path == "/api/v1/library/cover":
            key = synthetic_preview_key(path, parsed.query)
            assert key is not None, route.request.url
            route.fulfill(
                status=200, content_type="image/png", body=synthetic_preview(key)
            )
            return
        if path.startswith("/api/v1/"):
            if path == "/api/v1/reviewer-access" and route.request.method == "GET":
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "schema_version": REVIEWER_ACCESS_VIEW_SCHEMA,
                            "revision": 1,
                            "mapping": {
                                "engine": "openrouter",
                                "model": "synthetic/cover-reviewer",
                            },
                            "description_mapping": None,
                            "description_metadata": None,
                            "cover_metadata": None,
                            "cost_evidence": {
                                "models": [],
                            },
                            "description": None,
                            "openrouter_key_configured": True,
                            "openrouter": {
                                "engine": "openrouter",
                                "state": "configured",
                                "reason": None,
                                "model": "synthetic/cover-reviewer",
                                "tier": None,
                            },
                            "recommendations": [],
                            "candidates": [],
                            "free_tier_caveat": "Synthetic reviewer capability.",
                            "data_use_caveat": "Synthetic cover evidence only.",
                            "taste_mapping": None,
                            "taste_metadata": None,
                            "taste_daily_requests": 8,
                            "taste_recommendations": ["anthropic/claude-sonnet-5.5"],
                            "judge_mapping": None,
                            "judge_metadata": None,
                            "judge_daily_requests": 5000,
                            "judge_recommendations": ["openai/gpt-6-luna"],
                            "cover_daily_requests": 5000,
                            "description_daily_requests": 5000,
                        }
                    ),
                )
                return
            if path == "/api/v1/reviewer-access/labs" and route.request.method == "GET":
                # No lab key and no task on a lab, at the OpenRouter view's
                # revision, so the two reviewer views agree (#2056).
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({**_LABS_VIEW, "revision": 1}),
                )
                return
            if path == "/api/v1/appearance":
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"reduced_motion": "follow_system"}),
                )
                return
            if path == "/api/v1/review-cases/missing-case":
                route.fulfill(
                    status=404,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "error": {"code": "not_found"},
                            "schema_version": "review-error-v1",
                        }
                    ),
                )
                return
            if path.endswith("/decisions") and route.request.method == "POST":
                ambiguous_decisions += 1
                route.abort("failed")
                return
            if path.endswith("/return-to-automatic") and route.request.method == "POST":
                return_automatic_requests += 1
                route.fulfill(status=204, body="")
                return
            if path in ("/api/v1/updates", "/api/v1/library/visit"):
                # No stream is available in this stubbed cohort. A 204 closes
                # EventSource without successful opens or resource-error noise;
                # the client retains its degraded fallback and explicit retries.
                # Library's visit post is answered the same way (#1351).
                route.fulfill(status=204, body="")
                return
            if path == "/api/v1/session/logout":
                route.fulfill(
                    status=204, headers={"x-ml-build-identity": "c" * 64}, body=""
                )
                return
            if (
                path == "/api/v1/review-preparation/primary/check-connection"
                and route.request.method == "POST"
            ):
                connection_state = "recovered"
                recovered_payload = cast(
                    "dict[str, object]", rich_payload("/api/v1/review-preparation")
                )
                conditions = cast(
                    "list[dict[str, object]]", recovered_payload["connections"]
                )
                conditions[0] = {
                    **conditions[0],
                    "state": "recovered",
                    "affected": 0,
                    "updated_at": 2,
                    "next_check_at": None,
                }
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(recovered_payload),
                )
                return
            if path == "/api/v1/activity/consent" and route.request.method == "POST":
                consent_payloads.append(route.request.post_data_json)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(rich_payload("/api/v1/activity")),
                )
                return
            if path.startswith("/api/v1/activity/") and path.endswith("/transitions"):
                if transition_failures == 0:
                    transition_failures += 1
                    route.fulfill(status=503, body="")
                    return
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(rich_payload(route.request.url)),
                )
                return
            payload = rich_payload(route.request.url)
            if path == "/api/v1/activity":
                # One page shows no pager, so the ledger reads as three pages
                # and the target-size sweep below has a pager to measure.
                ledger = cast("dict[str, Any]", payload)["ledger"]
                ledger |= {"page_count": 3, "total": 3 * ledger["page_size"]}
            if genres_reappeared and path == "/api/v1/review-cases/case-1":
                detail = cast("dict[str, object]", payload)
                fields = cast("list[dict[str, object]]", detail["fields"])
                genres = next(
                    field for field in fields if field["destination"] == "genres"
                )
                genres["current"] = {
                    "destination": "genres",
                    "state": "value",
                    "value": ["Updated genre"],
                    "formatted": None,
                }
            if path == "/api/v1/review-preparation" and connection_state != "paused":
                preparation = cast("dict[str, object]", payload)
                conditions = cast("list[dict[str, object]]", preparation["connections"])
                conditions[0] = {
                    **conditions[0],
                    "state": connection_state,
                    "affected": 0
                    if connection_state == "recovered"
                    else conditions[0]["affected"],
                    "updated_at": 2,
                    "next_check_at": None,
                }
            if return_failed_mode and path == "/api/v1/review-cases/case-4":
                # The requested checks finished with failures: the hold stays
                # and the case offers the request again (#1755).
                held_case = cast("dict[str, object]", payload)
                for held_field in cast("list[dict[str, object]]", held_case["fields"]):
                    if held_field["manual_hold"]:
                        held_field["manual_return_failed"] = True
            if description_mode and path == "/api/v1/review-cases/case-1":
                detail = cast("dict[str, object]", payload)
                fields = cast("list[dict[str, object]]", detail["fields"])
                description = (
                    "First retained paragraph.\n\nSecond retained paragraph. " * 12
                )
                fields[0] = {
                    **fields[0],
                    "destination": "description",
                    "current": {
                        "destination": "description",
                        "state": "value",
                        "value": description,
                        "formatted": None,
                    },
                    "proposed_values": [
                        {"kind": "synthetic", "value": description + "Alternative."}
                    ],
                    "proposed_formatted": [None],
                    "choice_contexts": [
                        fields[0]["choice_contexts"][0],
                        fields[0]["choice_contexts"][1],
                    ],
                }
            route.fulfill(
                # The server answers a saved policy snapshot 201 Created, the
                # one status the browser decodes for it.
                status=201 if path == "/api/v1/metadata-policy/drafts" else 200,
                content_type="application/json",
                body=json.dumps(payload),
            )
            return
        prefix = "/assets/review-app/"
        if path.startswith(prefix):
            relative = path.removeprefix(prefix)
            if "PolicyPage-" in relative:
                policy_file_requests.append(route.request.resource_type)
            if (
                fail_activity_once
                and "ActivityPage-" in relative
                and activity_failures == 0
            ):
                activity_failures += 1
                route.fulfill(status=503, body="")
                return
            if fail_policy_persistently and "PolicyPage-" in relative:
                route.fulfill(status=503, body="")
                return
            route.fulfill(
                status=200,
                content_type=_asset_type(relative),
                body=bundle.read(relative),
            )
            return
        if route.request.resource_type == "document":
            documents += 1
            shell = (
                bundle.read(bundle.entry)
                .decode("utf-8")
                .replace(
                    "<body>",
                    f'<body data-build-identity="{_BUILD_IDENTITY}" data-csrf-token="{"b" * 32}">',
                )
            )
            route.fulfill(
                status=200,
                content_type="text/html",
                headers={
                    "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
                },
                body=shell,
            )
            return
        route.fulfill(status=404, body="")

    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        # Closed on the failing path too, so a failure tears the browser down
        # the same way a pass does and its teardown output stays comparable.
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 390, "height": 844})
        capture_directory = os.environ.get("ML_VISUAL_CAPTURE_DIR")

        def capture_visual_proof(name: str) -> None:
            if capture_directory is None:
                return
            output = Path(capture_directory)
            output.mkdir(parents=True, exist_ok=True)
            viewport = page.viewport_size
            try:
                for scheme in ("light", "dark"):
                    control = "Use dark mode" if scheme == "dark" else "Use light mode"
                    if page.get_by_role("button", name=control).count():
                        page.get_by_role("button", name=control).click()
                    expect(page.locator("html")).to_have_attribute("data-theme", scheme)
                    page.evaluate(
                        """() => new Promise(resolve => requestAnimationFrame(() =>
                            requestAnimationFrame(resolve)))"""
                    )
                    page.emulate_media(reduced_motion="reduce")
                    for width, height, size in (
                        (1440, 900, "desktop"),
                        (900, 900, "medium"),
                        (390, 844, "compact"),
                    ):
                        page.set_viewport_size({"width": width, "height": height})
                        if name == "activity-progress":
                            expect(
                                page.get_by_role("region", name="Source retries")
                                .get_by_text("Waiting to retry", exact=True)
                                .locator("..")
                            ).to_contain_text(
                                "Priority: needs a second source, general retry"
                            )
                            assert page.evaluate(
                                "() => document.documentElement.scrollWidth <= window.innerWidth"
                            )
                        assert page.evaluate(
                            """() => {
                                const probe = document.createElement('span')
                                probe.style.color = 'var(--ink)'
                                document.body.append(probe)
                                const ink = getComputedStyle(probe).color
                                probe.remove()
                                return [...document.querySelectorAll('h1, h2')]
                                  .every(heading => getComputedStyle(heading).color === ink)
                            }"""
                        )
                        page.screenshot(
                            path=str(output / f"{name}-{size}-{scheme}.png"),
                            full_page=True,
                        )
            finally:
                page.emulate_media(color_scheme="light", reduced_motion="no-preference")
                if page.get_by_role("button", name="Use light mode").count():
                    page.get_by_role("button", name="Use light mode").click()
                if viewport is not None:
                    page.set_viewport_size(viewport)

        # A control that runs past the Works rail is invisible without moving
        # the whole document, so `document.scrollWidth` never reports it. Every
        # control is measured against its own container's content box instead.
        def overrunning_rail_controls() -> list[list[object]]:
            return cast(
                "list[list[object]]",
                page.evaluate(
                    """() => {
                    const rail = document.querySelector('.library-works')
                    // A silent [] for a missing rail would make this assertion
                    // pass without measuring anything.
                    if (!rail) return [['.library-works', 'is missing', 0, 0, 0, 0]]
                    const lensControls = [...rail.querySelectorAll('.lenses, .library-lens-picker')]
                    if (!lensControls.length) return [['lenses', 'are missing', 0, 0, 0, 0]]
                    // A selected compact work intentionally hides the whole index.
                    if (!rail.getClientRects().length) return []
                    const box = rail.getBoundingClientRect()
                    const style = getComputedStyle(rail)
                    const left = box.left + parseFloat(style.paddingLeft)
                    const right = box.right - parseFloat(style.paddingRight)
                    // Lenses scroll sideways inside their own row, so the row,
                    // not each lens, must stay within the panel's border.
                    const lensControl = lensControls.find(node => node.getClientRects().length)
                    const lenses = lensControl?.getBoundingClientRect()
                    const lensOverrun = !lenses || lenses.left < box.left || lenses.right > box.right
                        ? [['lenses', 'overrun the panel', 0, 0, 0, 0]] : []
                    return lensOverrun.concat([...rail.querySelectorAll(
                        `.library-search input, .library-search button,
                         .library-pager button, .library-work-title,
                         .library-work-author, .library-work-origin,
                         .library-works-heading > *`)]
                        .map(node => [node, node.getBoundingClientRect()])
                        .filter(([, r]) => r.width > 0 &&
                            (r.left < left - 0.5 || r.right > right + 0.5))
                        .map(([node, r]) => [node.className || node.tagName,
                            (node.textContent || '').trim().slice(0, 28),
                            Math.round(r.left), Math.round(r.right),
                            Math.round(left), Math.round(right)]))
                    }"""
                ),
            )

        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "console",
            lambda message: (
                errors.append(message.text) if message.type == "error" else None
            ),
        )
        page.on(
            "requestfailed",
            lambda request: failed_requests.append(
                (request.method, request.url, request.failure)
            ),
        )

        def observed_state() -> dict[str, object]:
            # Read defensively: this only ever runs while a failure is already
            # being reported, and a closed target must not replace the real
            # error with a second one raised from the diagnostic itself.
            state: dict[str, object] = {}
            for name, read in (
                ("live_regions", lambda: page.locator("p[role]").all_inner_texts()),
                ("active_element", lambda: page.evaluate(_ACTIVE_ELEMENT)),
                ("url", lambda: page.url),
            ):
                try:
                    state[name] = read()
                except Exception as unreadable:  # noqa: BLE001 - diagnostic only
                    state[name] = f"unreadable: {type(unreadable).__name__}"
            return state

        def report_stage(
            failure: type[BaseException] | None,
            _value: BaseException | None,
            _traceback: object,
        ) -> None:
            if failure is not None:
                _report(
                    {
                        "schema": "protected-browser-failure-stage-v1",
                        "stage": stage[0],
                        **observed_state(),
                    }
                )

        # Unwinds before the Playwright context it was pushed inside, so the
        # page is still answerable when the record is taken. Reporting from
        # outside that context reaches a stopped driver and can only say the
        # interface was unreadable.
        stack.push(report_stage)

        def decide(site: str, expected: int, activate: Callable[[], None]) -> None:
            """Activate one decision control and await its ambiguous-outcome notice.

            The notice can only appear once the decision request has actually
            been dispatched, so a lost activation and a wrong rendered outcome
            are indistinguishable from a bare wait on the notice: both report
            only that the text never became visible. Establish the request
            first, so the failure names which of the two happened and carries
            the state that explains it. A lost activation is the defect this
            case exists to catch, so it is reported and never recovered from.
            """
            stage[0] = f"ambiguous-decision:{site}"
            started = time.monotonic()
            activate()
            if ambiguous_decisions < expected:
                try:
                    page.wait_for_event(
                        "requestfailed",
                        predicate=lambda request: request.method == "POST",
                        timeout=_LOST_ACTIVATION_MILLISECONDS,
                    )
                except PlaywrightTimeoutError:
                    pass
            if ambiguous_decisions < expected:
                # The activation reached no handler, so nothing can render the
                # notice and waiting for it can only spend the locator timeout.
                # Fail here instead, carrying the state that says so: repeating
                # the activation would recover the exact defect this covers.
                state = observed_state()
                _report(
                    {
                        "schema": "protected-browser-lost-activation-v1",
                        "site": site,
                        "observed_decision_requests": ambiguous_decisions,
                        "expected_decision_requests": expected,
                        **state,
                    }
                )
                raise AssertionError(
                    f"The {site} activation reached no handler: no decision "
                    f"request was dispatched within "
                    f"{_LOST_ACTIVATION_MILLISECONDS} ms, so the ambiguous "
                    f"outcome it should report can never be rendered and "
                    f"awaiting that notice could only spend the locator "
                    f"timeout. Observed {ambiguous_decisions} decision "
                    f"requests, expected {expected}; focus was on "
                    f"{state['active_element']!r}, not the control the "
                    f"activation targeted."
                )
            dispatched = time.monotonic()
            try:
                page.get_by_text(_AMBIGUOUS_NOTICE, exact=True).wait_for()
            except PlaywrightTimeoutError:
                _report(
                    {
                        "schema": "protected-browser-ambiguous-decision-v1",
                        "site": site,
                        "observed_decision_requests": ambiguous_decisions,
                        "expected_decision_requests": expected,
                        "failed_decision_requests": [
                            url
                            for method, url, _ in failed_requests
                            if method == "POST"
                        ],
                        **observed_state(),
                    }
                )
                raise
            assert ambiguous_decisions == expected
            # Recorded on the passing run too. A timeout says only that the
            # notice never arrived; what separates a step that is drifting
            # towards its ceiling from one that was never going to arrive is
            # how long the same step normally takes, and that is knowable only
            # from the runs that succeed.
            settled = time.monotonic()
            _report(
                {
                    "schema": "protected-browser-decision-timing-v1",
                    "site": site,
                    "dispatch_milliseconds": round((dispatched - started) * 1000),
                    "notice_milliseconds": round((settled - dispatched) * 1000),
                }
            )

        page.route("**/*", fulfill)
        routes = (
            ("/library?lens=all", "Works"),
            (
                "/review/case-1?field=title&subview=evidence",
                "Evidence",
            ),
            ("/policy?section=identity", "Library policy"),
            ("/policy?section=publication", "Library policy"),
            ("/policy?section=curation", "Library policy"),
            ("/policy?section=unsupported", "Library policy"),
            ("/activity", re.compile(r"^Activity$")),
        )
        for path, heading in routes:
            stage[0] = f"direct-route:{path}"
            fail_activity_once = path == "/activity"
            before_entry = documents
            response = page.goto(f"https://react-platform.invalid{path}")
            assert response is not None
            assert response.status == 200
            if heading is not None:
                page.get_by_role("heading", name=heading).wait_for()
            if path in {
                "/library?lens=all",
                "/activity",
            }:
                page.get_by_text(
                    "Library connection failed", exact=True
                ).first.wait_for()
                notice = page.get_by_label("Library connection", exact=True)
                check = notice.get_by_role("button", name="Check connection again")
                expect(check).to_be_visible()
                expect(notice).to_contain_text("Library connection failed")
                # The time is its own quiet region inside the polite notice
                # (#2186).
                expect(notice.locator('[aria-live="off"]')).to_have_text(
                    "Automatic check due now."
                )
                if path == "/activity":
                    # The notice says it; the status panel adds no heading or
                    # paragraph of its own (#1765).
                    # The source recovery list below keeps its own lines.
                    expect(page.locator(".cm-activity-status h2")).to_have_count(0)
                    expect(page.locator(".cm-activity-status-copy > p")).to_have_count(
                        0
                    )
                assert "primary" not in notice.inner_text()
                assert "http" not in notice.inner_text()
                for width, expected_columns in (
                    (1440, 3),
                    (1025, 3),
                    (1024, 2),
                    (761, 2),
                    (760, 1),
                    (390, 1),
                ):
                    page.set_viewport_size({"width": width, "height": 844})
                    assert expected_columns == len(
                        notice.evaluate(
                            "node => getComputedStyle(node).gridTemplateColumns.split(' ')"
                        )
                    )
                    assert (
                        page.evaluate("() => document.documentElement.scrollWidth")
                        <= width
                    )
                    if path != "/activity":
                        assert check.evaluate(
                            "node => { const box = node.getBoundingClientRect(); "
                            "const top = document.elementFromPoint(box.x + box.width / 2, "
                            "box.y + box.height / 2); return top === node || node.contains(top); }"
                        )
                    # The masthead now carries a status message whose width is
                    # its text, and this cohort's stream ends immediately, so
                    # the degraded notice is present on every route here.
                    # The masthead now carries a status message whose width
                    # is its text, and this cohort's stream ends at once, so
                    # the degraded notice is present on every route here. The
                    # row it sits in is measured with the text enlarged; the
                    # masthead around it is measured as installed.
                    # The masthead now carries a status message whose width
                    # is its own text, and this cohort's stream ends at once,
                    # so the degraded notice is present on every route here.
                    _fits_its_container(page, ".shell-status", width)
                    _fits_its_container(page, ".shell-actions", width)
                    _fits_its_container(page, ".masthead", width)
                for width in (1440, 900, 390):
                    page.set_viewport_size({"width": width, "height": 900})
                    set_root_text(page, "200%")
                    _fits_its_container(page, ".connection-notice", width)
                    set_root_text(page, "")
                if path == "/library?lens=all":
                    check.click()
                    page.get_by_text(
                        "Library connection recovered", exact=True
                    ).wait_for()
                    recovered = page.get_by_label("Library connection", exact=True)
                    capture_visual_proof("connection-recovered")
                    for width in (1440, 900, 390):
                        page.set_viewport_size({"width": width, "height": 900})
                        set_root_text(page, "200%")
                        _fits_its_container(page, ".connection-notice", width)
                        set_root_text(page, "")
                    recovered.get_by_role("button", name="Dismiss").click()
                    expect(recovered).to_have_count(0)

                    page.goto("https://react-platform.invalid/library?lens=all")
                    page.get_by_label("Library controls").wait_for()
                    expect(
                        page.get_by_label("Library connection", exact=True)
                    ).to_have_count(0)

                    connection_state = "paused"
                    page.goto("https://react-platform.invalid/library?lens=all")
                    page.get_by_label("Library controls").wait_for()
                    page.get_by_text(
                        "Library connection failed", exact=True
                    ).first.wait_for()
                    # These two fresh documents prove recovered state is not
                    # restored after a restart; keep the route's navigation
                    # accounting scoped to its original direct entry.
                    before_entry += 2
            if path.startswith("/policy"):
                section = path.rsplit("=", 1)[-1]
                expect(
                    page.locator(
                        "#policy-heading"
                        if section == "identity"
                        else f"#policy-{section}"
                    )
                ).to_be_focused()
                expect(
                    page.get_by_role("combobox", name="Policy section")
                ).to_have_text(
                    "Additional fields" if section == "unsupported" else section.title()
                )
                expect(
                    page.get_by_role("navigation", name="Policy chapters")
                ).to_be_hidden()
                assert page.url.endswith(path), f"{path} restored as {page.url}"
                if section == "unsupported":
                    # The setting note wraps whole and never pushes an
                    # option past its card's clipped edge (#1013).
                    flag = page.get_by_role("region", name="Explicit-content flag")
                    note = flag.locator(".cm-policy-control-heading small")
                    expect(note).to_have_text("Automatic not offered")
                    options = flag.get_by_role(
                        "group", name="Explicit-content flag setting"
                    ).get_by_role("button")
                    expect(options).to_have_count(3)
                    for width in (1440, 1024, 768, 390, 320):
                        page.set_viewport_size({"width": width, "height": 844})
                        assert note.evaluate(
                            "node => node.scrollWidth <= node.clientWidth"
                        ), f"setting note truncated at {width}px"
                        _fits_its_container(
                            page,
                            ".cm-policy-field:has(.cm-policy-control-heading small)",
                            width,
                        )
                        for option in options.all():
                            assert option.evaluate(
                                """node => { const box = node.getBoundingClientRect();
                                for (let a = node.parentElement; a; a = a.parentElement) {
                                  if (getComputedStyle(a).overflowX === 'visible') continue;
                                  const edge = a.getBoundingClientRect();
                                  if (box.left < edge.left - 0.5 || box.right > edge.right + 0.5)
                                    return false;
                                }
                                return true; }"""
                            ), f"{option.inner_text()} clipped at {width}px"
                    page.set_viewport_size({"width": 390, "height": 844})
            assert page.evaluate("() => document.documentElement.scrollWidth") <= 390
            # The one image a page may hold is a work's retained cover mark
            # (#1290); hostile text never becomes markup.
            assert (
                page.locator(
                    "img:not(.library-book-mark.has-cover > img), script:not([src])"
                ).count()
                == 0
            )
            assert page.evaluate("() => window.__metadataExecuted") is None
            if path == "/activity":
                stage[0] = "activity:compact-initial-geometry"
                expect(page.locator(".cm-page-heading")).to_be_focused()
                page.get_by_role("button", name="Progress", exact=True).click()
                recovery = page.get_by_role("region", name="Source retries")
                expected_recovery = {
                    "Waiting to retry": "2 sources",
                    "Checking the source": "1 source",
                    "Retrying": "3 works",
                    "Recovered": "1 source",
                    "Needs a settings change": "2 sources",
                    "No automatic retry remains": "1 source",
                }
                for label, units in expected_recovery.items():
                    row = recovery.get_by_text(label, exact=True).locator("..")
                    expect(row).to_contain_text(units)
                expect(
                    recovery.get_by_text("Waiting to retry", exact=True).locator("..")
                ).to_contain_text("Priority: needs a second source, general retry")
                recovery_text = recovery.inner_text().lower()
                for forbidden in (
                    "provider_",
                    "query=",
                    "authorization:",
                    "bearer ",
                    "payload",
                    "/private/",
                    "x-api-key",
                    "missing_corroboration",
                    "zero_provider_evidence",
                    "settleable_disagreement",
                    "blanket_scan",
                ):
                    assert forbidden not in recovery_text
                assert (
                    recovery.get_by_role("button", name="Retry", exact=False).count()
                    == 0
                )
                capture_visual_proof("activity-progress")
                page.get_by_role("button", name="Events", exact=True).click()
                activity_ledger = page.locator(".cm-activity-ledger")
                prior_viewport = page.viewport_size
                assert prior_viewport is not None

                def assert_compact_activity_priority(
                    state: str, ledger=activity_ledger
                ) -> None:
                    page.set_viewport_size({"width": 320, "height": 844})
                    assert page.viewport_size == {"width": 320, "height": 844}
                    page.evaluate("() => window.scrollTo(0, 0)")
                    heading = page.locator(".cm-page-heading")
                    # Compact reading order stays in document order: title,
                    # view switch, then current status, without overlap.
                    header_boxes = heading.locator(":scope > *").evaluate_all(
                        "nodes => nodes.map(node => { const b = node.getBoundingClientRect(); return {top: b.top, bottom: b.bottom}; })"
                    )
                    assert len(header_boxes) == 3
                    assert header_boxes[0]["bottom"] <= header_boxes[1]["top"]
                    assert header_boxes[1]["bottom"] <= header_boxes[2]["top"]
                    ledger_heading = ledger.locator(".cm-activity-ledger-heading")
                    controls = ledger.locator(".cm-activity-tools")
                    filters = controls.locator(".cm-activity-filters")
                    first_row = ledger.locator("article").first
                    notice = page.get_by_label("Library connection", exact=True)
                    for locator in (
                        heading,
                        ledger_heading,
                        controls,
                        filters,
                        first_row,
                        notice,
                    ):
                        expect(locator).to_be_visible()
                    heading_box = heading.bounding_box()
                    ledger_heading_box = ledger_heading.bounding_box()
                    controls_box = controls.bounding_box()
                    first_row_box = first_row.bounding_box()
                    notice_box = notice.bounding_box()
                    brand_box = page.locator(".brand").bounding_box()
                    actions_box = page.locator(".shell-actions").bounding_box()
                    primary_navigation = page.get_by_role(
                        "navigation", name="Primary workspace"
                    )
                    navigation_box = primary_navigation.bounding_box()
                    settings_box = primary_navigation.get_by_role(
                        "link", name="Settings", exact=True
                    ).bounding_box()
                    assert (
                        heading_box is not None
                        and ledger_heading_box is not None
                        and controls_box is not None
                        and first_row_box is not None
                        and notice_box is not None
                        and brand_box is not None
                        and actions_box is not None
                        and navigation_box is not None
                        and settings_box is not None
                    )
                    assert primary_navigation.get_by_role("link").all_inner_texts() == [
                        "Library",
                        "Policy",
                        "Activity",
                        "Settings",
                    ]
                    assert settings_box["width"] >= 44
                    assert settings_box["height"] >= 44
                    assert navigation_box["y"] >= max(
                        brand_box["y"] + brand_box["height"],
                        actions_box["y"] + actions_box["height"],
                    )
                    assert navigation_box["x"] <= settings_box["x"]
                    assert settings_box["x"] + settings_box["width"] <= (
                        navigation_box["x"] + navigation_box["width"]
                    )
                    # A connection that needs the owner's attention comes
                    # first even on a narrow phone. The history still fits
                    # its window once the owner reaches it.
                    assert (
                        heading_box["y"]
                        < notice_box["y"]
                        < ledger_heading_box["y"]
                        < controls_box["y"]
                        < first_row_box["y"]
                    ), state
                    assert notice_box["y"] >= 0, state
                    assert notice_box["y"] + notice_box["height"] <= 844, state
                    ledger_heading.evaluate(
                        "node => node.scrollIntoView({block: 'start'})"
                    )
                    first_row_box = first_row.bounding_box()
                    assert first_row_box is not None
                    assert (
                        min(first_row_box["y"] + first_row_box["height"], 844)
                        - max(first_row_box["y"], 0)
                        >= 24
                    ), state
                    first_time_box = first_row.locator("time").bounding_box()
                    assert first_time_box is not None
                    assert 0 <= first_time_box["y"], state
                    assert first_time_box["y"] + first_time_box["height"] <= 844, state
                    assert filters.evaluate(
                        "node => node.scrollWidth > node.clientWidth"
                    ), state
                    filters_box = filters.bounding_box()
                    assert filters_box is not None and filters_box["height"] <= 48, (
                        state
                    )
                    assert filters.evaluate(
                        """node => {
                          const parent = node.parentElement;
                          if (parent === null) return false;
                          const rail = node.getBoundingClientRect();
                          const tools = parent.getBoundingClientRect();
                          return rail.left >= tools.left && rail.right <= tools.right;
                        }"""
                    ), state
                    chips = filters.get_by_role("button")
                    assert chips.count() == 5, state
                    assert (
                        filters.locator("button[aria-pressed='true']").count() == 1
                    ), state
                    for index in range(chips.count()):
                        chip_box = chips.nth(index).bounding_box()
                        assert (
                            chip_box is not None
                            and min(chip_box["width"], chip_box["height"]) >= 44
                        ), state
                    chips.first.focus()
                    for _ in range(chips.count() - 1):
                        page.keyboard.press("Tab")
                    expect(chips.last).to_be_focused()
                    assert filters.evaluate(
                        """node => {
                          const last = node.querySelector('button:last-child');
                          if (last === null) return false;
                          const rail = node.getBoundingClientRect();
                          const chip = last.getBoundingClientRect();
                          return chip.right > rail.left && chip.left < rail.right;
                        }"""
                    ), state
                    assert chips.last.evaluate(
                        """node => {
                          const style = getComputedStyle(node);
                          return style.outlineStyle === 'solid' &&
                            parseFloat(style.outlineWidth) >= 3 &&
                            parseFloat(style.outlineOffset) <= 0;
                        }"""
                    ), state
                    # The ledger heading stands alone, without a caption (#1765).
                    expect(
                        ledger.get_by_text(
                            "One record for review decisions, policy changes, safeguards, writes, and verification.",
                            exact=True,
                        )
                    ).to_have_count(0)
                    expect(ledger.get_by_text("Date range", exact=True)).to_be_visible()
                    expect(
                        controls.get_by_role("searchbox", name="Search activity")
                    ).to_be_visible()
                    assert page.evaluate(
                        "() => document.documentElement.scrollWidth <= 320"
                    ), state

                try:
                    assert_compact_activity_priority("paused")
                    for connection_state in ("checking",):
                        page.reload()
                        page.get_by_role(
                            "heading", name="Events", exact=True
                        ).wait_for()
                        assert_compact_activity_priority(connection_state)
                    connection_state = "paused"
                    page.reload()
                    page.get_by_role("heading", name="Events", exact=True).wait_for()
                    page.get_by_label("Library connection", exact=True).get_by_role(
                        "button", name="Check connection again"
                    ).click()
                    page.get_by_text(
                        "Library connection recovered", exact=True
                    ).wait_for()
                    assert_compact_activity_priority("recovered")
                finally:
                    page.set_viewport_size(prior_viewport)
                for work, label in (
                    ("Equal automatic title", "No change needed"),
                    ("Synthetic completed cover advice", "Cover review completed"),
                    ("Synthetic unavailable cover advice", "Cover review unavailable"),
                    ("Synthetic failed cover advice", "Cover review failed"),
                    ("Synthetic stale cover advice", "Closed"),
                    ("Synthetic superseded cover advice", "Replaced"),
                ):
                    row = activity_ledger.get_by_text(work, exact=True).locator(
                        "xpath=ancestor::article"
                    )
                    expect(row).to_have_count(1)
                    expect(row.get_by_text(label, exact=True)).to_have_count(1)
                automatic_row = activity_ledger.get_by_text(
                    "The Glass Orchard", exact=True
                ).locator("xpath=ancestor::article")
                automatic_row.get_by_role("button", name="Details").click()
                expect(automatic_row.get_by_role("alert")).to_contain_text(
                    "The steps could not be loaded."
                )
                capture_visual_proof("activity-transition-error")
                automatic_row.get_by_role("button", name="Try again").click()
                automatic_row.get_by_role("button", name="Load more steps").wait_for()
                automatic_row.get_by_role("button", name="Load more steps").click()
                expect(
                    automatic_row.get_by_role("button", name="Load more steps")
                ).to_have_count(0)
                capture_visual_proof("activity-transition-disclosure")
                expect(
                    automatic_row.get_by_text("Previous value", exact=True)
                ).to_be_visible()
                expect(
                    automatic_row.get_by_text("Paper Moons: Larkspur", exact=True)
                ).to_be_visible()
                expect(
                    automatic_row.get_by_text("New value", exact=True)
                ).to_be_visible()
                expect(
                    automatic_row.get_by_text(
                        "Paper Moons over Larkspur Station", exact=True
                    )
                ).to_be_visible()
                expect(
                    automatic_row.get_by_text("Chosen by", exact=True)
                ).to_be_visible()
                expect(
                    automatic_row.get_by_text("Automatic policy", exact=True)
                ).to_be_visible()
                capture_visual_proof("activity-automatic-values")
                automatic_row.get_by_role("button", name="Hide details").click()
                capture_visual_proof("activity-labels")
                ledger_box = activity_ledger.bounding_box()
                first_row_box = activity_ledger.locator("article").first.bounding_box()
                assert ledger_box is not None and first_row_box is not None
                # Compact Activity prioritises the searchable ledger: its first
                # row is reachable without crossing a long recovery summary.
                assert first_row_box["y"] < 844
                long_activity_title = page.locator(".cm-activity-work > strong").filter(
                    has_text=LONG_TITLE
                )
                assert long_activity_title.get_attribute("title") == LONG_TITLE
                assert (
                    long_activity_title.evaluate(
                        "node => getComputedStyle(node).webkitLineClamp"
                    )
                    == "2"
                )
                title_box = long_activity_title.bounding_box()
                row_box = long_activity_title.locator(
                    "xpath=ancestor::article"
                ).bounding_box()
                assert title_box is not None
                assert row_box is not None
                compact_geometry = {
                    "title_height": title_box["height"],
                    "row_height": row_box["height"],
                }
                # The Policy record is the only one carrying an exact From/To,
                # and its three-column table is the widest thing the compact
                # card ever opens. It fits the card rather than sliding out of
                # it, and every other category keeps the compact fact density
                # beside it rather than inheriting this bulk (#636).
                policy_row = (
                    activity_ledger.locator("article")
                    .filter(has_text="3 changes activated")
                    .first
                )
                policy_row.get_by_role("button", name="Details").click()
                policy_changes = policy_row.locator(".cm-activity-policy-changes")
                expect(policy_changes).to_have_count(1)
                expect(policy_changes.locator("li")).to_have_count(3)
                expect(policy_changes.get_by_text("Ask me").first).to_be_visible()
                expect(policy_changes.get_by_text("Automatic").first).to_be_visible()
                assert (
                    policy_changes.evaluate(
                        "node => node.scrollWidth - node.clientWidth"
                    )
                    <= 0
                )
                assert (
                    page.evaluate("() => document.documentElement.scrollWidth") <= 390
                )
                other_row = (
                    activity_ledger.get_by_text("The Glass Orchard", exact=True)
                    .locator("xpath=ancestor::article")
                    .first
                )
                other_row.get_by_role("button", name="Details").click()
                expect(other_row.locator(".cm-activity-policy-changes")).to_have_count(
                    0
                )
                expect(other_row.locator(".cm-activity-evidence dl div")).to_have_count(
                    3
                )
                # One record is open at a time, so opening the second closed
                # the first: only the open one is closed here.
                expect(policy_row.locator(".cm-activity-evidence")).to_have_count(0)
                other_row.get_by_role("button", name="Hide details").click()

                compact_row = long_activity_title.locator("xpath=ancestor::article")
                # The time track is as narrow as its 44 px floor allows and
                # never narrower than the time it holds, whatever the fonts.
                # The text is measured, not the element: a stretched grid item
                # is as wide as its track, which would make the bound vacuous.
                track = float(
                    compact_row.evaluate(
                        "node => getComputedStyle(node).gridTemplateColumns"
                    )
                    .split(" ", 1)[0]
                    .removesuffix("px")
                )
                content = compact_row.locator(":scope > time").evaluate(
                    """node => {
                      const text = document.createRange();
                      text.selectNodeContents(node);
                      return Math.max(text.getBoundingClientRect().width,
                        parseFloat(getComputedStyle(node).minWidth));
                    }"""
                )
                assert 44 <= track, track
                assert content - 1 <= track <= max(44, content) + 1, (track, content)
                assert (
                    compact_row.locator("b").evaluate(
                        "node => getComputedStyle(node).gridRow"
                    )
                    == "3"
                )
                # The accepted compact card is three rows -- time/type/action,
                # work/field, then change/result -- so the disclosure sits
                # beside the type on the first row rather than under the card,
                # and the change has the row the action used to occupy (#636).
                assert (
                    compact_row.get_by_role(
                        "button", name=re.compile(r"^Details for ")
                    ).evaluate("node => getComputedStyle(node).gridRow")
                    == "1"
                )
                assert (
                    compact_row.locator(".cm-activity-change").evaluate(
                        "node => getComputedStyle(node).gridRow"
                    )
                    == "3"
                )
                assert title_box["height"] <= 36, compact_geometry
                assert row_box["height"] <= 182, compact_geometry
                page.set_viewport_size({"width": 1440, "height": 900})
                inspect = page.get_by_role(
                    "button", name=re.compile(r"^Details for ")
                ).first
                stage[0] = "activity:desktop-media-state"
                page.wait_for_function(
                    """() => {
                            const inspect = document.querySelector('.cm-activity-events article > button');
                            const title = document.querySelector('.cm-activity-work > strong');
                            return window.matchMedia('(min-width: 761px)').matches
                                && inspect instanceof HTMLElement
                                && title instanceof HTMLElement
                                && getComputedStyle(inspect).whiteSpace === 'nowrap'
                                && getComputedStyle(title).whiteSpace === 'nowrap';
                        }"""
                )
                stage[0] = "activity:desktop-geometry"
                inspect_box = inspect.bounding_box()
                row_box = inspect.locator("xpath=ancestor::article").bounding_box()
                assert inspect_box is not None
                assert row_box is not None
                assert (
                    inspect.evaluate("node => getComputedStyle(node).whiteSpace")
                    == "nowrap"
                )
                assert row_box["height"] <= 72
                # A full 2.75rem target, no taller (#1491).
                assert (
                    inspect.evaluate("node => getComputedStyle(node).minHeight")
                    == "44px"
                )
                assert inspect_box["height"] <= 44.5
                page.set_viewport_size({"width": 390, "height": 844})
                stage[0] = "activity:compact-media-state"
                page.wait_for_function(
                    """() => {
                            const title = document.querySelector('.cm-activity-work > strong');
                            return window.matchMedia('(max-width: 760px)').matches
                                && title instanceof HTMLElement
                                && getComputedStyle(title).webkitLineClamp === '2';
                        }"""
                )
                stage[0] = "activity:authority-and-recovery"
                theme_backgrounds: dict[str, str] = {}
                for scheme in ("light", "dark"):
                    page.emulate_media(reduced_motion="reduce")
                    wanted_control = (
                        "Use dark mode" if scheme == "dark" else "Use light mode"
                    )
                    if page.get_by_role("button", name=wanted_control).count():
                        page.get_by_role("button", name=wanted_control).click()
                    for width in (1440, 1024, 390):
                        page.set_viewport_size({"width": width, "height": 900})
                        page.get_by_role("button", name="Progress", exact=True).click()
                        expect(recovery).to_be_visible()
                        page.get_by_role("button", name="Events", exact=True).click()
                        assert (
                            page.evaluate("() => document.documentElement.scrollWidth")
                            <= width
                        )
                        expect(
                            page.locator(".cm-activity-pagination-nav")
                        ).to_be_visible()
                        for control in page.locator(
                            ".cm-activity-filters button, .cm-activity-pagination button"
                        ).all():
                            assert control.bounding_box()["height"] >= 40
                        for control in page.locator(
                            ".masthead nav a, .shell-status button, .shell-actions button"
                        ).all():
                            assert control.bounding_box()["height"] >= 44
                        # Authority controls and disclosures take no dense
                        # exception (#1288).
                        full = [
                            control
                            for control in page.locator(
                                ".cm-activity-authority-actions button, summary"
                            ).all()
                            if control.is_visible()
                        ]
                        assert full, f"{scheme} {width}: no authority controls"
                        short = [
                            (control.inner_text(), box["height"])
                            for control in full
                            if (box := control.bounding_box()) and box["height"] < 44
                        ]
                        assert short == [], f"{scheme} {width}: {short}"
                        assert (
                            page.get_by_role(
                                "link", name="Settings", exact=True
                            ).bounding_box()["width"]
                            >= 44
                        )
                    theme_backgrounds[scheme] = page.locator("body").evaluate(
                        "node => getComputedStyle(node).backgroundColor"
                    )
                assert theme_backgrounds["light"] != theme_backgrounds["dark"]
                assert page.evaluate(
                    "() => matchMedia('(prefers-reduced-motion: reduce)').matches"
                )
                page.get_by_role("button", name="Progress", exact=True).click()
                assert (
                    recovery.evaluate("node => getComputedStyle(node).animationName")
                    == "none"
                )
                page.get_by_role("button", name="Use light mode").click()
                page.emulate_media(reduced_motion="no-preference")
                page.set_viewport_size({"width": 390, "height": 844})
                # One entry, in the status section rather than the disclosure.
                entry = page.get_by_role("button", name="Review write permissions")
                expect(entry).to_have_count(1)
                assert entry.evaluate("node => node.closest('details') === null")
                entry.click()
                page.get_by_role(
                    "heading", name="Write permissions", exact=True
                ).wait_for()
                page.locator(".activity-consent-library").filter(
                    has_text="Household ebooks"
                ).get_by_text("6 prepared · Writes on").wait_for()
                spoken = (
                    page.locator(".activity-consent-library")
                    .filter(has_text="Spoken stories")
                    .get_by_role("checkbox")
                )
                spoken.check()
                page.get_by_role("button", name="Events", exact=True).click()
                page.get_by_role("heading", name="Events", exact=True).wait_for()
                page.get_by_label("Search activity").wait_for()
                for width, height in ((1440, 900), (390, 844)):
                    stage[0] = f"activity:escape-dropdown-focus:{width}"
                    page.set_viewport_size({"width": width, "height": height})
                    page_number = page.get_by_label("Activity page number")
                    page_url = page.url
                    page_number.fill("2")
                    page_number.press("Escape")
                    assert "1" == page_number.input_value()
                    assert page_url == page.url
                    expect(page_number).to_be_focused()
                    date_range = page.get_by_role(
                        "combobox", name="Activity date range"
                    )
                    date_range.click()
                    page.get_by_role("option", name="Last 90 days").click()
                    expect(date_range).to_be_focused()
                    page_number = page.get_by_label("Activity page number")
                    page_url = page.url
                    page_number.fill("2")
                    page_number.press("Escape")
                    assert "1" == page_number.input_value()
                    assert page_url == page.url
                    expect(page_number).to_be_focused()
                    page_size = page.get_by_role(
                        "combobox", name="Events per activity page"
                    )
                    page_size.click()
                    page.get_by_role("option", name="50 per page").click()
                    expect(page_size).to_be_focused()
                page.get_by_role("button", name="Your choices").click()
                # Exact: a row's Details name carries its work title (#1286).
                page.get_by_role("button", name="All", exact=True).click()
                inspect_control = page.get_by_role(
                    "button", name=re.compile(r"^Details for ")
                ).first
                inspect_control.wait_for()
                expect(inspect_control).to_be_visible()
                inspect_control.focus()
                page.keyboard.press("Enter")
                page.get_by_text("Previous value").first.wait_for()
                assert (
                    page.locator(".cm-activity-evidence").evaluate(
                        "node => getComputedStyle(node).gridRow"
                    )
                    == "4"
                )
                page.locator(".cm-activity-evidence").get_by_text(
                    "Chosen by", exact=True
                ).wait_for()
                assert (
                    "future_provider_origin"
                    not in page.locator(".cm-activity-ledger").inner_text()
                )
                # The history controls above refetch Activity without changing
                # its consent basis, so the reviewed draft and its tick survive.
                page.get_by_role("button", name="Write permissions", exact=True).click()
                expect(page.locator(".activity-consent-library")).to_have_count(3)
                expect(spoken).to_be_checked()
                expect(
                    page.get_by_role("button", name="Confirm write permissions")
                ).to_be_enabled()
                assert consent_payloads == []
                stage[0] = "activity:consent-refresh"
                page.get_by_role("button", name="Confirm write permissions").click()
                page.get_by_text("The change was made.").wait_for()
                connection_state = "paused"
            stage[0] = f"direct-route:{path}:document-count"
            assert documents == (before_entry + (4 if path == "/activity" else 1))

        for case_id, label, retry in (
            ("case-1", "Cover review complete", False),
            # case-2 is an audiobook, whose covers are never reviewed
            # visually, so no retry is offered (#2320).
            (
                "case-2",
                "Cover review is unavailable.",
                False,
            ),
            # No reviewer was asked for this cover, so it is a manual
            # comparison; a reviewer is connected now, so it can be retried
            # (#2320).
            (
                "case-3",
                "Manual cover comparison",
                True,
            ),
        ):
            stage[0] = f"cover-library:{case_id}"
            page.goto(
                "https://react-platform.invalid/library?lens=all"
                f"&preview={case_id}&field=cover"
            )
            comparison = page.get_by_role("region", name="Choose a cover")
            comparison.get_by_text(label, exact=True).wait_for()
            # A fill is recommended; a suggestion over a populated cover is
            # "Switch suggested" (#1363). Neither header has a caption: the
            # recommended card carries its reason (#1765) and a suggestion's
            # fault pill is its only reason.
            comparison.get_by_text(
                "Recommended cover ready"
                if case_id == "case-3"
                else "Switch suggested",
                exact=True,
            ).wait_for()
            expect(comparison.locator(":scope > header > small")).to_have_count(0)
            for choice in comparison.locator("[role=radio]").all():
                expect(choice).to_be_enabled()
                expect(choice).to_have_attribute("aria-checked", "false")
            for evidence in comparison.get_by_role(
                "button", name=re.compile(r"^Evidence for .+ cover$")
            ).all():
                expect(evidence).to_be_enabled()
                expect(evidence).to_have_attribute("aria-expanded", "false")
            # Retry is offered once the reviewer-access read answers, which can
            # come after the comparison it belongs to.
            expect(
                comparison.get_by_role("button", name="Retry cover review")
            ).to_have_count(1 if retry else 0)
            if case_id == "case-1":
                # Below the cover, the cover review keeps the cover's 10px
                # inset inside the frame's 1px edge, level with Evidence's
                # text (#2143).
                insets = comparison.evaluate("""node => [...node.querySelectorAll(
                    '.cover-choice:has(> .cover-observation)')].map(card => {
                  const frame = card.getBoundingClientRect();
                  const checks = card.querySelector(':scope > .cover-observation')
                    .getBoundingClientRect();
                  const toggle = card.querySelector(':scope > .choice-evidence-toggle');
                  return [Math.round(checks.left - frame.left),
                    Math.round(frame.right - checks.right),
                    toggle ? Math.round(checks.left - toggle.getBoundingClientRect().left
                      - parseFloat(getComputedStyle(toggle).paddingLeft)) : 0];
                })""")
                assert insets and all(inset == [11, 11, 0] for inset in insets), insets
                # An open Evidence panel, the card's last part, keeps the same
                # inset on three sides.
                # Open, the control is named "Hide evidence for …".
                evidence_toggle = comparison.get_by_role(
                    "button", name=re.compile(r"^(Hide evidence|Evidence) for ")
                ).first
                evidence_toggle.click()
                panel = comparison.locator(".cover-choice > .choice-evidence")
                expect(panel).to_have_count(1)
                inset = panel.evaluate(
                    """node => {
                      const frame = node.parentElement.getBoundingClientRect();
                      const box = node.getBoundingClientRect();
                      return [box.left - frame.left, frame.right - box.right,
                        frame.bottom - box.bottom].map(Math.round);
                    }"""
                )
                assert inset == [11, 11, 11], inset
                evidence_toggle.click()
                expect(panel).to_have_count(0)
            if case_id in {"case-1", "case-2"}:
                capture_visual_proof(
                    "library-completed" if case_id == "case-1" else "library-failed"
                )
            if case_id == "case-2":
                page.set_viewport_size({"width": 390, "height": 844})
                comparison_header = comparison.locator(":scope > header")
                assert (
                    comparison_header.evaluate(
                        "node => getComputedStyle(node).flexDirection"
                    )
                    == "column"
                )
                assert (
                    comparison_header.locator("strong").evaluate(
                        "node => getComputedStyle(node).overflowWrap"
                    )
                    == "normal"
                )
                assert (
                    page.evaluate("() => document.documentElement.scrollWidth") <= 390
                )
                page.set_viewport_size({"width": 1440, "height": 900})
            if case_id == "case-1":
                unconfirmed = comparison.locator(".cover-choice.is-unconfirmed")
                expect(unconfirmed).to_have_count(1)
                unconfirmed.get_by_text("Match not confirmed", exact=True).wait_for()
                # The title says it, so no reason line repeats it (#1765).
                expect(unconfirmed.locator(".choice-recommendation")).to_have_count(0)
                unconfirmed_choice = unconfirmed.get_by_role(
                    "radio", name="Choose Open Library cover", exact=True
                )
                # The card states the unconfirmed match before any tap, and a
                # tap on it is the explicit choice; no dialog asks again (#1290).
                expect(unconfirmed_choice).to_be_enabled()
                expect(unconfirmed_choice).to_contain_text("Match not confirmed")
                expect(page.get_by_role("dialog")).to_have_count(0)
                current_evidence = comparison.get_by_role(
                    "button", name="Evidence for Current cover"
                )
                current_evidence.click()
                expect(current_evidence).to_have_count(1)
                expect(current_evidence).to_have_attribute("aria-expanded", "true")
                expect(current_evidence).to_have_text("Hide evidence")
                comparison.get_by_text("Audiobookshelf record", exact=True).wait_for()
                expect(
                    comparison.locator(".library-cover-card.is-current")
                ).to_have_attribute("aria-checked", "false")
                alternative_evidence = comparison.get_by_role(
                    "button", name="Evidence for Hardcover cover"
                )
                alternative_evidence.focus()
                page.keyboard.press("Enter")
                expect(alternative_evidence).to_have_count(1)
                expect(alternative_evidence).to_have_attribute("aria-expanded", "true")
                expect(alternative_evidence).to_have_text("Hide evidence")
                comparison.get_by_label("Hardcover cover evidence").get_by_text(
                    "Open Library", exact=True
                ).wait_for()
                comparison.get_by_text("Confirms this value", exact=True).wait_for()
                expect(
                    comparison.locator(".library-cover-card.is-recommended")
                ).to_have_attribute("aria-checked", "false")
            if case_id == "case-3":
                recommended = comparison.locator(".library-cover-card.is-recommended")
                expect(recommended).to_have_count(1)
                expect(recommended).to_be_enabled()
                recommended.get_by_text("Same book", exact=True).wait_for()
                recommended_evidence = comparison.get_by_role(
                    "button", name="Evidence for Hardcover cover"
                )
                recommended_evidence.click()
                expect(recommended_evidence).to_have_attribute("aria-expanded", "true")
                comparison.get_by_label("Hardcover cover evidence").get_by_text(
                    "Open Library", exact=True
                ).wait_for()
                unavailable_evidence = comparison.get_by_role(
                    "button", name="Evidence for Current cover"
                )
                unavailable_evidence.focus()
                page.keyboard.press("Enter")
                expect(unavailable_evidence).to_have_count(1)
                expect(unavailable_evidence).to_have_attribute("aria-expanded", "true")
                expect(unavailable_evidence).to_have_text("Hide evidence")
                comparison.get_by_text("Already in the library", exact=True).wait_for()
                comparison.get_by_text(
                    "Its image could not be previewed.", exact=True
                ).wait_for()

        stage[0] = "library:automatic-isbn-identity-evidence"
        page.goto(
            "https://react-platform.invalid/library?lens=all&preview=case-5&field=isbn"
        )
        recorded_isbn = page.get_by_role("region", name="ISBN recorded choices")
        recorded_isbn.get_by_text(
            "This file’s own identifiers confirm this ISBN.",
            exact=True,
        ).wait_for()
        evidence = recorded_isbn.get_by_role(
            "button", name="Evidence for proposed value: 9780306406157"
        )
        evidence.click()
        recorded_isbn.locator(".choice-evidence").get_by_text(
            "Open Library", exact=True
        ).wait_for()

        stage[0] = "cover-library:cached-work-reset"
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(
            "https://react-platform.invalid/library?lens=all&preview=case-1&field=cover"
        )
        page.locator(".library-works").wait_for()
        page.locator(".workspace-detail").wait_for()
        page.get_by_role("button", name="Evidence for Current cover").click()
        page.get_by_text("Audiobookshelf record", exact=True).wait_for()
        work_b = page.locator(".library-work-row").filter(has_text=LONG_TITLE)
        assert 1 == work_b.count()
        work_b.click()
        page.locator(".field-filmstrip").wait_for()
        page.locator(".field-filmstrip").get_by_role(
            "button", name=re.compile(r"Cover")
        ).click()
        page.get_by_role("region", name="Choose a cover").wait_for()
        assert 0 == page.locator(".choice-evidence").count()
        work_a = page.locator(".library-work-row").filter(has_text=_HOSTILE)
        assert 1 == work_a.count()
        work_a.click()
        page.locator(".field-filmstrip").wait_for()
        page.locator(".field-filmstrip").get_by_role(
            "button", name=re.compile(r"Cover")
        ).click()
        page.get_by_role("region", name="Choose a cover").wait_for()
        assert 0 == page.locator(".choice-evidence").count()

        missing_case_error_start = len(errors)
        for _ in range(2):
            response = page.goto(
                "https://react-platform.invalid/library?lens=all&preview=missing-case"
            )
            assert response is not None
            assert response.status == 200
            page.get_by_text(
                "This work is not in the current list of works.", exact=True
            ).wait_for()
            assert page.get_by_role("button", name="Try again").count() == 0
            assert page.locator(".workspace-detail").count() == 1
        missing_case_errors = errors[missing_case_error_start:]
        assert len(missing_case_errors) == 2
        assert (
            sum("status of 404 (Not Found)" in error for error in missing_case_errors)
            == 2
        )
        del errors[missing_case_error_start:]

        stage[0] = "library:desktop-workspace"
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto("https://react-platform.invalid/library?lens=all")
        page.get_by_text("Catalogue-only work", exact=True).wait_for()
        expect(page).to_have_url(
            "https://react-platform.invalid/library?lens=all&preview=case-1"
        )
        assert (
            page.locator(".masthead nav").get_by_text("Attention", exact=True).count()
            == 0
        )
        expect(
            page.locator(".workspace-detail .direct-choice-grid .value-choice")
        ).to_have_count(4)
        expect(page.locator(".workspace-detail .choice-evidence-toggle")).to_have_count(
            4
        )
        expect(page.locator(".library-works")).to_be_visible()
        expect(page.locator(".workspace-detail")).to_be_visible()
        # #598 keeps recorded automatic fields primary. #890 keeps an
        # unavailable, unproposed primary field inspectable without making it
        # a default rail distraction or a false choice.
        expect(page.locator(".field-filmstrip button")).to_have_count(6)
        assert "Title" in page.locator(".field-filmstrip").inner_text()
        assert "Cover" in page.locator(".field-filmstrip").inner_text()
        assert "Series" in page.locator(".field-filmstrip").inner_text()
        assert "Publication date" in page.locator(".field-filmstrip").inner_text()
        genres = page.get_by_role("button", name="Show 1 more field")
        expect(genres).to_be_visible()
        assert not (
            page.locator(".automatic-resolution-details").evaluate("node => node.open")
        )
        assert (
            page.locator(".direct-choice").bounding_box()["y"]
            < page.locator(".automatic-resolution-details").bounding_box()["y"]
        )
        page.locator(".automatic-resolution-details summary").click()
        automatic_context = page.locator(".automatic-resolution-details").inner_text()
        assert "Subtitle" in automatic_context
        assert "Series" not in automatic_context
        genres.click()
        # Within the filmstrip: Library's view switch has a Genres button too.
        expect(
            page.locator(".field-filmstrip").get_by_role(
                "button", name=re.compile(r"^Genres")
            )
        ).to_be_focused()
        assert [
            label.splitlines()[0]
            for label in page.locator(".field-filmstrip button").all_inner_texts()
        ] == ["Title", "Authors", "Genres", "Series", "Publication date", "Cover"]
        assert page.evaluate(
            "() => document.documentElement.scrollWidth <= window.innerWidth"
        )
        assert all(
            button.bounding_box()["height"] >= 44
            for button in page.locator(".field-filmstrip button").all()
        )
        genres_reappeared = True
        page.reload()
        page.locator(".field-filmstrip").wait_for()
        expect(page.get_by_role("button", name="Show 1 more field")).to_have_count(0)
        assert [
            label.splitlines()[0]
            for label in page.locator(".field-filmstrip button").all_inner_texts()
        ] == ["Title", "Authors", "Genres", "Series", "Publication date", "Cover"]
        genres_reappeared = False
        page.locator(".field-filmstrip button", has_text="Publication date").click()
        # A current-only automatic outcome stays inspect-only: it remains
        # readable in the primary field strip without fabricating owner work.
        expect(page.get_by_role("heading", name="Publication date")).to_be_visible()
        expect(page.locator(".direct-choice-grid")).to_have_count(0)
        expect(
            page.get_by_role("region", name="Publication date recorded outcome")
        ).to_be_visible()
        capture_visual_proof("canonical-field-inventory")
        page.locator(".field-filmstrip button", has_text="Title").click()
        current_evidence = page.get_by_role(
            "button", name="Evidence for Current value: Current <script> title"
        )
        current_evidence.click()
        expect(page.locator("#choice-evidence-current")).to_be_visible()
        workspace_evidence = page.locator("#choice-evidence-current").inner_text()
        assert "Audiobookshelf record" in workspace_evidence
        assert "Already in the library" in workspace_evidence
        assert (
            "No recommendation retained"
            not in page.locator(".metadata-choice.is-current").inner_text()
        )
        proposed_evidence = page.get_by_role(
            "button",
            name="Evidence for proposed value: The Clockmaker's Cartography",
            exact=True,
        )
        proposed_evidence.focus()
        page.keyboard.press("Enter")
        assert "Open Library" in page.locator(".choice-evidence").nth(1).inner_text()
        assert page.locator(".source-ledger").count() == 0
        page.goto("https://react-platform.invalid/library?lens=all&preview=case-2")
        expect(page.locator(".choice-evidence")).to_have_count(0)
        page.goto("https://react-platform.invalid/library?lens=all&preview=case-1")
        # A guarded field with no recorded change has no library card (#1519).
        expect(page.locator(".field-apply-context")).to_have_count(0)
        # The workspace never grows a field stepper. The Library pager is a
        # separate, list-scoped control and is asserted where the list is.
        detail_workspace = page.locator(".workspace-detail")
        assert detail_workspace.get_by_role("button", name="Previous").count() == 0
        assert detail_workspace.get_by_role("button", name="Next").count() == 0
        expect(page.get_by_role("button", name="Back to works")).to_be_hidden()
        expect(page.get_by_role("button", name="Attention 5 works")).to_be_visible()
        page.get_by_role("button", name="Attention 5 works").click()
        expect(page).to_have_url(
            "https://react-platform.invalid/library?lens=all&preview=case-1&attention=open"
        )
        expect(page.locator(".attention-rail")).to_be_visible()
        expect(
            page.locator(".attention-rail .attention-queue-copy b").first
        ).to_have_text("Title · This field needs your choice.")
        assert (
            0
            == page.locator(".attention-rail")
            .get_by_text("Conflicting retained evidence", exact=True)
            .count()
        )
        expect(page.locator(".library-works")).to_be_visible()
        expect(page.locator(".workspace-detail")).to_be_visible()
        assert (
            page.locator(".library-workspace").evaluate(
                "node => getComputedStyle(node).gridTemplateColumns.split(' ').length"
            )
            == 3
        )
        page.locator(".attention-rail header button").click()
        assert page.locator(".library-work-row").count() == 6
        page.locator(".library-work-row").first.get_by_text(
            "Mara Venn", exact=False
        ).wait_for()
        page.get_by_text("Household ebooks · Ebook (EPUB)", exact=True).first.wait_for()
        assert (
            "synthetic-item-1"
            not in page.locator(".library-work-row").first.inner_text()
        )
        no_case_row = page.locator(".library-work-row.is-terminal")
        work_detail = page.locator(".workspace-detail")
        assert no_case_row.get_by_role("link").count() == 0
        # A terminal case-less failure is information, not an unavailable
        # decision target: no click, detail surface, retry, or provider record.
        assert no_case_row.evaluate("node => node.tagName") == "ARTICLE"
        assert no_case_row.get_attribute("aria-label") == "Could not finish"
        assert no_case_row.get_by_role("button").count() == 0
        assert no_case_row.locator("a, button, details, [tabindex]").count() == 0
        assert "Reference: prep-" in no_case_row.inner_text()
        assert TERMINAL_FAILURE_COPY in no_case_row.inner_text()
        assert "retry" not in no_case_row.inner_text().casefold()
        assert (
            no_case_row.locator("img, svg, video, audio, iframe, object").count() == 0
        )
        assert (
            page.evaluate("() => window.__terminalFailureExecuted === true") is not True
        )
        # This canonical fixture has long, hostile-looking terminal copy. The
        # semantic and layout assertions are unconditional; visual capture is
        # supplemental and cannot be the only proof of this terminal state.
        for scheme in ("light", "dark"):
            stage[0] = f"library:terminal:{scheme}"
            toggle = "Use dark mode" if scheme == "dark" else "Use light mode"
            if page.get_by_role("button", name=toggle).count():
                page.get_by_role("button", name=toggle).click()
            expect(page.locator("html")).to_have_attribute("data-theme", scheme)
            for width in (1440, 390):
                page.set_viewport_size({"width": width, "height": 844})
                page.goto("https://react-platform.invalid/library?lens=all")
                terminal = page.locator(".library-work-row.is-terminal")
                expect(terminal).to_be_visible()
                assert TERMINAL_FAILURE_COPY in terminal.inner_text()
                assert "Reference: prep-" in terminal.inner_text()
                assert terminal.locator("a, button, details, [tabindex]").count() == 0
                assert (
                    terminal.locator("img, svg, video, audio, iframe, object").count()
                    == 0
                )
                assert "retry" not in terminal.inner_text().casefold()
                _fits_its_container(page, ".library-work-row.is-terminal", width)
                assert (
                    page.evaluate("() => document.documentElement.scrollWidth") <= width
                )
                url_before_focus = page.url
                terminal.focus()
                assert page.evaluate(
                    "() => document.activeElement !== document.querySelector('.library-work-row.is-terminal')"
                )
                page.locator(".library-work-row").nth(4).focus()
                page.keyboard.press("Tab")
                assert page.evaluate(
                    "() => !document.querySelector('.library-work-row.is-terminal')?.contains(document.activeElement)"
                )
                assert page.url == url_before_focus
            if scheme == "dark":
                page.get_by_role("button", name="Use light mode").click()
        page.set_viewport_size({"width": 1440, "height": 900})
        capture_visual_proof("library-work-summary")
        page.get_by_role("link", name="Needs you", exact=True).click()
        expect(page.locator(".library-work-row")).to_have_count(5)
        page.get_by_role("link", name="Settled", exact=True).click()
        expect(page.locator(".library-work-row")).to_have_count(6)
        page.get_by_role("link", name="All", exact=True).click()
        expect(page.locator(".library-work-row")).to_have_count(6)
        page.get_by_role("button", name="Next \u2192").click()
        page.get_by_text("Unicode shelves:", exact=False).wait_for()
        assert page.locator(".library-work-row").count() == 6
        page.get_by_text("Page 2", exact=False).wait_for()
        # A published work with no review case still opens, and says so.
        page.get_by_text("Pre-admission observation", exact=True).click()
        work_detail.get_by_role("heading", name="Pre-admission observation").wait_for()
        assert "Nothing to decide for this work." in work_detail.inner_text()
        assert "Ember Lane" in work_detail.locator(".library-work-values").inner_text()
        assert "2 lookups" in work_detail.locator(".work-sources").inner_text()
        # Browsing is reversible: the same pager walks the bounded window back.
        page.get_by_role("button", name="\u2190 Previous").click()
        page.get_by_text("Catalogue-only work", exact=True).wait_for()
        page.get_by_text("Page 1", exact=False).wait_for()
        capture_visual_proof("library-pager")
        # The first page offers no way back (#1520).
        assert page.get_by_role("button", name="\u2190 Previous").count() == 0
        page.get_by_role("button", name="Next \u2192").click()
        page.get_by_text("Unicode shelves:", exact=False).wait_for()
        page.get_by_role("button", name="\u2190 Previous").click()
        page.get_by_text("Catalogue-only work", exact=True).wait_for()
        assert page.get_by_text("Library could not be loaded", exact=False).count() == 0
        search_box = page.get_by_label(
            "Search title, author, identifier, library, or format"
        )
        # Searching narrows as the owner types and returns to the first page.
        search_box.fill("Spoken stories")
        expect(page.locator(".library-work-row")).to_have_count(3)
        # Three works are one page, which has no pager (#1520).
        expect(page.locator(".library-pager")).to_have_count(0)
        assert "cursor=" not in page.url
        assert search_box.input_value() == "Spoken stories"
        search_box.fill("no synthetic work has this phrase")
        page.get_by_text("No works match this search.").wait_for()
        page.get_by_role("button", name="Clear search", exact=True).click()
        page.get_by_text("Catalogue-only work", exact=True).wait_for()
        assert search_box.input_value() == ""
        stage[0] = "library:touch-targets"
        page.goto("https://react-platform.invalid/library?lens=all")
        page.locator(".lenses a").first.wait_for()
        for control in page.locator(
            ".masthead nav a, .shell-status button, .shell-actions button"
        ).all():
            assert control.bounding_box()["height"] >= 44
        for control in page.locator(
            ".lenses a, .library-work-row, .library-pager button"
        ).all():
            assert control.bounding_box()["height"] >= 44
        for lens in page.locator(".lenses a").all():
            assert lens.bounding_box()["width"] >= 44
        # The lenses are one row that scrolls sideways, its far edge faded (#1520).
        lens_row = page.evaluate(
            """() => {
              const row = document.querySelector('.lenses')
              const tops = [...row.querySelectorAll('a')].map(a => a.getBoundingClientRect().top)
              return {rows: new Set(tops).size, scrolls: row.scrollWidth > row.clientWidth,
                      more: row.dataset.more}
            }"""
        )
        assert lens_row == {"rows": 1, "scrolls": True, "more": "end"}, lens_row
        page.locator(".library-work-row").first.wait_for()
        assert overrunning_rail_controls() == []
        assert page.evaluate(_SHORT_SUMMARIES) == []
        long_title = (
            page.locator(".library-work-row")
            .filter(has_text=LONG_TITLE)
            .locator(".library-work-title")
        )
        assert long_title.inner_text() == LONG_TITLE
        assert UNBROKEN_TITLE_SEGMENT in long_title.inner_text()
        assert long_title.evaluate("node => node.scrollWidth") <= long_title.evaluate(
            "node => node.parentElement.clientWidth"
        )
        assert long_title.bounding_box()["height"] <= 44
        assert (
            long_title.evaluate("node => getComputedStyle(node).whiteSpace") == "normal"
        )
        assert (
            long_title.evaluate("node => getComputedStyle(node).webkitLineClamp") == "2"
        )
        assert (
            long_title.evaluate("node => getComputedStyle(node).overflowWrap")
            == "anywhere"
        )
        assert (
            long_title.evaluate("node => getComputedStyle(node.parentElement).overflow")
            == "visible"
        )
        stage[0] = "library:keyboard-traversal"
        page.goto("https://react-platform.invalid/library?lens=all")
        page.get_by_text("Catalogue-only work", exact=True).wait_for()
        page.evaluate("() => { document.body.tabIndex = -1; document.body.focus(); }")
        assert page.evaluate("() => document.activeElement === document.body")
        for _ in range(22):
            page.keyboard.press("Tab")
            if page.evaluate("() => document.activeElement.matches('.lenses a')"):
                break
        assert page.evaluate("() => document.activeElement.matches('.lenses a')")
        assert (
            page.evaluate("() => getComputedStyle(document.activeElement).outlineStyle")
            == "solid"
        )
        assert (
            page.evaluate(
                "() => getComputedStyle(document.activeElement).outlineOffset"
            )
            == "3px"
        )
        for _ in range(10):
            page.keyboard.press("Tab")
            if page.evaluate(
                "() => document.activeElement.matches('.library-work-row')"
            ):
                break
        assert page.evaluate(
            "() => document.activeElement.matches('.library-work-row')"
        )
        assert (
            page.evaluate("() => getComputedStyle(document.activeElement).outlineStyle")
            == "solid"
        )
        # The ring is Focus Blue itself, unmixed, in both themes (#1288). The
        # theme is set on the root directly so the focused row keeps focus.
        theme = page.evaluate("() => document.documentElement.dataset.theme")
        for scheme in ("dark", "light", theme):
            ring, focus = page.evaluate(
                """scheme => {
                  document.documentElement.dataset.theme = scheme;
                  const probe = document.createElement('i');
                  probe.style.color = 'var(--focus)';
                  document.body.append(probe);
                  const focus = getComputedStyle(probe).color;
                  probe.remove();
                  return [getComputedStyle(document.activeElement).outlineColor, focus];
                }""",
                scheme,
            )
            assert ring == focus, f"{scheme}: ring {ring}, Focus Blue {focus}"
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 1440

        stage[0] = "library:viewport:900"
        page.set_viewport_size({"width": 900, "height": 900})
        page.goto("https://react-platform.invalid/library?lens=all")
        expect(page).to_have_url(
            "https://react-platform.invalid/library?lens=all&preview=case-1"
        )
        # At the #830 compact-workspace boundary, selection becomes a
        # single-pane composition; the explicit Back control restores the rail.
        expect(page.locator(".library-works")).to_be_hidden()
        expect(page.locator(".workspace-detail")).to_be_visible()
        assert overrunning_rail_controls() == []
        assert (
            page.locator(".library-workspace").evaluate(
                "node => getComputedStyle(node).display"
            )
            != "block"
        )
        for item in page.locator(".masthead nav a").all():
            assert (
                item.evaluate("node => getComputedStyle(node).whiteSpace") == "nowrap"
            )
        # Above the 760px step the destinations share the brand's row (#2143).
        destinations, brand = (
            page.locator(selector).bounding_box()
            for selector in (".masthead nav", ".brand")
        )
        assert destinations is not None and brand is not None
        assert round(destinations["y"] + destinations["height"] / 2) == round(
            brand["y"] + brand["height"] / 2
        ), (destinations, brand)
        compact_evidence = page.get_by_role(
            "button", name="Evidence for Current value: Current <script> title"
        )
        assert compact_evidence.bounding_box()["height"] >= 44
        compact_evidence.click()
        expect(page.locator("#choice-evidence-current")).to_be_visible()
        expect(page.get_by_role("button", name="Back to works")).to_be_visible()
        page.get_by_role("button", name="Attention 5 works").click()
        expect(page.locator(".attention-rail")).to_be_visible()
        expect(page.locator(".library-works")).to_be_hidden()
        expect(page.locator(".workspace-detail")).to_be_visible()
        assert (
            page.locator(".attention-rail").evaluate(
                "node => getComputedStyle(node).position"
            )
            == "fixed"
        )

        def attention_rail_clears_masthead() -> None:
            # Visibility does not wait for the fixed rail's `top` calculation.
            # Take both measurements in one browser-side layout snapshot after
            # the masthead-to-rail clearance reaches its accepted layout state.
            snapshot = page.wait_for_function(
                """() => {
                  const masthead = document.querySelector('.masthead')
                  const rail = document.querySelector('.attention-rail')
                  if (masthead === null || rail === null) return false
                  const mastheadBottom = masthead.getBoundingClientRect().bottom
                  const railY = rail.getBoundingClientRect().y
                  return railY >= mastheadBottom + 8 ? [railY, mastheadBottom] : false
                }"""
            ).json_value()
            assert type(snapshot) is list and len(snapshot) == 2
            rail_y, masthead_bottom = snapshot
            assert type(rail_y) in {int, float}
            assert type(masthead_bottom) in {int, float}
            assert rail_y >= masthead_bottom + 8

        attention_rail_clears_masthead()
        capture_visual_proof("library-attention-rail")
        page.set_viewport_size({"width": 900, "height": 900})
        expect(page.locator(".attention-rail")).to_be_visible()
        assert (
            page.locator(".attention-rail").evaluate(
                "node => getComputedStyle(node).position"
            )
            == "fixed"
        )
        # A masthead grown to 140 px is under a sixth of this 900 px window,
        # so it still sticks and the rail must clear its new height.
        page.locator(".masthead").evaluate("node => { node.style.minHeight = '140px' }")
        expect(page.locator("html")).not_to_have_attribute("data-masthead", "static")
        assert (
            page.locator(".masthead").evaluate(
                "node => getComputedStyle(node).position"
            )
            == "sticky"
        )
        attention_rail_clears_masthead()
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 900
        page.locator(".attention-rail header button").click()

        stage[0] = "library:viewport:761"
        page.set_viewport_size({"width": 761, "height": 900})
        expect(page.locator(".library-works")).to_be_hidden()
        expect(page.get_by_role("button", name="Back to works")).to_be_visible()
        expect(page.get_by_role("button", name="Attention 5 works")).to_be_visible()

        stage[0] = "library:viewport:760"
        page.set_viewport_size({"width": 760, "height": 900})
        page.goto("https://react-platform.invalid/library?lens=all")
        expect(page).to_have_url("https://react-platform.invalid/library?lens=all")
        expect(page.locator(".library-works")).to_be_visible()
        expect(page.locator(".workspace-detail")).to_be_hidden()
        assert overrunning_rail_controls() == []
        page.locator(".library-work-row").first.click()
        expect(page).to_have_url(
            "https://react-platform.invalid/library?lens=all&preview=case-1"
        )
        expect(page.locator(".library-works")).to_be_hidden()
        expect(page.locator(".workspace-detail")).to_be_visible()
        expect(page.get_by_role("button", name="Back to works")).to_be_visible()
        expect(page.get_by_role("button", name="Attention 5 works")).to_be_visible()
        assert (
            page.locator(".library-workspace").evaluate(
                "node => getComputedStyle(node).display"
            )
            != "block"
        )
        page.get_by_role("button", name="Attention 5 works").click()
        expect(page.locator(".attention-rail")).to_be_visible()
        expect(page.locator(".attention-rail h2")).to_be_focused()
        attention_rail_clears_masthead()
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 760

        stage[0] = "library:viewport:390"
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto("https://react-platform.invalid/library?lens=all")
        expect(page.locator(".library-works")).to_be_visible()
        expect(page.locator(".workspace-detail")).to_be_hidden()
        page.locator(".library-work-row").first.wait_for()
        assert overrunning_rail_controls() == []
        # Text zoom narrows the rail without narrowing its labels, which is
        # where a fixed single-row lens strip fails first.
        for zoom_width, zoom_height in ((1440, 900), (900, 900), (390, 844)):
            page.set_viewport_size({"width": zoom_width, "height": zoom_height})
            page.goto("https://react-platform.invalid/library?lens=all")
            if zoom_width == 900:
                # The compact selected-work route hides its rail at this
                # boundary; return explicitly before measuring rail controls.
                page.get_by_role("button", name="Back to works").click()
            page.locator(".library-work-row").first.wait_for()
            set_root_text(page, "200%")
            page.locator(".library-work-row").first.wait_for()
            assert overrunning_rail_controls() == [], zoom_width
            set_root_text(page, "")
        page.set_viewport_size({"width": 390, "height": 844})
        page.goto("https://react-platform.invalid/library?lens=all")
        page.locator(".library-work-row").first.wait_for()
        page.locator(".attention-toggle").click()
        expect(page.locator(".attention-rail")).to_be_visible()
        expect(page.locator(".attention-rail h2")).to_be_focused()
        expect(page.locator(".library-works")).to_be_hidden()
        expect(page.locator(".workspace-detail")).to_be_hidden()
        page.locator(".attention-queue-item").first.click()
        expect(page.locator(".workspace-detail")).to_be_visible()
        expect(page.locator(".library-works")).to_be_hidden()
        expect(page.locator(".field-filmstrip button")).to_have_count(6)
        assert "Title" in page.locator(".field-filmstrip").inner_text()
        assert "Cover" in page.locator(".field-filmstrip").inner_text()
        assert not (
            page.locator(".automatic-resolution-details").evaluate("node => node.open")
        )
        assert (
            page.locator(".direct-choice").bounding_box()["y"]
            < page.locator(".automatic-resolution-details").bounding_box()["y"]
        )
        page.locator(".automatic-resolution-details summary").click()
        compact_context = page.locator(".automatic-resolution-details").inner_text()
        assert "Subtitle" in compact_context
        assert "Series" not in compact_context
        compact_genres = page.get_by_role("button", name="Show 1 more field")
        expect(compact_genres).to_be_visible()
        # The more-fields tab reads on one line and is never clipped, down to
        # 320 px (#1290).
        for more_width in (390, 320, 390):
            page.set_viewport_size({"width": more_width, "height": 844})
            compact_genres.scroll_into_view_if_needed()
            fit = compact_genres.evaluate(
                """button => {
                    const range = document.createRange()
                    range.selectNodeContents(button)
                    const lines = new Set(
                        [...range.getClientRects()].map((rect) => Math.round(rect.top))
                    ).size
                    const rail = button.closest('.field-filmstrip').getBoundingClientRect()
                    const box = button.getBoundingClientRect()
                    return {
                        lines,
                        overflow: button.scrollWidth - button.clientWidth,
                        inside: box.left >= rail.left - 0.5 && box.right <= rail.right + 0.5,
                    }
                }"""
            )
            assert fit == {"lines": 1, "overflow": 0, "inside": True}, (more_width, fit)
        compact_genres.click()
        revealed_genres = page.locator(".field-filmstrip").get_by_role(
            "button", name=re.compile(r"^Genres")
        )
        expect(revealed_genres).to_be_focused()
        page.wait_for_timeout(500)
        rail_box = page.locator(".field-filmstrip").bounding_box()
        genres_box = revealed_genres.bounding_box()
        assert rail_box is not None and genres_box is not None
        assert genres_box["x"] >= rail_box["x"]
        assert (
            genres_box["x"] + genres_box["width"] <= rail_box["x"] + rail_box["width"]
        )
        compact_evidence = page.get_by_role(
            "button", name="Evidence for Current value: Current <script> title"
        )
        assert compact_evidence.bounding_box()["height"] >= 44
        compact_evidence.click()
        expect(page.locator("#choice-evidence-current")).to_be_visible()
        # A guarded field with no recorded change has no library card (#1519).
        expect(page.locator(".field-apply-context")).to_have_count(0)
        assert page.get_by_role("button", name="Previous").count() == 0
        assert page.get_by_role("button", name="Next").count() == 0
        # The phone has one view picker beside Library, then Attention and
        # Keys; Back to works leads the workspace. Desktop segments are hidden.
        expect(page.locator(".library-header button:visible")).to_have_count(2)
        expect(page.get_by_role("combobox", name="Library view")).to_have_value("works")
        expect(page.get_by_role("group", name="Library views")).to_be_hidden()
        expect(
            page.locator(".library-header .library-title").get_by_role(
                "heading", level=1, name="Library", exact=True
            )
        ).to_be_visible()
        expect(
            page.locator(".library-workspace > .compact-workspace-back:first-child")
        ).to_be_visible()
        expect(page.get_by_role("button", name="Back to works")).to_be_visible()
        for control in (
            page.locator(".library-header button:visible").all()
            + page.locator(".compact-workspace-back").all()
        ):
            assert control.bounding_box()["height"] >= 44
        page.get_by_role("button", name="Back to works").click()
        expect(page.locator(".library-works")).to_be_visible()
        expect(page.locator(".workspace-detail")).to_be_hidden()
        # Evidence and History are read-only per-work diagnostics. Library
        # remains the only decision surface, and owns the exact route back.
        stage[0] = "diagnostic:evidence-history"
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto(
            "https://react-platform.invalid/library?lens=needs_attention&preview=case-1&field=title"
        )
        diagnostic_links = page.get_by_role("navigation", name="Work actions")
        expect(diagnostic_links.get_by_role("link", name="Evidence")).to_be_visible()
        # History is under More (#1477).
        more = diagnostic_links.get_by_role("button", name="More for this work")
        expect(diagnostic_links.get_by_role("link", name="History")).to_be_hidden()
        more.click()
        expect(diagnostic_links.get_by_role("link", name="History")).to_be_visible()
        more.click()
        diagnostic_links.get_by_role("link", name="Evidence").click()
        expect(page).to_have_url(
            "https://react-platform.invalid/review/case-1?field=title&lens=needs_attention&subview=evidence"
        )
        page.get_by_role("heading", name="Evidence").wait_for()
        route = page.locator(".diagnostic-route")
        back = page.get_by_role("link", name="Back to work", exact=True)
        assert route.locator(":scope > *").first.evaluate(
            "node => node === document.querySelector('.diagnostic-back-to-work')"
        )
        assert back.get_attribute("href") == (
            "/library?lens=needs_attention&preview=case-1&field=title"
        )
        assert page.get_by_role("heading", name=_HOSTILE).count() == 1
        diagnostic_text = route.inner_text()
        assert "Household ebooks · Ebook (EPUB)" in diagnostic_text
        assert "internal-case-1" not in diagnostic_text
        assert "evidence-" not in diagnostic_text
        assert "candidate-" not in diagnostic_text
        assert page.locator("pre").count() == 0
        assert "source answers are no longer available" in diagnostic_text
        assert (
            "Read-only diagnostics · decisions stay in Library" not in diagnostic_text
        )
        source_disclosure = page.get_by_text("Sources", exact=True)
        source_disclosure.click()
        expect(page.get_by_text("Open Library", exact=True)).to_be_visible()
        expect(page.get_by_text("Hardcover", exact=True)).to_be_visible()
        assert page.locator(".direct-choice-grid").count() == 0
        # No decision controls; the masthead's status icon may name lookups
        # waiting to retry (#1494).
        assert (
            page.get_by_role("main")
            .get_by_role(
                "button", name=re.compile("choose|retry|return|resume", re.IGNORECASE)
            )
            .count()
            == 0
        )
        assert page.get_by_role("radio").count() == 0
        load_more = page.get_by_role("button", name="Load more evidence")
        assert load_more.bounding_box()["height"] >= 44
        load_more.click()
        expect(load_more).to_have_count(0)
        # Only the fields the sources said something about are listed.
        assert page.locator(".diagnostic-entry").count() == 3
        assert "Nothing from the sources" not in route.inner_text()
        nav = page.get_by_role("navigation", name="Evidence and history")

        def assert_diagnostic_layout(active_page: str) -> None:
            active_link = nav.get_by_role("link", name=active_page)

            def assert_keyboard_path() -> None:
                page.evaluate(
                    "() => document.querySelector('.diagnostic-back-to-work').focus()"
                )
                expect(back).to_be_focused()
                page.keyboard.press("Tab")
                if active_page == "History":
                    page.keyboard.press("Tab")
                expect(active_link).to_be_focused()
                assert active_link.evaluate(
                    "node => getComputedStyle(node).outlineStyle === 'solid'"
                )

            for scheme in ("light", "dark"):
                if scheme == "dark":
                    page.get_by_role("button", name="Use dark mode").click()
                for width, height in (
                    (1440, 900),
                    (884, 900),
                    (390, 844),
                    (320, 844),
                ):
                    page.set_viewport_size({"width": width, "height": height})
                    assert page.evaluate(
                        "() => document.documentElement.scrollWidth <= window.innerWidth"
                    ), (active_page, scheme, width)
                    assert back.bounding_box()["height"] >= 44
                    for link in nav.get_by_role("link").all():
                        assert link.bounding_box()["height"] >= 44
                    assert_keyboard_path()
                page.set_viewport_size({"width": 1440, "height": 900})
                set_root_text(page, "200%")
                assert page.evaluate(
                    "() => document.documentElement.scrollWidth <= window.innerWidth"
                ), (active_page, scheme, "200%")
                assert back.bounding_box()["height"] >= 44
                for link in nav.get_by_role("link").all():
                    assert link.bounding_box()["height"] >= 44
                assert_keyboard_path()
                set_root_text(page, "")
                if scheme == "dark":
                    page.get_by_role("button", name="Use light mode").click()

        nav.get_by_role("link", name="Evidence").focus()
        page.keyboard.press("Tab")
        expect(nav.get_by_role("link", name="History")).to_be_focused()
        assert nav.get_by_role("link", name="History").evaluate(
            "node => getComputedStyle(node).outlineStyle === 'solid'"
        )
        assert_diagnostic_layout("Evidence")
        capture_visual_proof("case-diagnostics-evidence")
        nav.get_by_role("link", name="History", exact=True).click()
        page.get_by_role("heading", name="History").wait_for()
        page.get_by_text("You chose a proposed value.", exact=True).wait_for()
        history_text = route.inner_text()
        assert "You chose a proposed value." in history_text
        assert "Automatic kept the current value." in history_text
        assert "From" in history_text
        assert "To" in history_text
        assert history_text.count("Mara Venn, Ivo North") == 1
        assert "Kept" in history_text
        assert "Nothing was changed." in history_text
        assert "Cover choices prepared" in history_text
        for identifier in (
            "decision-owner-internal",
            "event-owner-internal",
            "outcome-set-internal",
            "cover-consideration-internal",
            "review-transition-internal",
        ):
            assert identifier not in history_text
        assert page.locator(".direct-choice-grid").count() == 0
        # No decision controls; the masthead's status icon may name lookups
        # waiting to retry (#1494).
        assert (
            page.get_by_role("main")
            .get_by_role(
                "button", name=re.compile("choose|retry|return|resume", re.IGNORECASE)
            )
            .count()
            == 0
        )
        assert page.get_by_role("radio").count() == 0
        assert_diagnostic_layout("History")
        capture_visual_proof("case-diagnostics-history")
        page.go_back()
        page.get_by_role("heading", name="Evidence").wait_for()
        page.go_forward()
        page.get_by_role("heading", name="History").wait_for()
        nav.get_by_role("link", name="Evidence", exact=True).click()
        page.get_by_role("link", name="Back to work", exact=True).click()
        page.locator(".workspace-detail .decision-canvas").wait_for()
        expect(page).to_have_url(
            "https://react-platform.invalid/library?lens=needs_attention&preview=case-1&field=title"
        )

        page.set_viewport_size({"width": 320, "height": 844})
        page.goto(
            "https://react-platform.invalid/review/case-stale?lens=no_attention_needed&subview=history&field=cover"
        )
        page.get_by_role("heading", name="This review is out of date").wait_for()
        stale_route = page.locator(".diagnostic-route")
        stale_back = page.get_by_role("link", name="Back to work", exact=True)
        assert stale_route.locator(":scope > *").first.evaluate(
            "node => node === document.querySelector('.diagnostic-back-to-work')"
        )
        assert stale_back.get_attribute("href") == (
            "/library?lens=no_attention_needed&preview=case-stale&field=cover"
        )
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 320

        diagnostic_error_start = len(errors)
        page.goto(
            "https://react-platform.invalid/review/missing-case?lens=needs_attention&subview=evidence&field=authors"
        )
        page.get_by_role("heading", name="The review could not be opened").wait_for()
        failed_route = page.locator(".diagnostic-route")
        failed_back = page.get_by_role("link", name="Back to work", exact=True)
        assert failed_route.locator(":scope > *").first.evaluate(
            "node => node === document.querySelector('.diagnostic-back-to-work')"
        )
        assert failed_back.get_attribute("href") == (
            "/library?lens=needs_attention&preview=missing-case&field=authors"
        )
        assert (
            page.get_by_role("main")
            .get_by_role("button", name=re.compile("retry", re.IGNORECASE))
            .count()
            == 0
        )
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 320
        diagnostic_errors = errors[diagnostic_error_start:]
        assert len(diagnostic_errors) == 1
        assert "404 (Not Found)" in diagnostic_errors[0]
        del errors[diagnostic_error_start:]
        page.set_viewport_size({"width": 1440, "height": 900})

        stage[0] = "library:return-to-automatic"
        page.goto(
            "https://react-platform.invalid/library?lens=all&preview=case-4&field=title"
        )
        page.get_by_role("button", name="Resume automatic handling").wait_for()
        capture_visual_proof("library-manual-handling-collapsed")
        page.get_by_role("button", name="Resume automatic handling").click()
        page.get_by_role(
            "heading", name="Automatic handling is paused for this field"
        ).wait_for()
        expect(page.get_by_role("button", name="Keep manual handling")).to_be_focused()
        capture_visual_proof("library-manual-handling-confirmation")
        page.get_by_role("button", name="Keep manual handling").focus()
        page.keyboard.press("Escape")
        expect(
            page.get_by_role("button", name="Resume automatic handling")
        ).to_be_focused()
        assert return_automatic_requests == 0
        page.get_by_role("button", name="Resume automatic handling").click()
        page.get_by_role("button", name="Resume after a new check").click()
        page.get_by_text(
            "New check requested.",
            exact=True,
        ).wait_for()
        assert return_automatic_requests == 1
        page.keyboard.press("Escape")
        expect(page.get_by_role("button", name="New check requested")).to_be_focused()
        expect(
            page.get_by_role("button", name="New check requested")
        ).to_have_attribute("aria-disabled", "true")
        assert return_automatic_requests == 1

        return_failed_mode = True
        page.goto(
            "https://react-platform.invalid/library?lens=all&preview=case-4&field=title"
        )
        # The held field's decision is from an earlier case, so its line
        # already names the button and the failure line says the state once.
        page.get_by_text("The new check ended with failures.", exact=True).wait_for()
        assert page.get_by_text("to request it again").count() == 0
        expect(
            page.get_by_role("button", name="Resume automatic handling")
        ).not_to_have_attribute("aria-disabled", "true")
        page.get_by_role("button", name="Resume automatic handling").click()
        page.get_by_role("button", name="Resume after a new check").click()
        page.get_by_text(
            "New check requested.",
            exact=True,
        ).wait_for()
        assert return_automatic_requests == 2
        return_failed_mode = False
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.get_by_role("heading", name="Evidence").count() == 0
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 390
        for control in page.locator(
            ".masthead nav a, .shell-status button, .shell-actions button"
        ).all():
            assert control.bounding_box()["height"] >= 44
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 390

        stage[0] = "library:description-choice"
        description_mode = True
        page.goto(
            "https://react-platform.invalid/library?lens=all&preview=case-1&field=description"
        )
        summary = page.locator(".metadata-choice.is-current").get_by_role(
            "button", name="Read full description", exact=True
        )
        summary.wait_for()
        page.set_viewport_size({"width": 1440, "height": 900})
        single_proposal = page.locator(
            ".proposed-choice-list.has-one-choice .metadata-choice"
        )
        expect(single_proposal).to_have_count(1)
        current_choice = page.locator(".metadata-choice.is-current")
        # The current value starts level with the first proposed value.
        assert (
            abs(
                single_proposal.bounding_box()["y"] - current_choice.bounding_box()["y"]
            )
            <= 1
        )
        # It also fills its side, so the panel's foot is level on both sides.
        single_box = single_proposal.bounding_box()
        current_box = current_choice.bounding_box()
        assert (
            abs(
                single_box["y"]
                + single_box["height"]
                - current_box["y"]
                - current_box["height"]
            )
            <= 1
        )
        for width, height in ((1440, 900), (900, 900), (390, 844)):
            page.set_viewport_size({"width": width, "height": height})
            assert page.evaluate("() => document.documentElement.scrollWidth") <= width
        set_root_text(page, "200%")
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 390
        set_root_text(page, "")
        before_description_choice = ambiguous_decisions
        summary.click()
        expect(
            page.locator(".metadata-choice.is-current").get_by_role(
                "button", name="Show less description", exact=True
            )
        ).to_have_attribute("aria-expanded", "true")
        expect(
            page.locator(".metadata-choice.is-current .description-value p")
        ).to_have_count(1)
        assert ambiguous_decisions == before_description_choice
        capture_visual_proof("library-long-description")
        full_description = page.locator(".metadata-choice.is-current").get_by_role(
            "radio", name="Choose current description"
        )
        full_description.wait_for()
        decide(
            "library long-description pointer",
            before_description_choice + 1,
            full_description.click,
        )
        page.goto(
            "https://react-platform.invalid/library?lens=all&preview=case-1&field=description"
        )
        summary = page.locator(".metadata-choice.is-current").get_by_role(
            "button", name="Read full description", exact=True
        )
        summary.wait_for()
        summary.click()
        full_description = page.locator(".metadata-choice.is-current").get_by_role(
            "radio", name="Choose current description"
        )
        full_description.wait_for()
        full_description.focus()
        decide(
            "library long-description Enter",
            before_description_choice + 2,
            lambda: page.keyboard.press("Enter"),
        )
        page.goto(
            "https://react-platform.invalid/library?lens=all&preview=case-1&field=description"
        )
        summary = page.locator(".metadata-choice.is-current").get_by_role(
            "button", name="Read full description", exact=True
        )
        summary.wait_for()
        summary.click()
        full_description = page.locator(".metadata-choice.is-current").get_by_role(
            "radio", name="Choose current description"
        )
        full_description.wait_for()
        full_description.focus()
        decide(
            "library long-description Space",
            before_description_choice + 3,
            lambda: page.keyboard.press(" "),
        )
        description_mode = False
        page.goto(
            "https://react-platform.invalid/library?lens=all&preview=case-1&field=title"
        )
        stacked = page.locator(
            ".proposed-choice-list:not(.has-one-choice) .metadata-choice"
        )
        expect(stacked).to_have_count(3)
        assert stacked.nth(0).bounding_box()["y"] < stacked.nth(1).bounding_box()["y"]

        assert activity_failures == 1
        assert consent_payloads == [
            {
                "grants": [
                    {
                        "library": "Spoken stories",
                        "destinations": ["authors", "cover", "title"],
                    }
                ]
            }
        ]

        before_navigation = documents
        page.get_by_role("link", name="Library", exact=True).click()
        page.get_by_role("heading", name="Works", exact=True).wait_for()
        page.locator(".attention-toggle").click()
        page.locator(".attention-rail h2").get_by_text(
            "Attention", exact=True
        ).wait_for()
        # Six field rows, grouped under four works (#1284).
        assert page.locator(".attention-queue-item").count() == 6
        assert page.locator(".attention-work-group").count() == 4
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 390
        attention_link = page.locator(".attention-queue-item").first
        assert "item-1" not in page.locator(".attention-rail").inner_text()
        page.evaluate(
            "() => document.body.dataset.persistentDocument = 'rich-attention'"
        )
        before_detail = documents
        attention_link.click()
        page.locator(".workspace-detail .decision-canvas").wait_for()
        assert (
            page.evaluate("() => document.body.dataset.persistentDocument")
            == "rich-attention"
        )
        assert documents == before_detail
        linked_choices = page.locator(".workspace-detail .direct-choice-grid")
        assert "Current <script> title" in linked_choices.inner_text()
        assert linked_choices.locator(".choice-select").count() == 4
        assert linked_choices.locator(".choice-evidence-toggle").count() == 4
        page.go_back()
        page.locator(".attention-rail").wait_for()
        page.go_back()
        page.get_by_role("heading", name="Works", exact=True).wait_for()
        for control in page.locator(
            ".library-lens-picker select, .library-pager button, .library-work-row"
        ).all():
            assert control.bounding_box()["height"] >= 44
        expect(page.get_by_role("combobox", name="Filter works")).to_be_visible()
        compact_title = (
            page.locator(".library-work-row")
            .filter(has_text=LONG_TITLE)
            .locator(".library-work-title")
        )
        assert compact_title.inner_text() == LONG_TITLE
        assert UNBROKEN_TITLE_SEGMENT in compact_title.inner_text()
        assert compact_title.evaluate(
            "node => node.scrollWidth"
        ) <= compact_title.evaluate("node => node.parentElement.clientWidth")
        assert compact_title.bounding_box()["height"] <= 44
        assert (
            compact_title.evaluate("node => getComputedStyle(node).whiteSpace")
            == "normal"
        )
        assert (
            compact_title.evaluate("node => getComputedStyle(node).webkitLineClamp")
            == "2"
        )
        assert (
            compact_title.evaluate("node => getComputedStyle(node).overflowWrap")
            == "anywhere"
        )
        assert page.evaluate("() => document.documentElement.scrollWidth") <= 390
        assert documents == before_navigation
        stage[0] = "policy:chapters-and-preview"
        page.get_by_role("link", name="Policy", exact=True).click()
        page.get_by_role("heading", name="Library policy").wait_for()
        section_picker = page.get_by_role("combobox", name="Policy section")
        section_picker.click()
        page.get_by_role("option", name="Curation").click()
        expect(page.locator("#policy-curation")).to_be_focused()
        assert page.evaluate(_SHORT_SUMMARIES) == []
        cover_policy = page.get_by_role("region", name="Cover")
        cover_policy.get_by_text(
            "Use a confirmed cover. A current cover is replaced only as Current covers allows.",
            exact=True,
        ).wait_for()
        automatic_cover = cover_policy.get_by_role("button", name="Automatic")
        expect(automatic_cover).to_be_enabled()
        expect(cover_policy.get_by_role("button", name="Ask me")).to_have_attribute(
            "aria-pressed", "true"
        )
        # One option is left, so it is shown and not offered: the measured
        # rules and Current covers decide replacement (#1363).
        cover_representation = cover_policy.get_by_role("combobox", name="Cover option")
        expect(cover_representation).to_be_disabled()
        expect(cover_representation).to_have_text("Fill from confirmed covers")
        automatic_cover.click()
        expect(automatic_cover).to_have_attribute("aria-pressed", "true")
        cover_policy.get_by_role("button", name="Ask me").click()
        expect(cover_policy.get_by_role("button", name="Ask me")).to_have_attribute(
            "aria-pressed", "true"
        )
        cover_help = cover_policy.locator("details").filter(
            has=page.get_by_text("What this changes", exact=True)
        )
        assert cover_help.evaluate("node => node.open") is False
        assert (
            cover_help.evaluate(
                "node => getComputedStyle(node.querySelector('summary'), '::after')"
                ".content"
            )
            == '"\u25b8"'
        )
        cover_help.get_by_text("What this changes", exact=True).click()
        capture_visual_proof("policy-field-guidance")
        assert cover_help.evaluate("node => node.open") is True
        assert cover_help.locator("li").count() >= 1
        assert (
            cover_help.evaluate(
                "node => getComputedStyle(node.querySelector('summary'), '::after')"
                ".content"
            )
            == '"\u25be"'
        )
        cover_help.get_by_text("What this changes", exact=True).click()
        capture_visual_proof("policy-cover")
        section_picker.click()
        page.get_by_role("option", name="Identity").click()
        expect(page.locator("#policy-identity")).to_be_focused()
        subtitle_policy = page.get_by_role("region", name="Subtitle", exact=True)
        expect(subtitle_policy.get_by_role("button", name="Automatic")).to_be_enabled()
        assert "Automatic not offered" not in subtitle_policy.inner_text()
        expect(
            subtitle_policy.get_by_role("combobox", name="Subtitle option")
        ).to_have_text("Fill only when empty")
        capture_visual_proof("policy-subtitle-automatic")
        page.locator(".cm-finish-tray").get_by_text(
            "Draft matches the active policy", exact=True
        ).wait_for()
        expect(
            page.get_by_role("region", name="Active Automatic policy")
        ).to_be_visible()
        expect(
            page.get_by_text("1 of 14 field rules uses Automatic in the active policy.")
        ).to_be_visible()
        expect(
            page.get_by_role("link", name="Review write permissions in Activity")
        ).to_have_attribute("href", re.compile(r"/activity.*#activity-consent$"))
        page.locator(".cm-policy-mode summary").click()
        page.get_by_role("button", name="Review return to Automatic").click()
        return_review = page.get_by_role("region", name="Review return to Automatic")
        expect(return_review.get_by_text("Resume automatic decisions?")).to_be_visible()
        return_review.get_by_role("button", name="Cancel", exact=True).click()
        page.get_by_text(
            "Preview records what Automatic would do. Nothing is decided or written.",
            exact=True,
        ).wait_for()
        page.get_by_text(
            "2 recent Preview results. None was decided or written.", exact=True
        ).wait_for()
        page.get_by_role(
            "heading", name="Activation completed with failures"
        ).wait_for()
        page.get_by_role("button", name="Retry failed works").wait_for()
        page.get_by_role(
            "button", name="Release the hold on Title", exact=True
        ).wait_for()
        page.get_by_role("region", name="Title and subtitle").get_by_role(
            "button", name="Ignore"
        ).click()
        page.get_by_text("Draft has unreviewed changes", exact=False).first.wait_for()
        page.get_by_role("button", name="Validate and preview").click()
        page.get_by_text("Impact preview ready.", exact=False).wait_for()
        # Focus follows the command to its result instead of falling to the
        # page while it validates (#1288).
        expect(page.locator(".cm-policy-result")).to_be_focused()
        primary = page.locator(".cm-policy-preview-list")
        # Each changed field is a row of three values under its library and
        # field, grouped by what the draft does (#1524).
        expect(primary.locator(".policy-preview-library > h3")).to_have_text(
            ["Household ebooks"]
        )
        assert [
            (
                field.locator("h4").inner_text(),
                field.locator(".write-plan-chooser").all_text_contents(),
                field.locator(".write-plan-row").count(),
            )
            for field in primary.locator(".write-plan-field").all()
        ] == [
            ("Subtitle", ["Filled"], 1),
            ("Series", ["Changed"], 1),
            ("Genres", ["Changed"], 1),
            ("Description", ["Filled"], 1),
            ("ISBN", ["Filled"], 1),
            ("ASIN", ["Filled"], 1),
            ("Publisher", ["Changed"], 1),
            ("Cover", ["Filled"], 1),
        ]
        cover = primary.locator(".write-plan-field").last
        assert cover.locator("dd").all_text_contents() == [
            "Not set",
            "Suggests a confirmed cover",
            "Fills the empty cover",
        ]
        expect(cover.locator(".write-plan-why")).to_have_count(0)
        expect(primary.locator("img")).to_have_count(0)
        expect(primary.get_by_text("Tag handling is off.", exact=False)).to_have_count(
            0
        )
        page.get_by_text(
            "Ebooks: 1 sampled work · 8 fields affected", exact=False
        ).wait_for()
        expect(page.get_by_role("button", name="Show 2 more outcomes")).to_have_count(0)
        projected_context = page.locator(".cm-policy-projected-context")
        assert projected_context.evaluate("node => node.open") is False
        projected_context.get_by_text(
            "Same under both policies (2)", exact=True
        ).click()
        assert projected_context.evaluate("node => node.open") is True
        expect(
            projected_context.get_by_text(re.compile(r"^Policy change( ·|\.)"))
        ).to_have_count(0)
        expect(
            projected_context.get_by_text("Safe visible description <3", exact=False)
        ).to_have_count(0)
        projected_context.get_by_text("Tag handling is off.", exact=False).wait_for()
        # A row no longer repeats the summary's "No policy change" (#1765).
        expect(
            projected_context.get_by_text("No policy change", exact=False)
        ).to_have_count(0)
        projected_context.get_by_text(
            "Same under both policies (2)", exact=True
        ).click()
        assert projected_context.evaluate("node => node.open") is False
        page.get_by_role("button", name="Sign out").click()
        page.get_by_text("This tab cannot save changes", exact=False).wait_for()
        fail_policy_persistently = True
        stage[0] = "policy:asset-failure-recovery"
        policy_file_requests.clear()
        page.goto("https://react-platform.invalid/policy?section=identity")
        page.get_by_role(
            "heading", name="The new version could not be loaded"
        ).wait_for()
        assert documents == (before_navigation + 2)
        # Before the recovery reload the failed page file was asked for
        # afresh: Safari's engine would otherwise answer a failed modulepreload
        # from memory after the reload and never ask again (#2596).
        assert policy_file_requests.index("fetch") < len(policy_file_requests) - 1, (
            policy_file_requests
        )
        # The reload follows the fresh requests for the preloaded files, so
        # the heading is still the old document's until the new one loads.
        with page.expect_event("load"):
            page.get_by_role("button", name="Reload", exact=True).click()
        page.get_by_role(
            "heading", name="The new version could not be loaded"
        ).wait_for()
        assert documents == (before_navigation + 3)
        expected_chunk_errors = [
            error
            for error in errors
            if "503 (Service Unavailable)" in error or "ChunkRecoveryError" in error
        ]
        expected_ambiguous_errors = [
            error for error in errors if "net::ERR_FAILED" in error
        ]
        assert len(expected_chunk_errors) >= 2
        assert [
            error
            for error in errors
            if error not in expected_chunk_errors
            and error not in expected_ambiguous_errors
        ] == []
        assert expected_ambiguous_errors == (
            ["Failed to load resource: net::ERR_FAILED"] * ambiguous_decisions
        )
        decision_request_failures = [
            failure for failure in failed_requests if failure[2] == "net::ERR_FAILED"
        ]
        assert len(decision_request_failures) == ambiguous_decisions, failed_requests
        for failed_method, failed_url, failed_reason in decision_request_failures:
            assert failed_method == "POST"
            assert failed_url.startswith(
                "https://react-platform.invalid/api/v1/review-cases/"
            ) and failed_url.endswith("/decisions"), failed_url
            assert failed_reason == "net::ERR_FAILED"
        assert [
            failure
            for failure in failed_requests
            if failure[2] not in {"net::ERR_ABORTED", "net::ERR_FAILED"}
        ] == []


_NAMED_CLIP = """node => {
  const clipped = node.scrollWidth - node.clientWidth;
  const box = node.getBoundingClientRect();
  const viewport = document.documentElement.clientWidth;
  const name = `${node.className || node.tagName} "${node.textContent.trim().slice(0, 32)}"`;
  return [
    ...(clipped > 0 ? [`${name} is clipped by ${clipped}px`] : []),
    ...(box.left < 0 || box.right > viewport ? [`${name} is off screen`] : []),
  ];
}"""


# Every Activity row's category pill and time, named by the row they belong to.
# A pill may wrap between words but never inside one, and never runs out of its
# box; a compact time track is never narrower than the time or day it holds;
# and no cell runs past the row that holds it.
_ROW_LABELS = """(compact) => [...document.querySelectorAll('.cm-activity-event-group article')]
  .flatMap(row => {
    const work = row.querySelector('.cm-activity-work');
    const name = `${work?.querySelector('strong')?.textContent} (${work?.querySelector('span')?.textContent})`;
    const found = [];
    const pill = row.querySelector('.cm-activity-category');
    const walker = document.createTreeWalker(pill, NodeFilter.SHOW_TEXT);
    for (let text = walker.nextNode(); text; text = walker.nextNode())
      for (const match of text.data.matchAll(/\\S+/g)) {
        const range = document.createRange();
        range.setStart(text, match.index);
        range.setEnd(text, match.index + match[0].length);
        const tops = new Set([...range.getClientRects()].filter(rect => rect.width > 0)
          .map(rect => Math.round(rect.top)));
        if (tops.size > 1) found.push(`the ${name} pill splits "${match[0]}"`);
      }
    const words = document.createRange();
    words.selectNodeContents(pill);
    if (pill.scrollWidth > pill.clientWidth ||
        words.getBoundingClientRect().right > pill.getBoundingClientRect().right + 1)
      found.push(`the ${name} pill "${pill.textContent}" runs out of its box`);
    const style = getComputedStyle(row);
    const edge = row.getBoundingClientRect().right - parseFloat(style.borderRightWidth) -
      parseFloat(style.paddingRight);
    for (const cell of row.children) {
      const past = Math.round(cell.getBoundingClientRect().right - edge);
      if (past > 1)
        found.push(`the ${name} ${cell.className || cell.tagName.toLowerCase()} ` +
          `"${cell.textContent.trim().slice(0, 24)}" runs ${past}px past its row`);
    }
    const time = row.querySelector(':scope > time');
    if (compact && time.scrollWidth > time.clientWidth)
      found.push(`the ${name} time "${time.textContent}" is ` +
        `${time.scrollWidth - time.clientWidth}px wider than its track`);
    return found;
  })"""


def test_activity_gathers_a_preparations_checks_and_names_an_unknown_filter() -> None:
    """One preparation's automatic checks read as one row that opens onto each
    check, and an address naming no known filter says so (#1281)."""
    bundle = load_react_asset_bundle(Path(os.environ["ML_REACT_ASSET_DIR"]))
    assert isinstance(bundle, ReactAssetBundle)
    widened = False
    checks_gone = False

    def fulfill(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if path in ("/api/v1/updates", "/api/v1/library/visit"):
            route.fulfill(status=204, body="")
        elif path == "/api/v1/appearance":
            route.fulfill(
                content_type="application/json",
                body=json.dumps({"reduced_motion": "follow_system"}),
            )
        elif (
            preview := synthetic_preview_key(path, urlsplit(route.request.url).query)
        ) is not None:
            route.fulfill(content_type="image/png", body=synthetic_preview(preview))
        elif path.startswith("/api/v1/"):
            payload = rich_payload(route.request.url)
            if path == "/api/v1/activity":
                # One page shows no pager, so the ledger reads as three pages
                # for the pagination checks below.
                ledger = cast("dict[str, Any]", payload)["ledger"]
                ledger |= {"page_count": 3, "total": 3 * ledger["page_size"]}
            if checks_gone and path == "/api/v1/activity":
                activity = cast("dict[str, list[dict[str, object]]]", payload)
                activity["events"] = [
                    event for event in activity["events"] if not event["check_group"]
                ]
            route.fulfill(content_type="application/json", body=json.dumps(payload))
        elif path.startswith("/assets/review-app/"):
            relative = path.removeprefix("/assets/review-app/")
            css = relative.endswith(".css")
            body = bundle.read(relative)
            route.fulfill(
                content_type=_asset_type(relative),
                body=body + _WIDER_TEXT.encode() if css and widened else body,
            )
        elif route.request.resource_type == "document":
            route.fulfill(
                content_type="text/html",
                headers={
                    "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
                },
                body=bundle.read(bundle.entry)
                .decode("utf-8")
                .replace(
                    "<body>",
                    f'<body data-build-identity="{_BUILD_IDENTITY}" data-csrf-token="{"b" * 32}">',
                ),
            )
        else:
            route.fulfill(status=404, body="")

    capture = os.environ.get("ML_VISUAL_CAPTURE_DIR")
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.route("**/*", fulfill)
        page.goto("https://react-platform.invalid/activity")
        page.get_by_role("heading", name="Activity", exact=True).wait_for()
        checks = page.locator("article.is-checks")
        toggle = checks.get_by_role("button")
        expect(checks).to_have_count(1)
        expect(checks).to_contain_text("Synthetic checked work")
        expect(checks.get_by_text("Checked 3 fields, no changes")).to_be_visible()
        assert "Checked 3 fields, no changes" in checks.aria_snapshot()
        expect(checks).to_contain_text("No change needed")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        expect(page.locator(".cm-activity-checks")).to_have_count(0)

        toggle.click()
        expect(toggle).to_have_attribute("aria-expanded", "true")
        members = page.locator(".cm-activity-checks > li")
        expect(members).to_have_count(3)
        expect(members.locator("article")).to_have_count(3)
        expect(members.nth(2).locator("time")).to_contain_text("2025")
        expect(members.nth(1).locator("time")).not_to_contain_text("2025")
        assert members.locator("article").all_inner_texts()[1].count("Left ISBN") == 1
        for index in range(3):
            expect(
                members.nth(index).get_by_role("button", name="Details")
            ).to_have_count(1)
        member = members.nth(1).get_by_role("button", name="Details")
        member.click()
        expect(member).to_have_attribute("aria-expanded", "true")
        expect(members.nth(1).locator(".cm-activity-evidence")).to_be_visible()
        member.click()
        expect(members.nth(1).locator(".cm-activity-evidence")).to_have_count(0)

        toggle.click()
        expect(page.locator(".cm-activity-checks")).to_have_count(0)
        expect(toggle).to_be_focused()
        page.keyboard.press("Enter")
        expect(members).to_have_count(3)
        page.keyboard.press("Tab")
        expect(members.nth(0).get_by_role("button", name="Details")).to_be_focused()
        page.keyboard.press("Shift+Tab")
        page.keyboard.press("Enter")
        expect(page.locator(".cm-activity-checks")).to_have_count(0)
        expect(toggle).to_be_focused()

        # A tab switch blurs the focused check without moving focus. When the
        # next refetch removes its row, focus goes to the ledger heading.
        page.keyboard.press("Enter")
        members.nth(0).get_by_role("button", name="Details").focus()
        page.evaluate(
            """() => {
              document.activeElement.dispatchEvent(
                new FocusEvent('focusout', { bubbles: true }));
              window.dispatchEvent(new FocusEvent('blur'));
            }"""
        )
        checks_gone = True
        expect(page.locator("article.is-checks")).to_have_count(0, timeout=15_000)
        expect(page.locator("#activity-ledger-title")).to_be_focused()
        checks_gone = False

        notice = page.locator(".cm-activity-filter-notice")
        expect(notice).to_have_text("")
        page.goto("https://react-platform.invalid/activity?eventType=owner_choice")
        expect(
            page.get_by_role("status").filter(has_text="not recognised")
        ).to_have_text("That activity filter is not recognised. Showing all events.")
        page.get_by_role("button", name="Policy changes").click()
        expect(notice).to_have_text("")

        # Every row's promises, the new row's whole labels, the pagination and
        # every row's pill and time, as installed and with each glyph widened
        # as hosted Linux fonts render, light with motion and dark with reduced
        # motion.
        for widened, dark in (
            (False, False),
            (False, True),
            (True, False),
            (True, True),
        ):
            scheme = "dark" if dark else "light"
            page.emulate_media(
                color_scheme="dark" if dark else "light",
                reduced_motion="reduce" if dark else "no-preference",
            )
            page.goto("https://react-platform.invalid/activity?eventType=owner_choice")
            page.locator("article.is-checks").get_by_role("button").click()
            expect(members).to_have_count(3)
            # An open member's indented row carries the longest label.
            members.nth(0).get_by_role("button", name="Details").click()
            expect(
                members.nth(0).get_by_role("button", name="Hide details")
            ).to_be_visible()
            expect(page.locator("html")).to_have_attribute("data-theme", scheme)
            for width in (1440, 1100, 884, 761, 760, 390, 320):
                page.set_viewport_size({"width": width, "height": 900})
                page.evaluate("() => document.documentElement.offsetWidth")
                where = f"{scheme}{' widened' if widened else ''} at {width}px"
                assert page.evaluate(_ROW_PROMISES, width <= 760) == [], where
                labels = page.evaluate(_ROW_LABELS, width <= 760)
                assert labels == [], f"{where}: {labels}"
                failures = [
                    failure
                    for selector in (
                        ".is-checks .cm-activity-change",
                        ".is-checks button",
                        ".cm-activity-filter-notice",
                        ".cm-activity-pagination-nav button",
                    )
                    for node in page.locator(selector).all()
                    for failure in node.evaluate(_NAMED_CLIP)
                ]
                assert failures == [], f"{where}: {failures}"
                # A check on another day names that day without running into
                # the category beside it.
                overlaps = page.locator(".cm-activity-checks time").evaluate_all(
                    """times => times.filter(time => {
                        const text = document.createRange();
                        text.selectNodeContents(time);
                        return text.getBoundingClientRect().right >
                            time.nextElementSibling.getBoundingClientRect().left;
                    }).map(time => time.textContent)"""
                )
                assert overlaps == [], f"{where}: {overlaps} overlap their category"
                split = page.evaluate(
                    _POLICY_MID_WORD,
                    ".is-checks .cm-activity-change, .cm-activity-filter-notice, "
                    ".cm-activity-pagination-nav",
                )
                assert split == [], f"{where}: words split {split}"
                document = page.evaluate("() => document.documentElement.scrollWidth")
                assert document <= width, f"{where}: the page is {document}px wide"
                if capture is not None:
                    Path(capture).mkdir(parents=True, exist_ok=True)
                    page.screenshot(
                        path=str(
                            Path(capture) / f"activity-checks-{width}-{scheme}"
                            f"{'-wide' if widened else ''}.png"
                        ),
                        full_page=True,
                    )


_FOCUS_ON_BODY = (
    "() => document.activeElement === null || document.activeElement === document.body"
)

# The compact status and account recovery links retain distinct, non-overlapping
# touch targets when text wraps (#3058).
_THROTTLE_ENTRY_LAYOUT = """() => {
  const links = [...document.querySelectorAll('.settings-source-status, .settings-source-recovery a')];
  const found = [];
  links.forEach((link, index) => {
    for (const other of links.slice(index + 1))
      for (const a of link.getClientRects())
        for (const b of other.getClientRects()) {
          const across = Math.min(a.right, b.right) - Math.max(a.left, b.left);
          const down = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
          if (across > 0 && down > 0)
            found.push('Source recovery targets overlap');
        }
  });
  return { found, targets: links.map(link => [
    link.textContent, Math.min(...[...link.getClientRects()].map(rect => rect.height))
  ]) };
}"""


# A retry time and its meridiem never wrap apart. With `sweep`, each entry is
# narrowed step by step so every line break position is tried (#1282 R3 F8).
_TIME_TOGETHER = """(sweep) => {
  const found = new Set();
  let times = 0;
  const check = (span) => {
    const walker = document.createTreeWalker(span, NodeFilter.SHOW_TEXT);
    for (let text = walker.nextNode(); text; text = walker.nextNode())
      for (const match of text.data.matchAll(/\\d{1,2}[:.]\\d{2}(?:\\s*[AaPp]\\.?\\s?[Mm]\\.?)?/g)) {
        times += 1;
        const range = document.createRange();
        range.setStart(text, match.index);
        range.setEnd(text, match.index + match[0].length);
        const tops = new Set([...range.getClientRects()].filter(rect => rect.width > 0)
          .map(rect => Math.round(rect.top)));
        if (tops.size > 1)
          found.add(`"${match[0]}" wraps apart in ${span.querySelector('strong').textContent}`);
      }
  };
  for (const span of document.querySelectorAll('.settings-source-recovery p:has(strong)')) {
    if (!sweep) { check(span); continue; }
    const item = span;
    // Narrower than the time itself, any break is the only way to fit it.
    const floor = Math.max(0, ...[...span.textContent.matchAll(
      /\\d{1,2}[:.]\\d{2}(?:\\s*[AaPp]\\.?\\s?[Mm]\\.?)?/g)].map(match => {
      const probe = document.createElement('span');
      probe.style.whiteSpace = 'nowrap';
      probe.textContent = match[0];
      span.append(probe);
      const width = probe.getBoundingClientRect().width;
      probe.remove();
      return width;
    }));
    for (let width = item.getBoundingClientRect().width; width > floor + 2; width -= 2) {
      item.style.maxWidth = `${width}px`;
      check(span);
    }
    item.style.removeProperty('max-width');
  }
  return { found: [...found], times };
}"""

# Each remedy link's keyboard focus ring: a 3 px outline that crosses no word
# of its entry outside the line it rings, at 3:1 against the notice (#1282 R5).
_REMEDY_RING = """() => {
  const channel = value => {
    const c = value / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  };
  const luminance = color => {
    const values = color.match(/[\\d.]+/g).map(Number);
    const rgb = color.startsWith('color(') ? values.slice(0, 3).map(v => v * 255)
      : values.slice(0, 3);
    return 0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2]);
  };
  const contrast = (a, b) => {
    const [high, low] = [luminance(a), luminance(b)].sort((x, y) => y - x);
    return (high + 0.05) / (low + 0.05);
  };
  const found = [];
  const contrasts = [];
  for (const link of document.querySelectorAll('.settings-source-status, .settings-source-recovery a')) {
    link.focus({ focusVisible: true });
    const ring = [link, ...link.querySelectorAll('*')].find(node => {
      const style = getComputedStyle(node);
      return style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) >= 3;
    });
    if (!ring) {
      found.push(`"${link.textContent}" has no 3px focus ring`);
      continue;
    }
    const style = getComputedStyle(ring);
    const reach = parseFloat(style.outlineOffset) + parseFloat(style.outlineWidth);
    const item = link.parentElement;
    const words = [];
    const walker = document.createTreeWalker(item, NodeFilter.SHOW_TEXT);
    for (let text = walker.nextNode(); text; text = walker.nextNode())
      for (const match of text.data.matchAll(/\\S+/g)) {
        const range = document.createRange();
        range.setStart(text, match.index);
        range.setEnd(text, match.index + match[0].length);
        for (const rect of range.getClientRects())
          if (rect.width > 0) words.push([match[0], rect]);
      }
    for (const line of [...ring.getClientRects()].filter(rect => rect.width > 0)) {
      const inside = rect => rect.left >= line.left - 0.5 && rect.right <= line.right + 0.5 &&
        rect.top >= line.top - 0.5 && rect.bottom <= line.bottom + 0.5;
      for (const [word, rect] of words) {
        if (inside(rect)) continue;
        const across = Math.min(line.right + reach, rect.right) - Math.max(line.left - reach, rect.left);
        const down = Math.min(line.bottom + reach, rect.bottom) - Math.max(line.top - reach, rect.top);
        if (across > 0.5 && down > 0.5)
          found.push(`the ring of "${link.textContent}" crosses "${word}" by ${Math.round(down)}px`);
      }
    }
    contrasts.push([link.textContent, contrast(style.outlineColor,
      getComputedStyle(link.closest('.provider-throttle-notice, .settings-source-recovery')).backgroundColor)]);
  }
  document.activeElement?.blur();
  return { found, contrasts };
}"""

# The Retry outcome on show: where it sits against the control and how it is
# marked (#1282 R3 F6).
_RETRY_OUTCOME = """() => {
  const notice = document.querySelector('.provider-throttle-notice');
  const button = notice.querySelector('.provider-throttle-retry button');
  const shown = [...notice.querySelectorAll('[role=status], [role=alert]')]
    .find(node => node.textContent.trim());
  const style = getComputedStyle(shown);
  const box = shown.getBoundingClientRect();
  return {
    role: shown.getAttribute('role'),
    mark: getComputedStyle(shown, '::before').content,
    color: style.color,
    ink: getComputedStyle(document.body).color,
    line: parseFloat(style.lineHeight),
    distance: box.top - button.parentElement.getBoundingClientRect().bottom,
    aboveList: box.top < notice.querySelector('.settings-source-status').getBoundingClientRect().top,
  };
}"""


def test_library_and_settings_show_provider_throttling_with_one_retry_now() -> None:
    """Each throttled source reads once per library, Retry now sends one request
    per press and answers in a mounted region, and nothing clips (#1282)."""
    bundle = load_react_asset_bundle(Path(os.environ["ML_REACT_ASSET_DIR"]))
    assert isinstance(bundle, ReactAssetBundle)
    widened = False
    slow_settings = False
    retries: list[str] = []
    held: list[Route] = []

    def fulfill(route: Route) -> None:
        path = urlsplit(route.request.url).path
        if path in ("/api/v1/updates", "/api/v1/library/visit"):
            route.fulfill(status=204, body="")
        elif path == "/api/v1/appearance":
            route.fulfill(
                content_type="application/json",
                body=json.dumps({"reduced_motion": "follow_system"}),
            )
        elif path == "/api/v1/provider-recovery/retry":
            assert route.request.method == "POST"
            assert json.loads(route.request.post_data or "") == {
                "expected_generation": 1
            }
            retries.append(route.request.headers.get("x-csrf-token", ""))
            if len(retries) == 1:
                # Held until the test releases it, so the press stays pending.
                held.append(route)
                return
            route.fulfill(
                status=409,
                content_type="application/json",
                body=json.dumps(
                    {
                        "error": {"code": "provider_recovery_stale"},
                        "schema_version": "review-error-v1",
                    }
                ),
            )
        elif (
            preview := synthetic_preview_key(path, urlsplit(route.request.url).query)
        ) is not None:
            route.fulfill(content_type="image/png", body=synthetic_preview(preview))
        elif path.startswith("/api/v1/"):
            try:
                payload = rich_payload(route.request.url)
            except AssertionError:
                route.fulfill(status=404, body="")
                return
            if path == "/api/v1/settings" and slow_settings:
                time.sleep(0.25)
            route.fulfill(content_type="application/json", body=json.dumps(payload))
        elif path.startswith("/assets/review-app/"):
            relative = path.removeprefix("/assets/review-app/")
            css = relative.endswith(".css")
            body = bundle.read(relative)
            route.fulfill(
                content_type=_asset_type(relative),
                body=body + _WIDER_TEXT.encode() if css and widened else body,
            )
        elif route.request.resource_type == "document":
            route.fulfill(
                content_type="text/html",
                headers={
                    "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
                },
                body=bundle.read(bundle.entry)
                .decode("utf-8")
                .replace(
                    "<body>",
                    f'<body data-build-identity="{_BUILD_IDENTITY}" data-csrf-token="{"b" * 32}">',
                ),
            )
        else:
            route.fulfill(status=404, body="")

    capture = os.environ.get("ML_VISUAL_CAPTURE_DIR")
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.route("**/*", fulfill)
        page.goto("https://react-platform.invalid/library?lens=all")
        cue = page.get_by_role("button", name=re.compile("View source details"))
        expect(cue).to_contain_text("10,215 lookups delayed")
        for width in (1440, 390, 320):
            page.set_viewport_size({"width": width, "height": 900})
            cue.click()
            sources = page.get_by_role("region", name="Source lookups", exact=True)
            expect(sources.get_by_role("listitem")).to_have_count(4)
            expect(sources.get_by_role("heading")).to_be_focused()
            expect(sources.get_by_role("heading")).to_be_in_viewport()
            assert sources.get_by_role("listitem").first.evaluate(
                """node => {
                    const row = node.getBoundingClientRect();
                    const panel = node.closest('.preparation-popover').getBoundingClientRect();
                    return row.top >= panel.top && row.bottom <= panel.bottom;
                }"""
            )
            expect(sources.get_by_role("button", name="Retry now")).to_be_visible()
            page.keyboard.press("Escape")
            expect(cue).to_be_focused()
            assert page.evaluate("() => document.documentElement.scrollWidth") <= width
        # A short viewport makes the masthead static. Opening the still-visible
        # Library cue must bring its popover heading back from above the viewport.
        page.set_viewport_size({"width": 390, "height": 400})
        expect(page.locator("html")).to_have_attribute("data-masthead", "static")
        cue.evaluate(
            "node => scrollTo(0, scrollY + node.getBoundingClientRect().top - 80)"
        )
        assert (
            page.locator(".masthead").evaluate(
                "node => node.getBoundingClientRect().bottom"
            )
            < 0
        )
        expect(cue).to_be_in_viewport()
        cue.click()
        heading = page.get_by_role("heading", name="Source lookups", exact=True)
        expect(heading).to_be_focused()
        expect(heading).to_be_in_viewport(ratio=1)
        assert heading.evaluate(
            "node => { const b = node.getBoundingClientRect(); return node.contains(document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2)); }"
        )
        page.keyboard.press("Escape")
        expect(cue).to_be_focused()
        page.set_viewport_size({"width": 1440, "height": 900})
        page.goto("https://react-platform.invalid/settings?group=providers")
        notice = page.get_by_role("region", name="Source lookups waiting to retry")
        expect(notice.get_by_role("listitem")).to_have_count(0)
        source_status = notice.get_by_role(
            "link", name="Metadata sources 3 need you · 1 retrying"
        )
        expect(source_status).to_be_visible()
        expect(page.get_by_text(re.compile("214 lookups waiting"))).to_be_visible()
        expect(page.get_by_text(re.compile("1 lookup waiting"))).to_be_visible()
        expect(page.get_by_text(re.compile("10,000 lookups waiting"))).to_be_visible()
        status = notice.get_by_role("status")
        alert = notice.get_by_role("alert")
        expect(status).to_have_text("")
        expect(alert).to_have_text("")

        # Keyboard: Enter presses Retry now; while it is pending, neither a
        # second Enter nor a click sends anything.
        retry = notice.get_by_role("button", name="Retry now")
        retry.focus()
        page.keyboard.press("Enter")
        busy = notice.locator(".provider-throttle-retry button")
        expect(busy).to_have_attribute("aria-busy", "true")
        expect(busy).to_have_attribute("aria-disabled", "true")
        expect(busy).to_have_text("Retrying…")
        page.keyboard.press("Enter")
        busy.click(force=True)  # aria-disabled is "not enabled" to Playwright
        page.wait_for_timeout(500)
        assert len(retries) == 1, retries
        assert retries[0] == "b" * 32
        expect(busy).to_be_focused()
        settings = cast(
            "dict[str, dict[str, object]]", rich_payload("/api/v1/settings")
        )
        settings["document"] |= {"revision": 2, "provider_recovery_generation": 2}
        held.pop().fulfill(content_type="application/json", body=json.dumps(settings))
        expect(status).to_have_text("Every waiting lookup is retrying now.")
        expect(retry).to_be_focused()
        assert not page.evaluate(_FOCUS_ON_BODY)
        accepted = page.evaluate(_RETRY_OUTCOME)
        assert accepted["role"] == "status", accepted
        assert not accepted["aboveList"], accepted
        assert 0 <= accepted["distance"] <= accepted["line"], accepted
        # Pending is ink with no glyph: only the line that says every waiting
        # lookup got an answer takes the accent and the tick (#1494).
        assert accepted["mark"] in ("none", "normal"), accepted
        assert accepted["color"] == accepted["ink"], accepted

        # The second press is stale: the alert says so and nothing moves focus.
        page.keyboard.press("Enter")
        expect(alert).to_have_text("Retry now was already pressed elsewhere.")
        assert len(retries) == 2, retries
        expect(status).to_have_text("")
        expect(retry).to_be_focused()
        refused = page.evaluate(_RETRY_OUTCOME)
        assert refused["role"] == "alert", refused
        assert not refused["aboveList"], refused
        assert 0 <= refused["distance"] <= refused["line"], refused
        # Marked apart by its glyph as well as its colour, never colour alone.
        assert refused["mark"] not in ("none", "normal"), refused
        assert refused["color"] != accepted["color"], (accepted, refused)
        swept = page.evaluate(_TIME_TOGETHER, True)
        assert swept["times"] > 0 and swept["found"] == [], swept

        # The remedy opens Settings at Metadata sources, which carries the same
        # notice and no generation number.
        source_status.click()
        page.wait_for_url("**/settings?group=providers")
        expect(notice).to_be_visible()
        expect(notice.get_by_role("button", name="Retry now")).to_be_visible()
        page.goto("https://react-platform.invalid/settings?group=background")
        page.get_by_role("spinbutton", name="Request timeout").wait_for()
        expect(page.get_by_text("Provider recovery generation")).to_have_count(0)

        # Arriving at Settings by a remedy or the nav link, focus stays in the
        # route after the loading state that held it unmounts (#1282 R3 F7).
        # The settings read is slowed so that state is always there.
        slow_settings = True
        arrivals = []
        for attempt in range(5):
            for via in ("remedy", "nav"):
                page.goto("https://react-platform.invalid/library?lens=all")
                page.get_by_role(
                    "button", name=re.compile("View source details")
                ).click()
                source_entries = page.get_by_role(
                    "region", name="Source lookups", exact=True
                ).get_by_role("listitem")
                link = (
                    source_entries.nth(1).get_by_role("link")
                    if via == "remedy"
                    else page.get_by_role("navigation").get_by_role(
                        "link", name="Settings", exact=True
                    )
                )
                link.click()
                page.locator("section.settings-route").wait_for()
                page.evaluate(_TWO_FRAMES)
                arrivals.append((attempt, via, page.evaluate(_FOCUSED)))
        assert {focused for *_, focused in arrivals} == {"SECTION.settings-route"}, (
            arrivals
        )
        slow_settings = False

        for widened, dark in (
            (False, False),
            (False, True),
            (True, False),
            (True, True),
        ):
            scheme = "dark" if dark else "light"
            page.emulate_media(
                color_scheme="dark" if dark else "light",
                reduced_motion="reduce" if dark else "no-preference",
            )
            for route in ("/settings?group=providers",):
                page.goto(f"https://react-platform.invalid{route}")
                expect(source_status).to_be_visible()
                expect(page.locator("html")).to_have_attribute("data-theme", scheme)
                for width in (1440, 1100, 884, 761, 760, 390, 320):
                    page.set_viewport_size({"width": width, "height": 900})
                    page.evaluate("() => document.documentElement.offsetWidth")
                    where = (
                        f"{route} {scheme}{' widened' if widened else ''} at {width}px"
                    )
                    failures = [
                        failure
                        for selector in (
                            ".settings-source-recovery",
                            ".settings-source-recovery p:has(strong)",
                            ".provider-throttle-notice a",
                            ".provider-throttle-retry button",
                            ".provider-throttle-retry small",
                            ".preparation-activity > button",
                        )
                        for node in page.locator(selector).all()
                        for failure in node.evaluate(_NAMED_CLIP)
                    ]
                    assert failures == [], f"{where}: {failures}"
                    _fits_its_container(page, ".provider-throttle-notice", width)
                    layout = page.evaluate(_THROTTLE_ENTRY_LAYOUT)
                    assert layout["found"] == [], f"{where}: {layout['found']}"
                    small = [target for target in layout["targets"] if target[1] < 44]
                    assert small == [], f"{where}: links under 44px {small}"
                    together = page.evaluate(_TIME_TOGETHER, False)
                    assert together["found"] == [], f"{where}: {together['found']}"
                    split = page.evaluate(_POLICY_MID_WORD, ".provider-throttle-notice")
                    assert split == [], f"{where}: words split {split}"
                    document = page.evaluate(
                        "() => document.documentElement.scrollWidth"
                    )
                    assert document <= width, f"{where}: the page is {document}px wide"
                    ring = page.evaluate(_REMEDY_RING)
                    assert ring["found"] == [], f"{where}: {ring['found']}"
                    low = [item for item in ring["contrasts"] if item[1] < 3]
                    assert low == [], f"{where}: focus ring under 3:1 {low}"
                    if capture is not None:
                        Path(capture).mkdir(parents=True, exist_ok=True)
                        name = route.strip("/").split("?")[0]
                        page.screenshot(
                            path=str(
                                Path(capture) / f"throttle-{name}-{width}-{scheme}"
                                f"{'-wide' if widened else ''}.png"
                            ),
                            full_page=True,
                        )

        # At 200% root text the compact link retains its target and focus ring,
        # and inline recovery stays within the phone viewport.
        widened = False
        for dark in (False, True):
            page.emulate_media(color_scheme="dark" if dark else "light")
            page.goto("https://react-platform.invalid/settings?group=providers")
            expect(source_status).to_be_visible()
            set_root_text(page, "200%")
            for width in (390, 320):
                page.set_viewport_size({"width": width, "height": 900})
                where = f"{'dark' if dark else 'light'} 200% text at {width}px"
                settled = page.evaluate(_REMEDY_LINKS_SETTLED)
                assert settled is not None, f"{where}: the remedy links never settled"
                expect(source_status).to_be_visible()
                source_box = source_status.bounding_box()
                assert source_box is not None and source_box["height"] >= 44
                ring = page.evaluate(_REMEDY_RING)
                assert ring["found"] == [], f"{where}: {ring['found']}"
                low = [item for item in ring["contrasts"] if item[1] < 3]
                assert low == [], f"{where}: focus ring under 3:1 {low}"
                layout = page.evaluate(_THROTTLE_ENTRY_LAYOUT)
                small = [target for target in layout["targets"] if target[1] < 44]
                assert small == [], f"{where}: links under 44px {small}"
                document = page.evaluate("() => document.documentElement.scrollWidth")
                assert document <= width, f"{where}: the page is {document}px wide"


# Resolves once the remedy links' line boxes agree across two consecutive
# frames, so a reflow after a text or viewport change is read only when done.
_REMEDY_LINKS_SETTLED = """async () => {
  const frame = () => new Promise(done => requestAnimationFrame(done));
  const boxes = () => JSON.stringify([
    document.documentElement.scrollWidth,
    ...[...document.querySelectorAll('.settings-source-status, .settings-source-recovery a')].map(link =>
      [...link.getClientRects()].map(box => [box.left, box.top, box.width, box.height])),
  ]);
  let previous = boxes();
  for (let frames = 1; frames <= 120; frames += 1) {
    await frame();
    const current = boxes();
    if (current === previous) return frames;
    previous = current;
  }
  return null;
}"""


# Resolves once every finite animation on the page has finished, two frames on.
_FINITE_MOTION_SETTLED = """() => Promise.all(
  document.getAnimations()
    .filter(animation => animation.effect?.getComputedTiming().iterations !== Infinity)
    .map(animation => animation.finished.catch(() => undefined)),
).then(() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done))))"""


def test_the_open_work_is_asked_for_first_and_its_choice_waits_for_nothing_else() -> (
    None
):
    """A fresh load asks for the open work before Library, shows its choice
    while Library and Attention are held, and their arrival never moves it
    (#2117, #1291)."""
    held_library: list[Route] = []
    held_attention: list[Route] = []
    reads: list[str] = []
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        page.on(
            "request",
            lambda request: reads.append(urlsplit(request.url).path),
        )
        _serve_cohort(page, held_library=held_library, held_attention=held_attention)
        page.goto(
            "https://react-platform.invalid/library?lens=all&preview=case-1&field=title"
        )
        choice = page.locator(".workspace-detail [role=radio]").first
        expect(choice).to_be_visible()
        assert held_library and held_attention
        expect(page.locator(".library-works-heading [role='status']")).to_have_text(
            "Loading count…"
        )
        detail = reads.index("/api/v1/review-cases/case-1")
        assert detail < reads.index("/api/v1/library"), reads
        assert detail < reads.index("/api/v1/attention"), reads
        # The workspace's entrance motion settles first: only layout is compared.
        page.evaluate(_FINITE_MOTION_SETTLED)
        before = choice.bounding_box()
        for route in (*held_library, *held_attention):
            route.fulfill(
                content_type="application/json",
                body=json.dumps(rich_payload(route.request.url)),
            )
        expect(page.locator(".attention-toggle strong")).to_have_text("5 works")
        expect(page.locator(".library-works-heading [role='status']")).not_to_have_text(
            "Loading count…"
        )
        page.evaluate(_FINITE_MOTION_SETTLED)
        assert choice.bounding_box() == before


def test_library_attention_groups_works_and_counts_never_read_zero_while_loading() -> (
    None
):
    """Attention lists each work once with its fields as keyboard rows, and no
    count reads zero before the library summary arrives (#1284)."""
    held: list[Route] = []
    requests: list[str] = []
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        _serve_cohort(page, held_library=held, library_requests=requests)
        page.goto("https://react-platform.invalid/library?lens=all")
        # B3: the library read is held, so every count is pending. The cohort
        # offers no write handoff; Vitest proves its pending heading.
        expect(page.locator(".library-works-heading [role='status']")).to_have_text(
            "Loading count…"
        )
        expect(page.locator(".attention-toggle strong")).to_have_text("…")
        body = page.locator("body").inner_text()
        assert re.search(r"\b0 works?\b", body) is None, body
        assert requests == ["lens=all"], requests
        while held:
            route = held.pop()
            route.fulfill(
                content_type="application/json",
                body=json.dumps(rich_payload(route.request.url)),
            )
        expect(page.locator(".attention-toggle strong")).to_have_text("5 works")
        expect(page).to_have_url(re.compile(r"preview=case-1"))
        expect(page.locator(".library-works-heading [role='status']")).to_have_text(
            "20 works · 1 not matched · 1 could not finish · 6 look wrong"
        )

        # B2: the rail groups six field rows under four works.
        page.get_by_role("button", name="Attention 5 works").click()
        rail = page.get_by_role("complementary", name="Attention queue")
        expect(rail.get_by_role("heading", name="Attention")).to_be_focused()
        groups = rail.locator(".attention-work-group")
        expect(groups).to_have_count(4)
        rows = rail.locator("button.attention-queue-item")
        expect(rows).to_have_count(6)
        expect(rail.locator("header p")).to_have_text("5 works need you")
        titles = groups.evaluate_all(
            "groups => groups.map(group => group.querySelector('strong').textContent)"
        )
        assert len(set(titles)) == 4, titles
        for index in range(groups.count()):
            group = groups.nth(index)
            count = group.locator("button.attention-queue-item").count()
            expect(group.locator(".attention-work-count")).to_have_text(
                f"{count} field" if count == 1 else f"{count} fields"
            )
            # Each row's name is its visible line followed by its work (#1361).
            group_rows = group.locator("button.attention-queue-item")
            for row in range(count):
                line = group_rows.nth(row).locator("b").text_content() or ""
                expect(group_rows.nth(row)).to_have_accessible_name(
                    f"{line}, {titles[index]}"
                )
        current = rail.locator("button.attention-queue-item[aria-current='true']")
        expect(current).to_have_count(1)
        # Every row has the same edge and fill; the open one adds an accent
        # edge, and only its work's number fills (#2143).
        looks = rows.evaluate_all(
            """rows => rows.map(row => {
              const style = getComputedStyle(row);
              const number = getComputedStyle(row.closest('.attention-work-group')
                .querySelector('.attention-position'));
              return {current: row.getAttribute('aria-current') === 'true',
                edge: style.borderTopWidth + ' ' + style.borderTopStyle,
                fill: style.backgroundColor, accent: style.boxShadow !== 'none',
                number: number.backgroundColor};
            })"""
        )
        assert {(look["edge"], look["fill"]) for look in looks} == {
            ("1px solid", looks[0]["fill"])
        }, looks
        assert [look["accent"] for look in looks] == [
            look["current"] for look in looks
        ], looks
        numbers = groups.evaluate_all(
            """groups => groups.map(group => [
              !!group.querySelector(".attention-queue-item[aria-current='true']"),
              getComputedStyle(group.querySelector('.attention-position')).backgroundColor])"""
        )
        filled = {fill for current, fill in numbers if current}
        plain = {fill for current, fill in numbers if not current}
        assert len(filled) == 1 and len(plain) == 1 and filled != plain, numbers
        # Keyboard: Tab reaches each row in order, and Enter selects the one focused.
        rows.first.focus()
        visited = []
        for _ in range(6):
            visited.append(page.evaluate(_FOCUSED))
            page.keyboard.press("Tab")
        assert visited == ["BUTTON.attention-queue-item"] * 6, visited
        rows.nth(1).focus()
        expected = rows.nth(1).evaluate(
            "row => row.getAttribute('aria-label').slice(row.querySelector('b').textContent.length + 2)"
        )
        page.keyboard.press("Enter")
        expect(page).not_to_have_url(re.compile(r"attention=open"))
        expect(page.locator(".selected-work-header h2")).to_have_text(expected)
        page.evaluate(_TWO_FRAMES)
        assert not page.evaluate(_FOCUS_ON_BODY)
        page.get_by_role("button", name="Attention 5 works").click()
        expect(
            rail.locator("button.attention-queue-item[aria-current='true']")
        ).to_have_text(rows.nth(1).inner_text())
        rail.get_by_role("button", name="Close").click()
        page.evaluate(_TWO_FRAMES)
        assert not page.evaluate(_FOCUS_ON_BODY)
        assert all("q=" not in query for query in requests), requests


# Back to works, after selection: inside the viewport, below the sticky
# masthead, and the element actually under its centre.
_BACK_IN_VIEW = """() => {
  const back = document.querySelector('.compact-workspace-back');
  const masthead = document.querySelector('.masthead').getBoundingClientRect();
  if (!back || back.getClientRects().length === 0) return {visible: false};
  const box = back.getBoundingClientRect();
  const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
  return {
    visible: box.top >= masthead.bottom - 1 && box.bottom <= innerHeight + 1 && back.contains(hit),
    top: box.top, bottom: box.bottom, masthead: masthead.bottom, height: innerHeight,
  };
}"""


_COVER_ROW_GEOMETRY = """() => {
    const row = document.querySelector('button.library-work-row:has(.has-cover)')
    const spine = document.querySelector(
        'button.library-work-row .library-book-mark:not(.has-cover)'
    )
    const mark = row.querySelector('.library-book-mark')
    const image = mark.querySelector('img')
    const box = (node) => node.getBoundingClientRect()
    const centre = (node) => box(node).left + box(node).width / 2
    const shown = box(row).height
    image.style.display = 'none'
    const hidden = box(row).height
    image.style.display = ''
    return {
        shown,
        hidden,
        mark: [box(mark).width, box(mark).height],
        image: [box(image).width, box(image).height],
        natural: [image.naturalWidth, image.naturalHeight],
        fit: getComputedStyle(image).objectFit,
        loading: image.loading,
        alt: image.alt,
        offset: Math.abs(centre(mark) - centre(spine)),
    }
}"""

# Each works row's height beside the height it has with the spine mark in the
# given base column: base's 48 px at desktop, the spine's own 42 px on phones.
_ROWS_AGAINST_SPINE_COLUMN = """(column) => [...document.querySelectorAll('.library-work-row')]
    .map((row) => {
        const mark = row.querySelector(':scope > .library-book-mark')
        const height = () => row.getBoundingClientRect().height
        const pill = row.querySelector('.status-pill')
        const lines = () => {
            const range = document.createRange()
            range.selectNodeContents(pill)
            return new Set([...range.getClientRects()].map((r) => Math.round(r.top))).size
        }
        const shown = { height: height(), pill: lines() }
        const cover = mark.classList.contains('has-cover')
        row.style.gridTemplateColumns = `${column}px minmax(0, 1fr)`
        const image = mark.querySelector('img')
        if (cover) {
            mark.classList.remove('has-cover')
            image.style.display = 'none'
        }
        const spine = { height: height(), pill: lines() }
        row.style.gridTemplateColumns = ''
        if (cover) {
            mark.classList.add('has-cover')
            image.style.display = ''
        }
        const title = row.querySelector('.library-work-title')
        return {
            title: title.innerText,
            titleLeft: title.getBoundingClientRect().left,
            column: getComputedStyle(row).gridTemplateColumns.split(' ')[0],
            cover,
            shown,
            spine,
        }
    })"""


# The first visible character of each line box a text node's characters lay
# out on, read through one Range per character.
_LINE_STARTS = """element => {
  const starts = new Map()
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT)
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    for (let index = 0; index < node.data.length; index += 1) {
      if (/\\s/u.test(node.data[index])) continue
      const range = document.createRange()
      range.setStart(node, index)
      range.setEnd(node, index + 1)
      const [box] = range.getClientRects()
      if (!box) continue
      const top = Math.round(box.top)
      const seen = starts.get(top)
      if (!seen || box.left < seen.left) starts.set(top, {left: box.left, text: node.data[index]})
    }
  }
  return [...starts.entries()].sort((a, b) => a[0] - b[0]).map(([, start]) => start.text)
}"""


def test_the_works_count_never_starts_a_wrapped_line_with_a_dot() -> None:
    """#1334: at 1280 px the cohort's Works count wraps, and every part is held
    to its dot, so each line the count lays out on starts with a word or a
    number, never with "·"."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1280, "height": 900}, locale="en-US")
        _serve_cohort(page)
        page.goto("https://react-platform.invalid/library?lens=all")
        status = page.locator(".library-works-heading [role='status']")
        expect(status).to_have_text(
            "20 works · 1 not matched · 1 could not finish · 6 look wrong"
        )
        starts = status.evaluate(_LINE_STARTS)
        assert len(starts) > 1, starts
        assert "·" not in starts, starts


def _settled_series(field: dict[str, Any]) -> dict[str, Any]:
    """Case-1's Series as reported in #2012: one current value, nothing offered."""
    field.update(
        classification="unsupported",
        classification_cause="nothing_to_decide",
        classification_reason="Nothing to decide for this field.",
        decision_actions=[],
        deterministic_disposition="unresolved_choice",
        editable=False,
        automatic_decision=None,
        automatic_withheld_reason=None,
        automatic_withheld_condition=None,
        proposed_values=[],
        proposed_formatted=[],
        preservation_only=False,
        notices=["no_safe_bibliographic_combination"],
        current={
            "destination": "series",
            "state": "value",
            "value": [{"name": "Reading Order", "sequence": "1"}],
            "formatted": None,
        },
        choice_contexts=[
            {
                "alternative_id": None,
                "evidence": [],
                "limitations": [],
                "match_basis": None,
                "rationale": "",
                "recommendation": "no_recommendation",
                "recommendation_reason": "",
                "selection": "current",
            }
        ],
    )
    return field


_SETTLED_FIELD_RHYTHM = """() => {
  const box = (node) => node.getBoundingClientRect()
  const canvas = document.querySelector('.decision-canvas')
  const heading = canvas.querySelector(':scope > header h3')
  const context = [...canvas.querySelectorAll('p')].find(
    (node) => node.textContent === 'No source offered a different value.')
  const last = [...canvas.querySelectorAll('*')]
    .filter((node) => box(node).height > 0)
    .reduce((bottom, node) => Math.max(bottom, box(node).bottom), 0)
  const match = [...document.querySelectorAll('h3')].find(
    (node) => node.textContent === 'Recording match')
  const paragraph = match.parentElement.querySelector('p')
  return {
    headingToContext: box(context).top - box(heading).bottom,
    canvasToMatch: box(match).top - last,
    matchToParagraph: box(paragraph).top - box(match).bottom,
  }
}"""


@pytest.mark.parametrize("width", (1440, 390), ids=("wide", "phone"))
def test_a_settled_field_keeps_an_even_rhythm_down_to_the_recording_match(
    width: int,
) -> None:
    """#2012: a field no source offered a different value for sits close under
    its heading, the Recording match below it keeps a section's gap, and that
    heading sits close over its own first line."""

    def reshape(route: Route) -> None:
        path = urlsplit(route.request.url).path
        payload: Any = rich_payload(route.request.url)
        if path == "/api/v1/review-cases/case-1":
            payload["target"]["media_kind"] = "m4b"
            payload["audiobook_review_scope"] = "work"
            payload["fields"] = [
                _settled_series(field) if field["destination"] == "series" else field
                for field in payload["fields"]
            ]
        else:
            # No other source values sit between the field and the match.
            payload.update(items=[], next_cursor=None, missing_lineage_count=0)
        route.fulfill(content_type="application/json", body=json.dumps(payload))

    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(
            viewport={"width": width, "height": 1000}, locale="en-US"
        )
        _serve_cohort(page)
        page.route("**/api/v1/review-cases/case-1", reshape)
        page.route("**/api/v1/review-cases/case-1/evidence*", reshape)
        page.goto(
            "https://react-platform.invalid/library?lens=all&preview=case-1&field=series"
        )
        expect(
            page.locator(".decision-canvas").get_by_text(
                "No source offered a different value.", exact=True
            )
        ).to_be_visible()
        expect(page.get_by_role("heading", name="Recording match")).to_be_visible()
        expect(page.get_by_role("complementary", name="Notice")).to_have_count(0)
        rhythm = page.evaluate(_SETTLED_FIELD_RHYTHM)
        assert rhythm["headingToContext"] <= 24, rhythm
        assert rhythm["canvasToMatch"] >= 20, rhythm
        assert rhythm["matchToParagraph"] <= 12, rhythm


def test_works_rows_show_a_retained_cover_without_growing() -> None:
    """A work's retained cover is its mark: whole, fitted to the spine's own
    column (48 by 72 px, 42 by 63 on phones) and centred like the spine, so
    every title starts at one edge and no row is taller than with the spine
    mark (#1290)."""
    styles = {"default": "", "200%": "html { font-size: 200% !important; }"}
    text = "default"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        _serve_cohort(page, stylesheet=lambda: styles[text])
        for text in styles:
            for width in (1440, 1024, 375, 320):
                where = f"{text} at {width}px"
                page.set_viewport_size({"width": width, "height": 900})
                # The case is open, so its header shows the row's cover too;
                # where the list cannot fit beside it, the list is one step back.
                page.goto(
                    "https://react-platform.invalid/library?lens=all&preview=case-1"
                )
                header = page.locator(".selected-work-header .library-book-mark")
                expect(header).to_have_class(re.compile(r"\bhas-cover\b"))
                back = page.get_by_role("button", name="Back to works")
                if back.is_visible():
                    back.click()
                row = page.locator("button.library-work-row").filter(
                    has=page.locator(".library-book-mark.has-cover")
                )
                expect(row).to_have_count(1)
                expect(row).to_be_visible()
                row.scroll_into_view_if_needed()
                page.wait_for_function(
                    "() => document.querySelector('.has-cover img')?.naturalWidth > 0"
                )
                geometry = page.evaluate(_COVER_ROW_GEOMETRY)
                assert geometry["shown"] == geometry["hidden"], (where, geometry)
                mark_width, mark_height = geometry["mark"]
                limit = (42, 63) if width <= 760 else (48, 72)
                assert mark_width == limit[0], (where, geometry)
                assert mark_height <= limit[1], (where, geometry)
                # The image fills the mark and is contained in it, whole.
                assert geometry["image"] == geometry["mark"], (where, geometry)
                assert geometry["fit"] == "contain", (where, geometry)
                assert geometry["natural"] == [800, 1200], (where, geometry)
                assert (geometry["loading"], geometry["alt"]) == ("lazy", ""), where
                assert geometry["offset"] <= 0.5, (where, geometry)
                assert page.evaluate(
                    "() => document.documentElement.scrollWidth <= window.innerWidth"
                ), where
                # The cover fits the spine's column, so every row, the cover's
                # among them, keeps one mark column, starts its title at one
                # edge, and is no taller than with the spine mark.
                column = 42 if width <= 760 else 48
                rows = page.evaluate(_ROWS_AGAINST_SPINE_COLUMN, column)
                assert len(rows) == 6, (where, rows)
                assert {row["column"] for row in rows} == {f"{column}px"}, (where, rows)
                lefts = [row["titleLeft"] for row in rows]
                assert max(lefts) - min(lefts) <= 0.5, (where, rows)
                for row_geometry in rows:
                    assert (
                        row_geometry["shown"]["height"]
                        <= row_geometry["spine"]["height"] + 0.5
                    ), (where, row_geometry)
                    assert (
                        row_geometry["shown"]["pill"] == row_geometry["spine"]["pill"]
                    ), (where, row_geometry)
                if (width, text) == (1440, "default"):
                    catalogue = next(
                        row for row in rows if row["title"] == "Catalogue-only work"
                    )
                    assert catalogue["shown"]["pill"] == 1, (where, catalogue)


_FIELD_TAB_TEXT = """() => [...document.querySelectorAll(
    '.field-filmstrip button > strong, .field-filmstrip button > .field-status, '
    + '.field-filmstrip .field-more'
)].map((node) => ({
    text: node.innerText,
    clipped: node.scrollWidth - node.clientWidth,
}))"""


def _field_tabs_are_whole(page: Page, tabs: list[dict[str, Any]], where: str) -> None:
    assert [tab for tab in tabs if tab["clipped"] > 0] == [], (where, tabs)
    assert [tab for tab in tabs if tab["text"].rstrip().endswith(("…", "..."))] == [], (
        where,
        tabs,
    )
    assert page.evaluate(
        "() => document.documentElement.scrollWidth <= window.innerWidth"
    ), where


def test_compact_field_tabs_show_whole_names_and_status_words() -> None:
    """At phone widths and 200% text every field tab's name and status word
    is whole: none is clipped and none ends in an ellipsis (#1290)."""
    styles = {"default": "", "200%": "html { font-size: 200% !important; }"}
    text = "default"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 390, "height": 844}, locale="en-US")
        _serve_cohort(page, stylesheet=lambda: styles[text])
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            for text in styles:
                for width in (390, 375, 320):
                    where = f"{scheme} {text} at {width}px"
                    page.set_viewport_size({"width": width, "height": 844})
                    page.goto(
                        "https://react-platform.invalid/library?lens=all&preview=case-1"
                    )
                    expect(
                        page.locator(".field-filmstrip .field-status").first
                    ).to_be_visible()
                    tabs = page.evaluate(_FIELD_TAB_TEXT)
                    assert any(tab["text"] == "Needs you" for tab in tabs), (
                        where,
                        tabs,
                    )
                    _field_tabs_are_whole(page, tabs, where)
                    # A pinned field says Pinned, whole, beside a waiting pin's
                    # Decided and a changed pin's Needs you (#1346).
                    page.goto(
                        "https://react-platform.invalid/library?lens=all"
                        "&preview=case-pins"
                    )
                    expect(
                        page.locator(".field-filmstrip .field-status").first
                    ).to_be_visible()
                    tabs = page.evaluate(_FIELD_TAB_TEXT)
                    assert [
                        tab["text"]
                        for tab in tabs
                        if tab["text"] in {"Pinned", "Decided", "Needs you"}
                    ] == ["Pinned", "Decided", "Needs you"], (where, tabs)
                    _field_tabs_are_whole(page, tabs, where)


def test_compact_selection_brings_back_to_works_into_view() -> None:
    """Choosing a work far down the compact list scrolls the workspace's top,
    where Back to works leads it, to just below the masthead (#1284)."""
    styles = {"default": "", "200%": "html { font-size: 200% !important; }"}
    text = "default"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 390, "height": 844}, locale="en-US")
        _serve_cohort(page, stylesheet=lambda: styles[text], writes_off_handoff=True)
        for reduced in (False, True):
            page.emulate_media(reduced_motion="reduce" if reduced else "no-preference")
            for text in styles:
                for width in (390, 320):
                    where = f"{text} at {width}px{' reduced' if reduced else ''}"
                    page.set_viewport_size({"width": width, "height": 844})
                    page.goto(
                        "https://react-platform.invalid/library?lens=needs_attention"
                    )
                    # The last work that opens, far below the first screen.
                    rows = page.locator("button.library-work-row")
                    expect(rows.first).to_be_visible()
                    last = rows.nth(rows.count() - 1)
                    last.scroll_into_view_if_needed()
                    list_url = page.url
                    list_scroll = page.evaluate("scrollY")
                    last.click()
                    expect(page).to_have_url(re.compile(r"[?&](preview|work)="))
                    page.locator(".compact-workspace-back").wait_for()
                    page.evaluate(_TWO_FRAMES)
                    back = page.evaluate(_BACK_IN_VIEW)
                    assert back["visible"], f"{where}: {back}"
                    assert not page.evaluate(_FOCUS_ON_BODY), where
                    page.get_by_role("button", name="Back to works").click()
                    expect(page).to_have_url(list_url)
                    expect(last).to_be_focused()
                    page.wait_for_function(
                        "expected => Math.abs(scrollY - expected) <= 1", arg=list_scroll
                    )


_PULSE = """() => getComputedStyle(
  document.querySelector('.route-state[aria-busy="true"] h1'), '::before').animationName"""


def _busy_pulse(preference: str) -> str:
    """The busy heading dot's animation while Library waits on its consent read,
    with no system motion preference and the owner's motion setting given."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1100, "height": 800})
        page.emulate_media(reduced_motion="no-preference")
        _serve_cohort(page)
        held: list[Route] = []
        appearance = json.dumps({"reduced_motion": preference})
        # Routes registered later take precedence over the cohort's.
        page.route(
            "**/api/v1/appearance",
            lambda route: route.fulfill(
                content_type="application/json", body=appearance
            ),
        )
        page.route("**/api/v1/activity/consent-state", lambda route: held.append(route))
        page.goto("https://react-platform.invalid/library?lens=all")
        expect(page.get_by_role("heading", name="Loading library…")).to_be_visible()
        if preference == "always_reduced":
            expect(page.locator("html")).to_have_attribute(
                "data-reduced-motion", "always-reduced"
            )
        animation = cast("str", page.evaluate(_PULSE))
        for route in held:
            route.abort()
        return animation


def test_the_loading_pulse_obeys_always_reduced_motion() -> None:
    """The busy heading's dot pulses only while motion is allowed: the owner's
    "Always reduced" setting stills it with no system preference (#1291)."""
    assert _busy_pulse("follow_system") == "live-state-pulse"
    assert _busy_pulse("always_reduced") == "none"


# Each direct choice that runs past its grid, or past its own box.
_CLIPPED_CHOICES = """() => [...document.querySelectorAll('.workspace-detail .direct-choice-grid')]
  .flatMap((grid) => {
    const bounds = grid.getBoundingClientRect();
    return [...grid.children].flatMap((choice) => {
      const box = choice.getBoundingClientRect();
      const past = Math.max(box.right - bounds.right, bounds.left - box.left);
      const inside = choice.scrollWidth - choice.clientWidth;
      return [
        ...(box.width && past > 0.5 ? [`${choice.className} past its grid by ${Math.round(past)}px`] : []),
        ...(inside > 1 ? [`${choice.className} clipped by ${inside}px`] : []),
      ];
    });
  })"""


def test_attention_beside_a_work_never_clips_its_choices() -> None:
    """With Attention open at 200% text, the selected work's choices are never
    clipped and works rows stay whole: when three columns cannot fit, Attention
    drops below the work, and opening it still brings its heading into view
    (#1291)."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1200, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page, stylesheet=lambda: "html { font-size: 200% !important; }")
        failures = []
        for width in (1200, 1240, 1280, 1320, 1360, 1440):
            page.set_viewport_size({"width": width, "height": 900})
            page.goto("https://react-platform.invalid/library?lens=all&attention=open")
            page.wait_for_load_state("networkidle")
            expect(
                page.locator(".workspace-detail .direct-choice-grid").first
            ).to_be_visible()
            expect(page.locator(".attention-rail")).to_be_visible()
            page.evaluate(_TWO_FRAMES)
            failures += [
                f"{width}px: {item}" for item in page.evaluate(_CLIPPED_CHOICES)
            ]
            split = page.evaluate(_POLICY_MID_WORD, _WORKS_ROWS)
            if split:
                failures += [
                    f"{width}px: works row {word}"
                    for word in page.evaluate(_NEEDLESS_SPLITS, [_WORKS_ROWS, split])
                ]
        assert failures == [], "\n".join(failures)
        # Reopened where it sits below the work, its heading comes into view.
        page.set_viewport_size({"width": 1200, "height": 900})
        page.locator(".attention-toggle").click()
        expect(page.locator(".attention-rail")).to_have_count(0)
        page.locator(".attention-toggle").click()
        heading = page.locator(".attention-rail h2").first
        expect(heading).to_be_focused()
        expect(heading).to_be_in_viewport()


def test_closing_the_rail_keeps_back_to_works_in_view() -> None:
    """Closing the Attention rail over a compact selection, with its Close or
    the toolbar's toggle, brings the workspace's top, where Back to works leads
    it, back into view (#1284)."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 390, "height": 844}, locale="en-US")
        _serve_cohort(
            page,
            stylesheet=lambda: "html { font-size: 200% !important; }",
            writes_off_handoff=True,
        )
        rail = page.get_by_role("complementary", name="Attention queue")
        heading = rail.get_by_role("heading", name="Attention")
        toggle = page.locator(".attention-toggle")
        closers = {
            "Close": rail.get_by_role("button", name="Close", exact=True),
            "the toggle": toggle,
        }
        for closer, control in closers.items():
            for width in (390, 320):
                where = f"{closer}, 200% text at {width}px"
                page.set_viewport_size({"width": width, "height": 844})
                page.goto("https://react-platform.invalid/library?lens=all")
                rows = page.locator("button.library-work-row")
                expect(rows.first).to_be_visible()
                last = rows.nth(rows.count() - 1)
                last.scroll_into_view_if_needed()
                last.click()
                page.locator(".compact-workspace-back").wait_for()
                toggle.click()
                expect(toggle).to_have_attribute("aria-expanded", "true")
                # The owner sees the opened rail, its heading focused, before
                # closing it; a close in the same frame as the open is the
                # Library route's Vitest case (#1563).
                expect(heading).to_be_focused()
                control.click()
                expect(rail).to_have_count(0)
                expect(page).to_have_url(re.compile(r"[?&](preview|work)="))
                page.evaluate(_TWO_FRAMES)
                back = page.evaluate(_BACK_IN_VIEW)
                assert back["visible"], f"{where}: {back}"
                assert not page.evaluate(_FOCUS_ON_BODY), where


def test_attention_drawer_holds_focus_and_returns_it() -> None:
    """Opening Attention focuses its heading. Between 761 and 1199px the rail
    is a drawer: the page behind it, but for the toolbar that toggles it, is
    inert and Tab wraps inside it, and crossing out of that range while it is
    open releases the page. Escape or Close shuts it at any width and hands
    focus back to the toggle, or at 760px and below to the selected work it
    reveals; whatever takes focus is in view (#1288)."""
    inert = """() => ['.masthead', '.library-works', '.workspace-detail']
      .filter(selector => document.querySelector(selector)?.closest('[inert]'))"""
    inside = """() => Boolean(document.activeElement?.closest('.attention-rail'))"""
    in_view = """() => {
      const bounds = document.activeElement.getBoundingClientRect();
      return bounds.top >= -1 && bounds.bottom <= innerHeight + 1;
    }"""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        _serve_cohort(page)
        rail = page.get_by_role("complementary", name="Attention queue")
        heading = rail.get_by_role("heading", name="Attention")
        toggle = page.locator(".attention-toggle")
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            for width, drawer, preview in (
                (1440, False, False),
                (1100, True, False),
                (900, True, False),
                (900, True, True),
                (390, False, False),
                (390, False, True),
                (320, False, False),
            ):
                where = f"{scheme} at {width}px{' over a work' if preview else ''}"
                page.set_viewport_size({"width": width, "height": 900})
                page.goto(
                    "https://react-platform.invalid/library?lens=all"
                    + ("&preview=case-1" if preview else "")
                )
                page.locator(".attention-toggle strong").filter(
                    has_text=re.compile(r"works?$")
                ).wait_for()
                if preview:
                    page.locator(".selected-work-header").wait_for()
                toggle.click()
                expect(heading).to_be_focused()
                assert page.evaluate(in_view), f"{where}: heading out of view"
                assert page.evaluate(inert) == (
                    [".masthead", ".library-works", ".workspace-detail"]
                    if drawer
                    else []
                ), where
                # The toolbar that opened the drawer can still close it.
                assert not toggle.evaluate("node => Boolean(node.closest('[inert]'))")
                if drawer:
                    stops = rail.locator("button, a[href], input").count()
                    for key in ("Tab", "Shift+Tab"):
                        for _ in range(stops + 1):
                            page.keyboard.press(key)
                            assert page.evaluate(inside), (
                                f"{where}: {key} left the drawer"
                            )
                if width == 1100:
                    page.set_viewport_size({"width": 1440, "height": 900})
                    page.wait_for_function(f"() => ({inert})().length === 0")
                    page.set_viewport_size({"width": width, "height": 900})
                    page.wait_for_function(f"() => ({inert})().length === 3")
                    expect(rail).to_be_visible()
                # Each width leaves once by Escape and once by Close.
                if scheme == "light":
                    page.keyboard.press("Escape")
                else:
                    rail.get_by_role("button", name="Close", exact=True).click()
                expect(rail).to_have_count(0)
                if preview and not drawer and width <= 760:
                    expect(page.locator(".selected-work-header")).to_be_focused()
                else:
                    expect(toggle).to_be_focused()
                # The close-reveal may still be scrolling; focus must end in view.
                page.wait_for_function(in_view, timeout=2_000)
                assert page.evaluate(inert) == [], where
                assert page.locator("[inert]").count() == 0, where


# Every visible disclosure summary under a full 44px target (#1288).
_SHORT_SUMMARIES = """() => [...document.querySelectorAll('summary')]
  .filter(node => node.getClientRects().length > 0)
  .map(node => [node.textContent.trim().slice(0, 40), node.getBoundingClientRect().height])
  .filter(([, height]) => height < 44)"""


# Where the workspace starts on the page, and the toolbar's own height, read
# once layout has held still for three frames (a restyle can land late).
_WORKSPACE_GEOMETRY = """async () => {
  const read = () => {
    const workspace = document.querySelector('.library-workspace').getBoundingClientRect();
    const header = document.querySelector('header[aria-label="Library controls"]');
    return {
      top: workspace.top + window.scrollY,
      header: header.getBoundingClientRect().height,
      controls: [...header.querySelectorAll('button, a'), ...document.querySelectorAll('.compact-workspace-back')]
        .filter(node => node.getClientRects().length > 0)
        .map(node => [node.textContent.trim().slice(0, 24), node.getBoundingClientRect().height]),
    };
  };
  const frame = () => new Promise(done => requestAnimationFrame(done));
  let last = JSON.stringify(read());
  for (let still = 0, frames = 0; still < 3 && frames < 120; frames++) {
    await frame();
    const next = JSON.stringify(read());
    still = next === last ? still + 1 : 0;
    last = next;
  }
  return JSON.parse(last);
}"""


# An update stream that opens and stays open. The cohort's own `/api/v1/updates`
# answers 204, which the shell reads as a stream that is down: a second after
# every load its masthead says it is reconnecting, and at some widths that adds
# a row above everything else (#1449). A test of what selection moves holds the
# stream live, the state an owner normally sees, so nothing else moves.
_LIVE_UPDATE_STREAM = """
globalThis.EventSource = class extends EventTarget {
  constructor(url) {
    super();
    this.url = url;
    this.readyState = 1;
    queueMicrotask(() => this.onopen?.(new Event('open')));
  }
  close() { this.readyState = 2; }
};
"""


def test_library_toolbar_is_one_and_selection_never_moves_the_workspace() -> None:
    """Selecting or leaving a work never moves the workspace, at every width,
    theme and text size; the toolbar's labels never clip or split (#1284)."""
    styles = {
        "default": "",
        "widened": _WIDER_TEXT,
        # Important, so the shell's own root style writes keep it.
        "200%": "html { font-size: 200% !important; }",
    }
    text = "default"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page, stylesheet=lambda: styles[text], writes_off_handoff=True)

        def load(route: str) -> None:
            page.goto(f"https://react-platform.invalid{route}")
            page.locator(".attention-toggle strong").filter(
                has_text=re.compile(r"works?$")
            ).wait_for()
            expect(page.locator(".cm-library-handoff h2")).to_have_text(
                "20 works are in Library. Writes are off"
            )
            page.evaluate(_TWO_FRAMES)

        def probe(where: str, width: int) -> None:
            failures = [
                failure
                for selector in (
                    ".attention-toggle",
                    ".attention-toggle strong",
                    ".library-works-heading [role='status']",
                    ".cm-library-handoff h2",
                    ".attention-rail header p",
                    ".attention-rail header button",
                    ".attention-work-count",
                    ".attention-queue-item",
                )
                for node in page.locator(selector).all()
                if node.is_visible()
                for failure in node.evaluate(_NAMED_CLIP)
            ]
            assert failures == [], f"{where}: {failures}"
            split = [
                word
                for selector in (
                    ".attention-toggle",
                    ".library-works-heading [role='status']",
                    ".attention-rail header p",
                    ".attention-rail header button",
                    ".attention-work-count",
                    # Both handoff links keep their words whole (#1288).
                    ".cm-library-handoff-action > a",
                )
                for word in page.evaluate(_POLICY_MID_WORD, selector)
            ]
            assert split == [], f"{where}: words split {split}"
            document = page.evaluate("() => document.documentElement.scrollWidth")
            assert document <= width, f"{where}: the page is {document}px wide"
            handoff = page.locator(".cm-library-handoff")
            assert handoff.get_by_role("link").count() == 2
            styles = []
            # Preparing keeps its explanation. Phone links use their short
            # visible labels while retaining the full accessible action names.
            for label in ("Review write permissions", "Review write activity"):
                link = handoff.get_by_role("link", name=label, exact=True)
                shown = (
                    label.removeprefix("Review ").capitalize()
                    if width <= 760
                    else label
                )
                expect(link).to_have_text(shown, use_inner_text=True)
                styles.append(
                    link.evaluate(
                        "node => { const s = getComputedStyle(node); return [s.fontSize, s.fontWeight, s.fontFamily, s.textDecorationLine, node.getBoundingClientRect().height]; }"
                    )
                )
            assert styles[0][:4] == styles[1][:4], styles
            assert all(style[4] >= 44 for style in styles), styles

        for dark in (False, True):
            page.emulate_media(
                color_scheme="dark" if dark else "light",
                reduced_motion="reduce" if dark else "no-preference",
            )
            for text in styles:
                for width in (1440, 1100, 884, 761, 760, 390, 320):
                    where = f"{'dark' if dark else 'light'} {text} at {width}px"
                    page.set_viewport_size({"width": width, "height": 900})
                    states = []
                    if width > 900:
                        # Wide Library selects a work on arrival; a search with
                        # no match is the landing without that selection.
                        load("/library?lens=all&q=zzz-no-match")
                        states.append(("landing", page.evaluate(_WORKSPACE_GEOMETRY)))
                        load("/library?lens=all&q=zzz-no-match&preview=case-1")
                        states.append(("selected", page.evaluate(_WORKSPACE_GEOMETRY)))
                    else:
                        load("/library?lens=all")
                        if width > 760:
                            # Selected on arrival; Back leaves it, a row returns.
                            expect(page).to_have_url(re.compile(r"preview=case-1"))
                            states.append(
                                ("selected", page.evaluate(_WORKSPACE_GEOMETRY))
                            )
                            page.get_by_role("button", name="Back to works").click()
                            page.locator(".library-work-row").first.wait_for()
                            page.evaluate(_TWO_FRAMES)
                            states.append(("back", page.evaluate(_WORKSPACE_GEOMETRY)))
                            probe(f"{where} list", width)
                            page.locator(".library-work-row").first.click()
                        else:
                            states.append(
                                ("landing", page.evaluate(_WORKSPACE_GEOMETRY))
                            )
                            probe(f"{where} list", width)
                            page.locator(".library-work-row").first.click()
                        expect(page).to_have_url(re.compile(r"preview="))
                        page.locator(".selected-work-header h2").wait_for()
                        page.evaluate(_TWO_FRAMES)
                        states.append(("selected", page.evaluate(_WORKSPACE_GEOMETRY)))
                        if width <= 760:
                            page.get_by_role("button", name="Back to works").click()
                            page.locator(".library-work-row").first.wait_for()
                            page.evaluate(_TWO_FRAMES)
                            states.append(("back", page.evaluate(_WORKSPACE_GEOMETRY)))
                    tops = [state["top"] for _, state in states]
                    assert max(tops) - min(tops) <= 1, f"{where}: {states}"
                    # The stream held live, so no reconnecting row was measured.
                    expect(page.locator(".live-state")).to_have_count(0)
                    headers = [state["header"] for _, state in states]
                    assert max(headers) - min(headers) <= 1, f"{where}: {states}"
                    small = [
                        control
                        for _, state in states
                        for control in state["controls"]
                        if control[1] < 44
                    ]
                    assert small == [], f"{where}: controls under 44px {small}"
                    probe(where, width)
                    page.locator(".attention-toggle").click()
                    page.locator(".attention-work-group").first.wait_for()
                    page.evaluate(_TWO_FRAMES)
                    probe(f"{where} rail", width)


_OPTION_BESIDE_CHECKBOX = (
    "() => [...document.querySelectorAll('.owner-option')].map(option => {"
    " const box = option.querySelector('input').getBoundingClientRect();"
    " const name = option.querySelector('span').getBoundingClientRect();"
    " return name.left >= box.right && name.top < box.bottom })"
)


_PIN_WORDS = ".pin-foot, .choice-foot, .context-value dt, .choice-select > small"
_PIN_BOXES = (
    "() => [...document.querySelectorAll('.choice-pin')].map(node => {"
    " const box = node.getBoundingClientRect();"
    " return [box.width, box.height, box.left, box.right] })"
)


def _pins_keep_their_words_and_size(page: Page, where: str, width: int) -> None:
    """In each state of a pin the words around it stay whole, the pin is a
    44 px target inside the page, and the page is no wider than the window
    (#1346)."""
    for field, said in (
        ("title", "Current value · Pinned"),
        ("authors", "Your choice · Pinned"),
        ("genres", "You pinned “Alternate history”."),
    ):
        page.goto(
            "https://react-platform.invalid/library?lens=all"
            f"&preview=case-pins&field={field}"
        )
        expect(page.locator(".decision-canvas").get_by_text(said)).to_be_visible()
        page.evaluate(_TWO_FRAMES)
        state = f"{where}, pinned {field}"
        broken = page.evaluate(_POLICY_MID_WORD, _PIN_WORDS)
        assert not broken, f"{state}: {broken}"
        pins = page.evaluate(_PIN_BOXES)
        assert pins, state
        assert all(
            round(w) >= 44 and round(h) >= 44 and left >= 0 and right <= width
            for w, h, left, right in pins
        ), f"{state}: {pins}"
        assert page.evaluate("document.documentElement.scrollWidth") <= width, state
    # The No change panel, opened on the last field shown: a row with an
    # outline pin and a pinned row, each pin a whole target beside whole words
    # and plain against the panel in either theme.
    panel = page.locator(".automatic-resolution-details")
    panel.locator("summary").click()
    expect(panel.locator("summary")).to_contain_text("· 1 pinned")
    expect(
        panel.get_by_role("button", name="Pin this value", exact=True)
    ).to_be_visible()
    expect(panel.get_by_role("button", name="Unpin", exact=True)).to_be_visible()
    page.evaluate(_TWO_FRAMES)
    state = f"{where}, No change panel"
    broken = page.evaluate(_POLICY_MID_WORD, ".automatic-resolution-details")
    assert not broken, f"{state}: {broken}"
    pins = page.evaluate(_PANEL_PINS)
    assert len(pins) == 2, f"{state}: {pins}"
    assert all(
        round(w) >= 44 and round(h) >= 44 and left >= 0 and right <= width
        for w, h, left, right, _ in pins
    ), f"{state}: {pins}"
    assert all(ratio >= 3 for *_, ratio in pins), f"{state}: {pins}"
    assert page.evaluate("document.documentElement.scrollWidth") <= width, state


# Each pin of the open No change panel: its box, and the contrast of its glyph
# with the panel behind it.
_PANEL_PINS = """() => {
  const rgb = value => {
    const probe = document.createElement('canvas').getContext('2d');
    probe.fillStyle = value;
    probe.fillRect(0, 0, 1, 1);
    return [...probe.getImageData(0, 0, 1, 1).data].slice(0, 3);
  };
  const luminance = value => {
    const [r, g, b] = rgb(value).map(part => {
      const channel = part / 255;
      return channel <= 0.03928
        ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const panel = document.querySelector('.automatic-resolution-details');
  const behind = luminance(getComputedStyle(panel).backgroundColor);
  return [...panel.querySelectorAll('.choice-pin')].map(node => {
    const box = node.getBoundingClientRect();
    const glyph = luminance(getComputedStyle(node).color);
    const [light, dark] = glyph > behind ? [glyph, behind] : [behind, glyph];
    return [box.width, box.height, box.left, box.right,
            (light + 0.05) / (dark + 0.05)];
  });
}"""


def test_owner_controls_keep_every_word_whole_in_both_themes() -> None:
    """The entry, subset and series controls, with the previous value among their
    choices, break no word at any width or text size, in light and dark, with
    motion and reduced (#1285)."""
    styles = {"default": "", "200%": "html { font-size: 200% !important; }"}
    text = "default"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        _serve_cohort(page, stylesheet=lambda: styles[text])
        # The first work opens on the cohort's case that holds every control.
        owner_case = cast(
            "dict[str, object]", rich_payload("/api/v1/review-cases/case-owner")
        )
        page.route(
            "**/api/v1/review-cases/case-1",
            lambda route: route.fulfill(
                content_type="application/json",
                body=json.dumps(owner_case | {"review_case_id": "case-1"}),
            ),
        )
        # The library's own words in the suggestions may break; no other may.
        title_field = cast("list[dict[str, Any]]", owner_case["fields"])[0]
        library = {
            word
            for suggestion in title_field["owner_control"]["entry"]["suggestions"]
            for word in suggestion["value"].split()
        }
        # And in the series suggestions (#2110).
        series_words = {
            "Uncharacteristically",
            "Interdisciplinary",
            "Incomprehensibilities",
        }
        backgrounds = {}
        # Light with motion, then dark with reduced motion.
        for reduced in (False, True):
            scheme = "dark" if reduced else "light"
            page.emulate_media(
                color_scheme="dark" if reduced else "light",
                reduced_motion="reduce" if reduced else "no-preference",
            )
            for text in styles:
                for width in (1440, 1100, 884, 761, 760, 390, 320):
                    where = f"{scheme}, {text} text at {width}px"
                    page.set_viewport_size({"width": width, "height": 900})
                    # Every pin state, at the widest, the narrowest and either
                    # side of the compact layout. They are the only pin pages,
                    # and their words may not break at all (#1346).
                    if width in (1440, 761, 760, 390, 320):
                        _pins_keep_their_words_and_size(page, where, width)
                    page.goto(
                        "https://react-platform.invalid/library?lens=all"
                        "&preview=case-1&field=title"
                    )
                    title = page.get_by_role("region", name="Your value for Title")
                    title.get_by_role("button", name="Edit current title").click()
                    expect(
                        title.get_by_role(
                            "button",
                            name="Use previous value “Uncharacteristically Interdisciplinary”",
                        )
                    ).to_be_visible()
                    page.evaluate(_TWO_FRAMES)
                    # The suggestions' own copy and every other word stay whole.
                    broken = [
                        word
                        for word in page.evaluate(_POLICY_MID_WORD, ".owner-controls")
                        if word.strip("“”") not in library
                    ]
                    assert not broken, f"{where}, entry: {broken}"
                    page.goto(
                        "https://react-platform.invalid/library?lens=all"
                        "&preview=case-1&field=genres"
                    )
                    genres = page.get_by_role("region", name="Your value for Genres")
                    genres.get_by_role("button", name="Change").click()
                    expect(genres.get_by_role("checkbox")).to_have_count(3)
                    page.evaluate(_TWO_FRAMES)
                    # A long genre wraps beside its checkbox; only a single
                    # word too wide for that space at enlarged text may not.
                    beside = page.evaluate(_OPTION_BESIDE_CHECKBOX)
                    assert text != "default" or all(beside), f"{where}: {beside}"
                    broken = page.evaluate(_POLICY_MID_WORD, ".owner-controls")
                    assert not broken, f"{where}: {broken}"
                    assert (
                        page.evaluate("document.documentElement.scrollWidth") <= width
                    ), where
                    page.goto(
                        "https://react-platform.invalid/library?lens=all"
                        "&preview=case-1&field=series"
                    )
                    series = page.get_by_role("region", name="Your value for Series")
                    series.get_by_role("button", name="Change").click()
                    series.get_by_role("button", name="Add a series").click()
                    expect(series.get_by_role("textbox")).to_have_count(4)
                    page.evaluate(_TWO_FRAMES)
                    broken = [
                        word
                        for word in page.evaluate(_POLICY_MID_WORD, ".owner-controls")
                        if word.strip("“”") not in series_words
                    ]
                    assert not broken, f"{where}, series: {broken}"
                    assert (
                        page.evaluate("document.documentElement.scrollWidth") <= width
                    ), f"{where}, series"
                    small = page.evaluate(
                        "() => [...document.querySelectorAll('.owner-series button, "
                        ".owner-series input')].map(node => "
                        "node.getBoundingClientRect().height)"
                        ".filter(height => height < 44)"
                    )
                    assert not small, f"{where}, series: {small}"
                    # Remove never covers the number beside it.
                    covered = page.evaluate(
                        "() => [...document.querySelectorAll('.owner-series-row')]"
                        ".filter(row => { const [number, remove] = ["
                        "row.querySelector('label:nth-of-type(2) input'), "
                        "row.querySelector('button')]"
                        ".map(node => node.getBoundingClientRect()); "
                        "return number.right > remove.left && "
                        "number.bottom > remove.top; }).length"
                    )
                    assert covered == 0, f"{where}, series"
                    # The controls never animate; reduced motion's global
                    # 0.01ms floor is the only duration they may carry.
                    transitions = page.evaluate(
                        "() => [...document.querySelectorAll('.owner-controls *')]"
                        ".map(node => getComputedStyle(node).transitionDuration)"
                        ".filter(value => parseFloat(value) > 0.0001)"
                    )
                    assert not transitions, f"{where}: {transitions}"
            backgrounds[scheme] = page.evaluate(
                "getComputedStyle(document.querySelector('.owner-controls'))"
                ".backgroundColor + getComputedStyle(document.querySelector("
                "'.owner-controls')).color"
            )
        assert backgrounds["light"] != backgrounds["dark"], backgrounds


# An update stream the test drops, restores and publishes on, so the masthead's
# status can change in place rather than across reloads.
_CONTROLLED_UPDATE_STREAM = """
globalThis.EventSource = class extends EventTarget {
  constructor(url) {
    super();
    this.url = url;
    this.readyState = 1;
    (globalThis.__streams ??= []).push(this);
    queueMicrotask(() => this.onopen?.(new Event('open')));
  }
  close() { this.readyState = 2; }
};
globalThis.__sequence = 0;
globalThis.__publish = (topic) => {
  for (const stream of globalThis.__streams ?? [])
    stream.dispatchEvent(new MessageEvent(topic, {
      data: JSON.stringify({sequence: ++globalThis.__sequence, subject: null, topic}),
    }));
};
globalThis.__drop = () => {
  for (const stream of globalThis.__streams ?? []) {
    stream.readyState = 0;
    stream.onerror?.(new Event('error'));
  }
};
globalThis.__restore = () => {
  for (const stream of globalThis.__streams ?? []) {
    stream.readyState = 1;
    stream.onopen?.(new Event('open'));
  }
};
"""

# Every layout shift that moved a node of the masthead outside its status slot.
# What the masthead's own size moves below it is read from its box instead,
# since a route's content also moves with the reads it waits on.
# `__settleShifts` waits for two frames the page has rendered, not animation
# frames, which the test's clock fakes as timers that run ahead of a busy
# renderer, then takes the shifts they reported, which the observer would
# otherwise deliver later.
_SHIFTS_OUTSIDE_STATUS = """
(() => {
  globalThis.__shifts = [];
  const record = (entries) => {
    for (const entry of entries) {
      const moved = entry.sources.map((source) => source.node)
        .map((node) => node?.nodeType === 1 ? node : node?.parentElement)
        .filter((node) => node?.closest('.masthead') && !node.closest('.shell-status'));
      if (moved.length)
        globalThis.__shifts.push([entry.value, moved.map((node) => node.className || node.tagName)]);
    }
  };
  const observer = new PerformanceObserver((list) => record(list.getEntries()));
  observer.observe({type: 'layout-shift', buffered: true});
  const rendered = () => new Promise((done) => {
    const watch = new ResizeObserver(() => { watch.disconnect(); done(); });
    watch.observe(document.documentElement);
  });
  globalThis.__settleShifts = async () => {
    await rendered();
    await rendered();
    record(observer.takeRecords());
  };
})();
"""

# Inter has loaded and swapped in, and nothing else is loading.
_FONT_SETTLED = """async () => {
  await document.fonts.load('1em Inter');
  await document.fonts.ready;
}"""

_MASTHEAD_GEOMETRY = """() => {
  const box = (selector) => {
    const bounds = document.querySelector(selector).getBoundingClientRect();
    return [bounds.left, bounds.top, bounds.width, bounds.height].map(Math.round);
  };
  return {
    masthead: box('.masthead'),
    nav: box('.masthead nav'),
    static: document.documentElement.dataset.masthead === 'static',
  };
}"""


def test_masthead_holds_still_as_a_page_becomes_scrollable() -> None:
    """With classic scrollbars, a page growing tall enough to scroll moves no
    part of the masthead, even at the widths where the scrollbar's gutter would
    cross one of its steps (#1291)."""
    for width in (1200, 761):
        with ExitStack() as stack:
            playwright = stack.enter_context(sync_playwright())
            # Headless Chromium hides scrollbars unless asked not to.
            browser = playwright.chromium.launch(
                headless=True, ignore_default_args=["--hide-scrollbars"]
            )
            stack.callback(browser.close)
            page = browser.new_page(
                viewport={"width": width, "height": 900}, locale="en-US"
            )
            page.add_init_script(_LIVE_UPDATE_STREAM)
            _serve_cohort(page)
            page.goto("https://react-platform.invalid/library?lens=all")
            page.wait_for_load_state("networkidle")
            expect(page.locator("#main-content h1").first).to_be_visible()
            scrolls = "document.scrollingElement.scrollHeight > innerHeight"
            page.evaluate(
                "Object.assign(document.querySelector('main').style,"
                " {height: '0', overflow: 'hidden'})"
            )
            page.evaluate(_TWO_FRAMES)
            assert not page.evaluate(scrolls), width
            short = page.evaluate(_MASTHEAD_GEOMETRY)
            page.evaluate("document.querySelector('main').removeAttribute('style')")
            page.evaluate(_TWO_FRAMES)
            assert page.evaluate(scrolls), width
            assert page.evaluate(_MASTHEAD_GEOMETRY) == short, width


# The preparation states the masthead names, as overrides of the cohort's read.
_PREPARATION_STATES: dict[str, dict[str, object]] = {
    "absent": {"libraries": []},
    "Preparation idle": {"active": False, "actionable": False},
    "Preparing libraries": {"actionable": False},
    "Preparation needs you": {},
    "Preparation paused": {"paused": True},
    "Preparation stopped": {"recovery_required": True},
}


def test_masthead_holds_still_while_status_changes() -> None:
    """Preparation loading, absent and in each of its states, and the update
    stream dropping and returning, never move the masthead or its
    destinations: nothing outside the status slot shifts and no label in the
    masthead is clipped, at every width of the ladder. Enlarged text is root font-size 200% (rem and container
    queries respond to it; px media queries do not): there the destinations
    keep their place, and the masthead may change size only while it is
    static, in the page's flow (#1291). Recording starts only once the web
    font has swapped in, which moves every label and is not status (#1555)."""
    styles = {"100%": "", "200%": "html { font-size: 200% !important; }"}
    text = "100%"
    state = {"preparation": "absent"}
    held: list[Route] = []

    def preparation(route: Route) -> None:
        if state["preparation"] == "loading":
            held.append(route)
            return
        payload = cast("dict[str, object]", rich_payload("/api/v1/review-preparation"))
        payload |= _PREPARATION_STATES[state["preparation"]]
        route.fulfill(content_type="application/json", body=json.dumps(payload))

    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_CONTROLLED_UPDATE_STREAM)
        page.add_init_script(_SHIFTS_OUTSIDE_STATUS)
        page.clock.install()
        _serve_cohort(page, stylesheet=lambda: styles[text])
        page.route("**/api/v1/review-preparation", preparation)
        trigger = page.locator(".masthead .preparation-activity > button")
        notice = page.locator(".masthead .live-state")
        for text in styles:
            for width in (1440, 1200, 1100, 1025, 1024, 884, 761, 760, 390, 375, 320):
                where = f"{text} text at {width}px"
                page.set_viewport_size({"width": width, "height": 900})
                state["preparation"] = "loading"
                page.goto("https://react-platform.invalid/settings?group=connection")
                page.get_by_role("heading", name="Settings", exact=True).wait_for()
                page.evaluate(_FONT_SETTLED)
                page.evaluate(_TWO_FRAMES)
                expect(trigger).to_have_count(0)
                states = {"loading": page.evaluate(_MASTHEAD_GEOMETRY)}
                clipped: list[str] = []
                # The route has painted; from here only status changes.
                page.evaluate(
                    "async () => { await globalThis.__settleShifts();"
                    " globalThis.__shifts.length = 0 }"
                )
                state["preparation"] = "absent"
                while held:
                    preparation(held.pop())
                page.evaluate(_TWO_FRAMES)
                states["absent"] = page.evaluate(_MASTHEAD_GEOMETRY)
                # Each state live, then with the stream down; the notice waits
                # a second before it shows, which the clock runs through.
                for label in list(_PREPARATION_STATES)[1:]:
                    state["preparation"] = label
                    # The owner is present: without input for ten seconds of
                    # the page's clock, which its jumps soon reach, a tab
                    # defers preparation updates as idle.
                    page.keyboard.press("Shift")
                    page.evaluate("() => globalThis.__publish('preparation')")
                    # The icon speaks the label, then any source sentences
                    # the cohort's lookups add (#1494).
                    expect(trigger).to_have_accessible_name(
                        re.compile(f"^{re.escape(label)}(\\. |$)")
                    )
                    page.evaluate(_TWO_FRAMES)
                    states[label] = page.evaluate(_MASTHEAD_GEOMETRY)
                    clipped += [
                        f"{label}: {c}" for c in page.evaluate(_MASTHEAD_CLIPPED)
                    ]
                    page.evaluate("() => globalThis.__drop()")
                    page.clock.run_for(1_100)
                    expect(notice).to_be_visible()
                    page.evaluate(_TWO_FRAMES)
                    states[f"{label}, reconnecting"] = page.evaluate(_MASTHEAD_GEOMETRY)
                    clipped += [
                        f"{label}, reconnecting: {c}"
                        for c in page.evaluate(_MASTHEAD_CLIPPED)
                    ]
                    page.evaluate("() => globalThis.__restore()")
                    expect(notice).to_have_count(0)
                page.evaluate(_TWO_FRAMES)
                states["restored"] = page.evaluate(_MASTHEAD_GEOMETRY)
                # Whatever the status says, every control keeps its whole label.
                assert clipped == [], f"{where}: {clipped}"
                navs = {state["nav"][0] for state in states.values()}
                assert len(navs) == 1, f"{where}: the destinations moved {states}"
                boxes = {
                    json.dumps([state["masthead"], state["nav"]])
                    for state in states.values()
                }
                if text == "100%":
                    assert len(boxes) == 1, f"{where}: the masthead moved {states}"
                    shifts = page.evaluate(
                        "async () => { await globalThis.__settleShifts();"
                        " return globalThis.__shifts }"
                    )
                    assert shifts == [], f"{where}: {shifts}"
                elif len(boxes) > 1:
                    assert all(state["static"] for state in states.values()), (
                        f"{where}: a sticky masthead changed size {states}"
                    )


# The masthead's links and buttons whose label runs past their box.
_MASTHEAD_CLIPPED = """() => [...document.querySelectorAll('.masthead :is(a, button)')]
  .filter((node) => node.getClientRects().length > 0 && node.scrollWidth > node.clientWidth)
  .map((node) => `${node.textContent.trim()} by ${node.scrollWidth - node.clientWidth}px`)"""


# Where the masthead and the focused control are, and every sticky region.
_MASTHEAD_COVER = """() => {
  const masthead = document.querySelector('.masthead');
  const bounds = masthead.getBoundingClientRect();
  const focused = document.activeElement;
  const focus = focused && focused !== document.body && !masthead.contains(focused)
    ? focused.getBoundingClientRect() : null;
  const sticky = [...document.querySelectorAll('main *')]
    .filter((node) => getComputedStyle(node).position === 'sticky'
      && getComputedStyle(node).top !== 'auto' && node.getClientRects().length > 0)
    .map((node) => [String(node.className).slice(0, 40), Math.round(node.getBoundingClientRect().top),
      Math.round(parseFloat(getComputedStyle(node).top))]);
  return {
    static: document.documentElement.dataset.masthead === 'static',
    position: getComputedStyle(masthead).position,
    share: bounds.height / innerHeight,
    height: bounds.height,
    bottom: bounds.bottom,
    focus: focus && [focused.tagName, (focused.textContent || '').trim().slice(0, 32),
      Math.round(focus.top), Math.round(focus.bottom)],
    sticky,
  };
}"""


def test_compact_and_enlarged_masthead_never_covers_content() -> None:
    """The masthead sticks only while it takes at most a sixth of the
    viewport, and otherwise scrolls with the page; whichever it is, no focused
    control and no sticky region lies beneath it, and the preparation popover
    opens inside the viewport. Enlarged text is root font-size 200%, which rem
    and container queries follow and px media queries do not (#1291)."""
    styles = {"100%": "", "200%": "html { font-size: 200% !important; }"}
    text = "100%"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page, stylesheet=lambda: styles[text])
        for text in styles:
            for width, height in (
                (375, 812),
                (375, 667),
                (320, 568),
                (320, 640),
                (390, 844),
                (1024, 768),
                (1440, 900),
            ):
                page.set_viewport_size({"width": width, "height": height})
                for route in (
                    "/library?lens=all",
                    "/policy?section=identity",
                    "/activity?eventType=all&rangeDays=30&page=1&pageSize=25",
                ):
                    where = f"{text} text at {width}x{height} on {route}"
                    page.goto(f"https://react-platform.invalid{route}")
                    page.locator("main h1").first.wait_for()
                    page.locator(".masthead .preparation-activity > button").wait_for()
                    # The heading is there before the page's reads land, and
                    # until then it may hold nothing to tab to.
                    page.locator(
                        "main :is(a[href], button:enabled, input:enabled):visible"
                    ).first.wait_for()
                    page.evaluate(_TWO_FRAMES)
                    cover = page.evaluate(_MASTHEAD_COVER)
                    assert cover["static"] == (cover["share"] > 1 / 6), (
                        f"{where}: {cover}"
                    )
                    assert cover["position"] == (
                        "relative" if cover["static"] else "sticky"
                    ), f"{where}: {cover}"
                    if text == "100%" and (width, height) == (375, 812):
                        # No phone pays more chrome than before (#1291).
                        assert cover["height"] <= 160.5, f"{where}: {cover}"
                        top = page.evaluate(
                            "() => document.querySelector('main').getBoundingClientRect().top"
                        )
                        assert top <= 176, f"{where}: content starts at {top}"
                    page.locator(".skip-link").focus()
                    reached_content = False
                    for _ in range(18):
                        page.keyboard.press("Tab")
                        # A page with fewer stops wraps back to the skip link,
                        # which is drawn over the masthead by design. It must
                        # have reached the page's content first.
                        if page.evaluate(
                            "() => document.activeElement?.classList.contains('skip-link')"
                        ):
                            assert reached_content, f"{where}: wrapped before content"
                            break
                        reached_content = reached_content or page.evaluate(
                            "() => Boolean(document.activeElement?.closest('main'))"
                        )
                        cover = page.evaluate(_MASTHEAD_COVER)
                        if cover["focus"] is not None:
                            assert cover["focus"][2] >= cover["bottom"] - 1, (
                                f"{where}: focus under the masthead {cover}"
                            )
                    page.evaluate(
                        "() => window.scrollTo(0, document.body.scrollHeight / 2)"
                    )
                    page.evaluate(_TWO_FRAMES)
                    cover = page.evaluate(_MASTHEAD_COVER)
                    if not cover["static"]:
                        # Each region's sticky offset clears the masthead, and
                        # so does every region held at it. A region its own
                        # container is carrying away, at that container's end,
                        # scrolls on under the masthead like any content.
                        under = [
                            region
                            for region in cover["sticky"]
                            if region[2] < cover["bottom"] - 1
                            or region[2] - 1 <= region[1] < cover["bottom"] - 1
                        ]
                        assert under == [], f"{where}: under the masthead {cover}"
        # The popover opens inside the viewport, however the status wraps or
        # however tall the masthead grows, and each of its controls is in view
        # when focused (#1491).
        for width, height in (
            (1440, 900),
            (1100, 900),
            (884, 900),
            (390, 844),
            (375, 812),
            (320, 640),
        ):
            for text in styles:
                where = f"{text} text at {width}x{height}"
                page.set_viewport_size({"width": width, "height": height})
                page.goto("https://react-platform.invalid/settings?group=connection")
                trigger = page.locator(".masthead .preparation-activity > button")
                trigger.click()
                popover = page.get_by_role("region", name="Background activity")
                expect(popover).to_be_visible()
                box = popover.bounding_box()
                assert box is not None
                assert box["x"] >= 0 and box["x"] + box["width"] <= width, (
                    f"{where}: {box}"
                )
                assert box["y"] >= 0 and box["y"] + box["height"] <= height + 0.5, (
                    f"{where}: {box}"
                )
                for control in popover.get_by_role("button").all():
                    control.focus()
                    place = control.bounding_box()
                    assert place is not None
                    assert place["y"] >= 0 and place["y"] + place["height"] <= height, (
                        f"{where}: {control.text_content()} at {place}"
                    )
                page.keyboard.press("Escape")
                expect(trigger).to_be_focused()


# The open tooltip of the icon `selector`: its box, whether it takes the
# pointer, and the destinations it lies over.
_OPEN_TOOLTIP = """selector => {
  const tip = document.querySelector(`.masthead ${selector} .masthead-tooltip`);
  const box = tip.getBoundingClientRect();
  const over = [...document.querySelectorAll('.masthead nav a')].filter((link) => {
    const own = link.getBoundingClientRect();
    return Math.min(box.right, own.right) - Math.max(box.left, own.left) > 0 &&
      Math.min(box.bottom, own.bottom) - Math.max(box.top, own.top) > 0;
  }).map((link) => link.textContent.trim());
  return {
    shown: getComputedStyle(tip).visibility === 'visible',
    events: getComputedStyle(tip).pointerEvents,
    left: box.left, right: box.right, top: box.top, bottom: box.bottom, over,
  };
}"""
_MASTHEAD_ICONS = (".status-trigger", ".theme-toggle", ".sign-out")


def test_masthead_tooltips_never_take_a_destinations_click() -> None:
    """Where the destinations sit below the masthead icons (two rows below the
    760px step or with enlarged text, and the three rows of a 19rem shell), each icon's tooltip stays on the screen,
    lies over no destination and never takes the pointer, and a destination
    takes its click while a tooltip is open. In the one-row masthead the
    tooltip falls below the masthead and can be hovered, across the gap above
    it, without closing (#1494, Amendment 4)."""
    styles = {"100%": "", "200%": "html { font-size: 200% !important; }"}
    text = "100%"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 390, "height": 844}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page, stylesheet=lambda: styles[text])
        for text, width in (
            ("100%", 320),
            ("200%", 320),
            ("100%", 390),
            ("100%", 760),
            ("200%", 1024),
        ):
            where = f"{text} text at {width}px"
            page.set_viewport_size({"width": width, "height": 844})
            page.goto("https://react-platform.invalid/settings?group=connection")
            page.get_by_role("heading", name="Settings", exact=True).wait_for()
            for icon in _MASTHEAD_ICONS:
                page.locator(f".masthead {icon}").hover()
                tip = page.evaluate(_OPEN_TOOLTIP, icon)
                assert tip["shown"] and tip["events"] == "none", (
                    f"{where} {icon}: {tip}"
                )
                assert tip["over"] == [], f"{where} {icon}: {tip}"
                assert tip["left"] >= 0 and tip["right"] <= width, (
                    f"{where} {icon}: {tip}"
                )
            # With the theme switch's tooltip open, a destination takes its click.
            page.locator(".masthead .theme-toggle").hover()
            link = page.get_by_role("navigation").get_by_role(
                "link", name="Activity", exact=True
            )
            box = link.bounding_box()
            assert box is not None
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            expect(link).to_have_attribute("aria-current", "page")
        text = "100%"
        # The masthead keeps one row from the 760px step up (#2143).
        for shell in (761, 960, 1024, 1440):
            width = _viewport_for_shell(page, shell)
            page.goto("https://react-platform.invalid/settings?group=connection")
            page.get_by_role("heading", name="Settings", exact=True).wait_for()
            for icon in _MASTHEAD_ICONS:
                page.locator(f".masthead {icon}").hover()
                tip = page.evaluate(_OPEN_TOOLTIP, icon)
                assert tip["shown"] and tip["events"] == "auto", (
                    f"{width}px {icon}: {tip}"
                )
                assert tip["over"] == [] and tip["right"] <= width, (
                    f"{width}px {icon}: {tip}"
                )
        page.locator(".masthead .theme-toggle").hover()
        toggle = page.locator(".masthead .theme-toggle").bounding_box()
        tip = page.evaluate(_OPEN_TOOLTIP, ".theme-toggle")
        assert toggle is not None
        x = toggle["x"] + toggle["width"] / 2
        assert tip["left"] < x < tip["right"], (toggle, tip)
        page.mouse.move(x, toggle["y"] + toggle["height"] / 2)
        page.mouse.move(x, (tip["top"] + tip["bottom"]) / 2, steps=12)
        assert page.evaluate(_OPEN_TOOLTIP, ".theme-toggle")["shown"], tip


def _viewport_for_shell(page: Page, shell: int) -> int:
    """Size the viewport so the shell is `shell` px wide. A classic scrollbar's
    reserved gutter (`scrollbar-gutter: stable`) narrows the shell below the
    viewport wherever scrollbars are not overlaid, which would put a width just
    above a container step below it. The page must already show the shell."""
    page.set_viewport_size({"width": shell, "height": 900})
    gutter = page.evaluate(
        "() => innerWidth - document.querySelector('.app-shell').clientWidth"
    )
    width = shell + int(gutter)
    page.set_viewport_size({"width": width, "height": 900})
    return width


_MASTHEAD_ROWS = """() => {
  const middle = (selector) => {
    const box = document.querySelector(selector).getBoundingClientRect();
    return Math.round(box.top + box.height / 2);
  };
  return Object.fromEntries(
    ['.brand', '.masthead nav', '.shell-status', '.shell-actions'].map((s) => [s, middle(s)])
  );
}"""


def test_masthead_keeps_one_row_down_to_the_760px_step() -> None:
    """From 761px up, the mark, the destinations, the status and the actions
    share one row; at 760px the destinations take a row of their own below
    them, with the status still beside the actions (#2143)."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page)
        page.goto("https://react-platform.invalid/settings?group=connection")
        page.get_by_role("heading", name="Settings", exact=True).wait_for()
        for width in (1199, 1024, 960, 761, 760):
            _viewport_for_shell(page, width)
            page.goto("https://react-platform.invalid/settings?group=connection")
            page.get_by_role("heading", name="Settings", exact=True).wait_for()
            page.evaluate(_TWO_FRAMES)
            assert (
                page.evaluate("() => document.querySelector('.app-shell').clientWidth")
                == width
            )
            rows = page.evaluate(_MASTHEAD_ROWS)
            nav = rows.pop(".masthead nav")
            assert len(set(rows.values())) == 1, f"{width}px: {rows}"
            if width > 760:
                assert nav == rows[".brand"], f"{width}px: {nav} {rows}"
            else:
                assert nav > rows[".brand"] + 22, f"{width}px: {nav} {rows}"


# The popover's own controls and its end, against the finish tray: the end of
# the scrolled popover, and each control scrolled into view, lie above the
# tray and take a press there.
_POPOVER_ABOVE_TRAY = """() => {
  const popover = document.querySelector('.preparation-popover');
  const tray = document.querySelector('.cm-finish-tray').getBoundingClientRect();
  const controls = [...popover.querySelectorAll('button')].map((node) => {
    node.scrollIntoView({block: 'nearest'});
    const box = node.getBoundingClientRect();
    const hit = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
    return [node.textContent.trim(), Math.round(box.bottom), !!hit && node.contains(hit)];
  });
  return {
    trayTop: Math.round(tray.top),
    end: Math.round(popover.getBoundingClientRect().bottom),
    controls,
  };
}"""


def test_preparation_popover_ends_above_the_finish_tray() -> None:
    """With Source lookups listed, the popover on Settings and on Policy ends
    above the floating finish tray, so Pause and Close stay in view and take a
    press (#1494, Amendment 4)."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 390, "height": 844}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page)
        for route, (width, height) in (
            ("/settings?group=providers", (390, 844)),
            ("/settings?group=providers", (375, 667)),
            # On a phone Policy's tray is taller than a third of the window,
            # so it settles into the page; it floats on these.
            ("/policy?section=identity", (1024, 768)),
            ("/policy?section=identity", (884, 600)),
        ):
            where = f"{route} at {width}x{height}"
            page.set_viewport_size({"width": width, "height": height})
            page.goto(f"https://react-platform.invalid{route}")
            tray = page.locator(".cm-finish-tray")
            expect(tray).to_be_visible()
            assert tray.evaluate("node => getComputedStyle(node).position") == (
                "sticky"
            ), where
            page.locator(".masthead .preparation-activity > button").click()
            popover = page.get_by_role("region", name="Background activity")
            expect(
                popover.get_by_role("region", name="Source lookups", exact=True)
            ).to_be_visible()
            page.evaluate(_TWO_FRAMES)
            found = page.evaluate(_POPOVER_ABOVE_TRAY)
            assert found["end"] <= found["trayTop"], f"{where}: {found}"
            names = [name for name, _, _ in found["controls"]]
            assert {"Pause", "Close"} <= set(names), f"{where}: {found}"
            for name, bottom, pressable in found["controls"]:
                assert bottom <= found["trayTop"] and pressable, (
                    f"{where}: {name} {found}"
                )
            page.keyboard.press("Escape")


def test_settings_reviewer_services_and_tasks_fit_a_phone() -> None:
    """Settings > Reviewer (#2056) keeps every row inside a 390 px phone at 100%
    and 200% text, with lab keys saved, a model chosen, a task's OpenRouter
    controls open and a Remove confirm open."""
    # The OpenRouter view as the server answers it, with its key saved and no
    # task on OpenRouter.
    access = {
        **_wire_body("put-reviewer-access-openrouter"),
        "revision": 1,
        "openrouter_key_configured": True,
        "mapping": None,
        "description_mapping": None,
        "description_metadata": None,
        "description": None,
        "taste_mapping": None,
        "taste_metadata": None,
        "judge_mapping": None,
        "judge_metadata": None,
        "cover_metadata": None,
    }
    luna = {"engine": "openai", "family": "gpt_luna"}
    labs = {
        **_LABS_VIEW,
        "revision": 1,
        "keys_configured": {"anthropic": True, "openai": True, "openrouter": True},
        "mappings": {
            "cover_observation": luna,
            "description_rewrite": None,
            "cover_taste_build": {"engine": "anthropic", "family": "claude_sonnet"},
            "cover_taste_judge": luna,
        },
    }
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 390, "height": 844}, locale="en-US")
        _serve_cohort(page)
        page.route(
            "**/api/v1/reviewer-access",
            lambda route: route.fulfill(json=access),
        )
        page.route(
            "**/api/v1/reviewer-access/labs",
            lambda route: route.fulfill(json=labs),
        )
        page.goto("https://react-platform.invalid/settings?group=reviewer")
        description = page.get_by_role("combobox", name="Model for Description adviser")
        expect(description).not_to_have_attribute("aria-disabled", "true")
        expect(
            page.get_by_role("combobox", name="Model for Cover reviewer")
        ).to_have_value("gpt_luna")
        description.select_option("openrouter")
        expect(
            page.get_by_role(
                "button", name="Use this OpenRouter model for descriptions"
            )
        ).to_be_visible()
        anthropic = page.locator(".settings-field-row").filter(
            has=page.get_by_role("heading", level=4, name="Anthropic", exact=True)
        )
        anthropic.get_by_role("button", name="Remove").click()
        expect(
            anthropic.get_by_text("Removing it turns off Taste profile.")
        ).to_be_visible()
        for size in ("", "200%"):
            set_root_text(page, size)
            page.evaluate(_TWO_FRAMES)
            found = page.evaluate("""() => ({
              scroll: document.documentElement.scrollWidth - innerWidth,
              spills: [...document.querySelectorAll('.settings-reviewer .settings-field-row')]
                .flatMap(row => {
                  const edge = row.getBoundingClientRect().right;
                  return [...row.querySelectorAll('*')]
                    .filter(node => node.getBoundingClientRect().right > edge + 1)
                    .map(node => node.tagName + ':' + (node.textContent || '').slice(0, 30));
                }),
            })""")
            assert found["scroll"] <= 0 and found["spills"] == [], (size, found)
        set_root_text(page, "")


# The popover's text sizes, the Source lookups heading against its entries,
# and Retry now's look beside a library's Scan now.
_POPOVER_TYPE = """() => {
  const popover = document.querySelector('.preparation-popover');
  const size = (node) => parseFloat(getComputedStyle(node).fontSize);
  const look = (node) => {
    const style = getComputedStyle(node);
    return [style.fontSize, style.fontWeight, style.paddingTop, style.paddingLeft,
      style.color, style.backgroundColor, style.borderTopWidth, style.justifySelf,
      Math.round(node.getBoundingClientRect().height)];
  };
  const lookups = popover.querySelector('.source-lookups');
  const button = (scope, name) => [...scope.querySelectorAll('button')]
    .find((node) => node.textContent.trim() === name);
  return {
    body: size(document.body),
    popover: size(popover),
    sizes: [...popover.querySelectorAll('h3, strong, span, p, small, li, a, button')]
      .map((node) => [node.tagName.toLowerCase(), node.textContent.trim().slice(0, 30), size(node)]),
    heading: size(lookups.querySelector('h3')),
    entries: Math.max(...[...lookups.querySelectorAll('li, li *')].map(size)),
    retry: look(button(lookups, 'Retry now')),
    scan: look(button(popover, 'Scan now')),
  };
}"""


def test_preparation_popover_keeps_its_type_and_hides_the_status_tooltip() -> None:
    """While the popover is open, the status icon's tooltip stays hidden, by
    pointer and by keyboard, at 390 and 1280 px. On a phone the popover keeps
    the sizes it has on a wide screen: the masthead's small type is for its own
    line and buttons only. The Source lookups heading is never smaller than
    its entries, and Retry now looks like Scan now (#1494, Amendment 7)."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1280, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page)
        found = {}
        for width, height in ((1280, 900), (390, 844)):
            page.set_viewport_size({"width": width, "height": height})
            page.goto("https://react-platform.invalid/settings?group=providers")
            page.get_by_role("heading", name="Settings", exact=True).wait_for()
            trigger = page.locator(".masthead .status-trigger")
            popover = page.get_by_role("region", name="Background activity")
            # By pointer: the tooltip shows on hover, and hides once pressed.
            trigger.hover()
            assert page.evaluate(_OPEN_TOOLTIP, ".status-trigger")["shown"], width
            trigger.click()
            expect(popover).to_be_visible()
            expect(trigger).to_be_focused()
            page.evaluate(_TWO_FRAMES)
            tip = page.evaluate(_OPEN_TOOLTIP, ".status-trigger")
            assert not tip["shown"], f"{width}px pointer: {tip}"
            found[width] = page.evaluate(_POPOVER_TYPE)
            page.keyboard.press("Escape")
            expect(popover).to_be_hidden()
            # By keyboard: focus shows the tooltip, and Enter hides it.
            page.mouse.move(0, height - 1)
            trigger.blur()
            trigger.focus()
            page.keyboard.press("Shift+Tab")
            page.keyboard.press("Tab")
            expect(trigger).to_be_focused()
            assert page.evaluate(_OPEN_TOOLTIP, ".status-trigger")["shown"], width
            page.keyboard.press("Enter")
            expect(popover).to_be_visible()
            expect(trigger).to_be_focused()
            page.evaluate(_TWO_FRAMES)
            tip = page.evaluate(_OPEN_TOOLTIP, ".status-trigger")
            assert not tip["shown"], f"{width}px keyboard: {tip}"
            page.keyboard.press("Escape")
        wide, phone = found[1280], found[390]
        assert phone["popover"] == phone["body"] == wide["popover"], (phone, wide)
        assert phone["sizes"] == wide["sizes"], (phone["sizes"], wide["sizes"])
        for where, type_ in (("1280px", wide), ("390px", phone)):
            assert type_["heading"] >= type_["entries"], f"{where}: {type_}"
            assert type_["retry"] == type_["scan"], f"{where}: {type_}"


# The words an owner reads as interface: headings, controls, labels and the
# pager's status. The #1290 review choices, covers and works rows are proved
# by their own tests; works rows are walked here too, at desktop widths, where
# enlarged text must widen their column rather than split their words.
_UI_LABELS = (
    ":is(h1, h2, h3, h4, button, a, label, summary, legend, dt, th, "
    ".library-pager > span):not(:is({owned}), :is({owned}) *)".format(
        owned=".workspace-detail .value-choice, .field-filmstrip, .cover-card, "
        ".library-cover-card, .library-work-row, .metadata-choice"
    )
)
_WORKS_ROWS = ".library-work-row"
# A work's title and authors in the Attention rail and on a decision's
# choices: data words that must stay whole wherever their line could hold them,
# at every width (#1530).
_WORK_TITLES = ".attention-work-identity, .workspace-detail .value-choice strong"
# Of the split words `_POLICY_MID_WORD` found, those the layout split without
# need. A word may break only when it is wider than its whole line box. For a
# word of the interface that box must also hold at least half the page's
# width: a narrower one is a column the layout squeezed. A data token -- an
# id, a path, an address, an unbroken title -- may break in any box it
# overflows.
_NEEDLESS_SPLITS = """([selector, words]) => {
  const main = document.querySelector('#main-content');
  const page = main.clientWidth - parseFloat(getComputedStyle(main).paddingLeft)
    - parseFloat(getComputedStyle(main).paddingRight);
  const token = word => /[\\/_:.@=#?&<>\\d]/.test(word) || word.length > 24;
  const lineBox = node => {
    let box = node;
    while (['inline', 'contents'].includes(getComputedStyle(box).display)) box = box.parentElement;
    const style = getComputedStyle(box);
    return box.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
  };
  const needless = new Set();
  for (const node of document.querySelectorAll(selector)) {
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    for (let text = walker.nextNode(); text; text = walker.nextNode())
      for (const match of text.data.matchAll(/[^\\s\\u2010-\\u2014-]+/g)) {
        if (!words.includes(match[0])) continue;
        const range = document.createRange();
        range.setStart(text, match.index);
        range.setEnd(text, match.index + match[0].length);
        const rects = [...range.getClientRects()].filter(rect => rect.width > 0);
        if (new Set(rects.map(rect => Math.round(rect.top))).size < 2) continue;
        const width = rects.reduce((sum, rect) => sum + rect.width, 0);
        const room = lineBox(text.parentElement);
        const excused = width > room - 1 && (token(match[0]) || room >= page / 2);
        if (!excused)
          needless.add(`${match[0]} (${Math.round(width)}px in ${Math.round(room)}px, `
            + `${node.tagName.toLowerCase()} "${node.textContent.trim().slice(0, 40)}")`);
      }
  }
  return [...needless];
}"""


def test_words_break_only_where_they_must() -> None:
    """No interface word splits where the layout could have kept it whole, on
    every route state at every frozen width and both text sizes, and no page
    is wider than the window (#1291). Enlarged text is root font-size 200%.
    From 1100px up a works row's words, title included, stay whole too, and a
    work's title in the Attention rail and on its choices does at every width
    (#1530)."""
    routes = {
        "library": "/library?lens=all",
        "selected": "/library?lens=all&preview=case-1",
        "attention": "/library?lens=all&attention=open",
        "review": "/review/case-1",
        "policy": "/policy?section=identity",
        "activity": "/activity?eventType=all&rangeDays=30&page=1&pageSize=25",
        "settings": "/settings?group=connection",
    }
    styles = {"default": "", "200%": "html { font-size: 200% !important; }"}
    text = "default"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page, stylesheet=lambda: styles[text])
        failures = []
        for text in styles:
            for name, route in routes.items():
                for width in (1440, 1200, 1100, 1024, 884, 760, 390, 375, 320):
                    where = f"{name}, {text} text at {width}px"
                    page.set_viewport_size({"width": width, "height": 900})
                    page.goto("https://react-platform.invalid" + route)
                    page.wait_for_load_state("networkidle")
                    expect(page.locator("#main-content h1").first).to_be_visible()
                    page.evaluate(_TWO_FRAMES)
                    split = page.evaluate(_POLICY_MID_WORD, _UI_LABELS)
                    if split:
                        needless = page.evaluate(_NEEDLESS_SPLITS, [_UI_LABELS, split])
                        failures += [f"{where}: {word}" for word in needless]
                    rows = page.evaluate(_POLICY_MID_WORD, _WORKS_ROWS)
                    if rows and width >= 1100:
                        needless = page.evaluate(_NEEDLESS_SPLITS, [_WORKS_ROWS, rows])
                        failures += [f"{where}: works row {word}" for word in needless]
                    titles = page.evaluate(_POLICY_MID_WORD, _WORK_TITLES)
                    if titles:
                        needless = page.evaluate(
                            _NEEDLESS_SPLITS, [_WORK_TITLES, titles]
                        )
                        failures += [f"{where}: work title {word}" for word in needless]
                    overflow = page.evaluate(
                        "document.scrollingElement.scrollWidth - innerWidth"
                    )
                    if overflow > 0:
                        failures.append(f"{where}: the page is {overflow}px too wide")
        assert failures == [], "\n".join(failures)


# Cells of one Activity row that overlap another cell of the same row.
_ROW_OVERLAPS = """() => [...document.querySelectorAll('.cm-activity-event-group article')]
  .flatMap(row => {
    const cells = [...row.children].filter(cell => {
      const box = cell.getBoundingClientRect();
      return box.width > 0 && box.height > 0 && !cell.matches('.sr-only');
    });
    return cells.flatMap((cell, index) => cells.slice(index + 1).flatMap(other => {
      const [a, b] = [cell.getBoundingClientRect(), other.getBoundingClientRect()];
      const across = Math.min(a.right, b.right) - Math.max(a.left, b.left);
      const down = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
      return across > 1 && down > 1
        ? [`"${cell.textContent.trim().slice(0, 20)}" overlaps "${other.textContent.trim().slice(0, 20)}"`]
        : [];
    }));
  })"""


# Each pagination or filter control cut short by its own box or by an
# ancestor that clips it. A row that scrolls, as the phone filters do, is not
# cutting what it scrolls to.
_CUT_CONTROLS = """() => [...document.querySelectorAll(
    '.cm-activity-pagination :is(button, input, .cm-dropdown-trigger, strong, span),'
    + ' .cm-activity-filters button, .cm-activity-search input,'
    + ' .cm-activity-range :is(.cm-dropdown-trigger, .cm-dropdown-trigger > span)')]
  .filter((node) => node.getClientRects().length)
  .flatMap((node) => {
    const name = `${node.className || node.tagName} "${node.textContent.trim().slice(0, 32)}"`;
    const box = node.getBoundingClientRect();
    const found = node.scrollWidth - node.clientWidth > 1
      ? [`${name} is clipped by ${node.scrollWidth - node.clientWidth}px`] : [];
    for (let parent = node.parentElement; parent; parent = parent.parentElement) {
      const overflow = getComputedStyle(parent).overflowX;
      if (overflow === 'auto' || overflow === 'scroll') break;
      if (overflow === 'visible') continue;
      const bounds = parent.getBoundingClientRect();
      const past = Math.max(box.right - bounds.right, bounds.left - box.left);
      if (past > 0.5) {
        found.push(`${name} is cut by ${Math.round(past)}px`);
        break;
      }
    }
    return found;
  })"""


# How many rows the pager's pages and page jump take.
_PAGER_ROWS = """() => {
  const boxes = [...document.querySelector('.cm-activity-pagination-nav').children]
    .filter((node) => node.getClientRects().length)
    .map((node) => node.getBoundingClientRect())
    .sort((a, b) => a.top - b.top);
  let rows = 0;
  let bottom = -Infinity;
  for (const box of boxes) if (box.top >= bottom) { rows += 1; bottom = box.bottom; }
  return rows;
}"""


# Activity's filter chips and Details buttons shorter than a 2.75rem target.
_SHORT_LEDGER_TARGETS = """() => {
  const floor = 2.75 * parseFloat(getComputedStyle(document.documentElement).fontSize);
  return [...document.querySelectorAll(
      '.cm-activity-filters button, .cm-activity-event-group article > button, '
      + '.cm-activity-pagination button, .cm-activity-page-jump input')]
    .filter((node) => node.getClientRects().length)
    .map((node) => [node.textContent.trim().slice(0, 24), node.getBoundingClientRect().height])
    .filter(([, height]) => height < floor - 0.5)
    .map(([name, height]) => `"${name}" is ${Math.round(height)}px tall, under ${floor}px`);
}"""


def test_activity_ledger_rows_fit_at_every_width_and_text_size() -> None:
    """At ordinary text and with root font-size 200%, every Activity row -- a
    check's members open -- keeps its promises and whole labels, with no cell
    clipped, past its row or over another, and no pagination or filter control
    cut short, from the widest window to the narrowest phone (#1291). Every
    filter chip, Details button and pager control is a full 2.75rem target
    (#1491)."""
    styles = {"100%": "", "200%": "html { font-size: 200% !important; }"}
    text = "100%"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page, stylesheet=lambda: styles[text])

        # One page shows no pager, so the ledger reads as three pages and the
        # pager's rows and targets are measured.
        def three_pages(route: Route) -> None:
            payload = cast("dict[str, Any]", rich_payload(route.request.url))
            ledger = payload["ledger"]
            ledger |= {"page_count": 3, "total": 3 * ledger["page_size"]}
            route.fulfill(content_type="application/json", body=json.dumps(payload))

        page.route("**/api/v1/activity?*", three_pages)
        for text in styles:
            page.set_viewport_size({"width": 1440, "height": 900})
            page.goto(
                "https://react-platform.invalid/activity"
                "?eventType=all&rangeDays=30&page=1&pageSize=25"
            )
            expect(page.locator(".cm-activity-pagination-nav")).to_be_visible()
            page.locator("article.is-checks").get_by_role("button").click()
            expect(page.locator(".cm-activity-checks > li").first).to_be_visible()
            for width in (1440, 1100, 884, 761, 760, 430, 390, 375, 320):
                page.set_viewport_size({"width": width, "height": 900})
                page.evaluate(_TWO_FRAMES)
                where = f"{text} text at {width}px"
                if text == "100%" and 430 <= width <= 760:
                    # The pages and the page jump wrap only when one row cannot hold them.
                    assert page.evaluate(_PAGER_ROWS) == 1, where
                # Cards follow the ledger's own width, not the window's.
                cards = page.evaluate(
                    "() => getComputedStyle(document.querySelector('.cm-activity-columns'))"
                    ".display === 'none'"
                )
                assert page.evaluate(_ROW_PROMISES, cards) == [], where
                labels = page.evaluate(_ROW_LABELS, cards)
                assert labels == [], f"{where}: {labels}"
                overlaps = page.evaluate(_ROW_OVERLAPS)
                assert overlaps == [], f"{where}: {overlaps}"
                clipped = [
                    failure
                    for node in page.locator(
                        ".cm-activity-event-group article button"
                    ).all()
                    for failure in node.evaluate(_NAMED_CLIP)
                ]
                assert clipped == [], f"{where}: {clipped}"
                cut = page.evaluate(_CUT_CONTROLS)
                assert cut == [], f"{where}: {cut}"
                short = page.evaluate(_SHORT_LEDGER_TARGETS)
                assert short == [], f"{where}: {short}"


# Each Policy selected value cut short inside its control.
_TRUNCATED_VALUES = """() => [...document.querySelectorAll(
    '.cm-policy-route .cm-dropdown-trigger > span')]
  .filter((node) => node.getClientRects().length && node.scrollWidth > node.clientWidth + 1)
  .map((node) => `"${node.textContent.trim()}" by ${node.scrollWidth - node.clientWidth}px`)"""
# Each word split across lines although the column it sits in could hold it.
_SPLIT_THOUGH_THE_COLUMN_FITS = """([selector, column]) => {
  const room = document.querySelector(column).clientWidth;
  const found = [];
  for (const node of document.querySelectorAll(selector)) {
    const walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    for (let text = walker.nextNode(); text; text = walker.nextNode())
      for (const match of text.data.matchAll(/[^\\s\\u2010-\\u2014-]+/g)) {
        const range = document.createRange();
        range.setStart(text, match.index);
        range.setEnd(text, match.index + match[0].length);
        const rects = [...range.getClientRects()].filter((rect) => rect.width > 0);
        if (new Set(rects.map((rect) => Math.round(rect.top))).size < 2) continue;
        const width = rects.reduce((sum, rect) => sum + rect.width, 0);
        if (width < room) found.push(`${match[0]} (${Math.round(width)}px; the column is ${room}px)`);
      }
  }
  return found;
}"""


def test_insets_and_columns_never_cut_a_word_short() -> None:
    """A Policy value is never truncated in its control, at any width and
    either text size, and on the narrowest phones at 200% text the provider
    recovery card's insets leave its words the line the Activity column
    allows (#1291)."""
    styles = {"100%": "", "200%": "html { font-size: 200% !important; }"}
    text = "100%"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page, stylesheet=lambda: styles[text])
        failures = []
        for text in styles:
            for width in (1440, 1200, 1100, 1024, 884, 761, 760, 390, 320):
                page.set_viewport_size({"width": width, "height": 900})
                page.goto("https://react-platform.invalid/policy?section=identity")
                page.wait_for_load_state("networkidle")
                expect(page.locator(".cm-policy-field").first).to_be_visible()
                page.evaluate(_TWO_FRAMES)
                failures += [
                    f"Policy, {text} text at {width}px: {value}"
                    for value in page.evaluate(_TRUNCATED_VALUES)
                ]
        text = "200%"
        for width in (390, 375, 320):
            page.set_viewport_size({"width": width, "height": 900})
            page.goto(
                "https://react-platform.invalid/activity"
                "?eventType=all&rangeDays=30&page=1&pageSize=25#activity-library-progress"
            )
            page.wait_for_load_state("networkidle")
            expect(page.locator(".activity-recovery")).to_be_visible()
            page.evaluate(_TWO_FRAMES)
            failures += [
                f"recovery, 200% text at {width}px: {word}"
                for word in page.evaluate(
                    _SPLIT_THOUGH_THE_COLUMN_FITS,
                    [".activity-recovery", ".cm-activity-route"],
                )
            ]
            # The changed pin's sentence sits in a bordered note at the foot of
            # the field; its insets leave each word the line the canvas allows
            # (#1346).
            page.goto(
                "https://react-platform.invalid/library?lens=all"
                "&preview=case-pins&field=genres"
            )
            page.wait_for_load_state("networkidle")
            expect(page.locator(".pin-note")).to_be_visible()
            page.evaluate(_TWO_FRAMES)
            failures += [
                f"pin note, 200% text at {width}px: {word}"
                for word in page.evaluate(
                    _SPLIT_THOUGH_THE_COLUMN_FITS,
                    [".pin-foot", ".decision-canvas"],
                )
            ]
        assert failures == [], "\n".join(failures)


def test_policy_summary_starts_in_view_and_prepared_changes_fit() -> None:
    """The active policy is visible on entry; comparisons keep space at 320px."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page)
        for dark in (False, True):
            page.emulate_media(color_scheme="dark" if dark else "light")
            for width, height in ((1280, 720), (390, 844), (320, 844)):
                page.set_viewport_size({"width": width, "height": height})
                page.goto("https://react-platform.invalid/policy")
                heading = page.get_by_role("heading", name="Library policy")
                expect(heading).to_be_focused()
                # The page places this focus, so it draws no ring.
                expect(heading).to_have_css("outline-style", "none")
                page.evaluate(_TWO_FRAMES)
                assert page.evaluate("scrollY") == 0
                for target in (
                    heading,
                    page.get_by_role("region", name="Active Automatic policy"),
                ):
                    box = target.bounding_box()
                    assert box is not None and 0 <= box["y"] < height
                    assert box["y"] + box["height"] <= height
                page.get_by_role("button", name="See changes", exact=True).click()
                rows = page.locator("#policy-prepared-changes .write-plan-row")
                rows.first.wait_for()
                page.evaluate(_TWO_FRAMES)
                assert page.evaluate("document.documentElement.scrollWidth") <= width
                assert (
                    page.evaluate(
                        _ESCAPED_CONTROLS,
                        ".cm-policy-automatic :is(button, summary, a)",
                    )
                    == []
                )
                for row in rows.all():
                    spaces = row.evaluate("""node => {
                        const work = node.querySelector('.write-plan-work');
                        const title = work.querySelector('strong').getBoundingClientRect();
                        const author = work.querySelector('span').getBoundingClientRect();
                        const values = node.querySelector('.write-plan-values').getBoundingClientRect();
                        const why = node.querySelector('.write-plan-why').getBoundingClientRect();
                        return {author: author.top >= title.bottom || author.left > title.right,
                            why: why.top > values.bottom};
                    }""")
                    assert spaces == {"author": True, "why": True}
                for count in page.locator(
                    "#policy-prepared-changes .write-plan-count"
                ).all():
                    assert (
                        count.evaluate(
                            "node => parseFloat(getComputedStyle(node).columnGap)"
                        )
                        > 0
                    )


def test_policy_sidebar_keeps_its_header_in_view_on_short_screens() -> None:
    """The Policy sidebar's header and first chapter can each be brought into
    view and pressed, clear of the masthead and the finish tray, on short
    phones at both text sizes and on short windows with root font-size 200%
    (#1291)."""
    styles = {"default": "", "200%": "html { font-size: 200% !important; }"}
    text = "default"
    cases = [
        (text, width, height)
        for text in styles
        for width, height in ((320, 568), (375, 667), (320, 640))
    ] + [
        ("200%", width, height)
        for width, height in ((1024, 768), (884, 800), (761, 600))
    ]
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page, stylesheet=lambda: styles[text])
        for text, width, height in cases:
            where = f"{text} text at {width}x{height}"
            page.set_viewport_size({"width": width, "height": height})
            page.goto("https://react-platform.invalid/policy?section=identity")
            expect(page.locator(".cm-finish-tray")).to_be_visible()
            page.evaluate(_TWO_FRAMES)
            for target in (
                ".cm-policy-sidebar > header strong",
                ".cm-policy-sidebar > header small",
                ".cm-policy-compact-sections .cm-dropdown-trigger"
                if width <= 760
                else ".cm-policy-sidebar nav button",
            ):
                found = page.locator(target).first.evaluate(
                    """node => {
                      node.scrollIntoView({block: 'nearest'});
                      const box = node.getBoundingClientRect();
                      const x = box.left + Math.min(box.width / 2, 20);
                      const y = box.top + Math.min(box.height / 2, 12);
                      const hit = y >= 0 && y < innerHeight ? document.elementFromPoint(x, y) : null;
                      const tray = document.querySelector('.cm-finish-tray').getBoundingClientRect();
                      const masthead = document.querySelector('.masthead').getBoundingClientRect();
                      return {
                        text: node.textContent.trim().slice(0, 24),
                        height: Math.round(box.height),
                        pressable: !!hit && (hit === node || node.contains(hit)),
                        underTray: box.bottom > tray.top + 1 && box.top < tray.bottom - 1,
                        underMasthead: box.top < masthead.bottom - 1 && box.bottom > masthead.top + 1,
                      };
                    }"""
                )
                assert found["pressable"], f"{where}: {found}"
                assert not found["underTray"], f"{where}: {found}"
                assert not found["underMasthead"], f"{where}: {found}"


# Controls in `selector` that run past the window or past an ancestor that
# clips or scrolls them, named with how far.
_ESCAPED_CONTROLS = """selector => [...document.querySelectorAll(selector)].flatMap(node => {
  const box = node.getBoundingClientRect();
  if (!box.width || !box.height) return [];
  const name = `${node.tagName.toLowerCase()} "${(node.textContent || node.getAttribute('aria-label') || node.name || '').trim().slice(0, 30)}"`;
  const found = [];
  if (box.left < -1 || box.right > document.documentElement.clientWidth + 1)
    found.push(`${name} runs past the window (${Math.round(box.left)}..${Math.round(box.right)})`);
  for (let ancestor = node.parentElement; ancestor && ancestor !== document.body; ancestor = ancestor.parentElement) {
    const style = getComputedStyle(ancestor);
    const edge = ancestor.getBoundingClientRect();
    if (style.overflowX !== 'visible' && (box.left < edge.left - 1 || box.right > edge.right + 1))
      found.push(`${name} runs ${Math.round(Math.max(edge.left - box.left, box.right - edge.right))}px past ${ancestor.className || ancestor.tagName}`);
  }
  return found;
})"""


# The Settings section picker's value cut short, or its trigger under 44px tall.
_CUT_SECTION_PICKER = """() => [...document.querySelectorAll(
    '.settings-compact-sections .cm-dropdown-trigger > span')]
  .filter((node) => node.getClientRects().length)
  .flatMap((node) => {
    const name = `section picker "${node.textContent.trim()}"`;
    const height = node.parentElement.getBoundingClientRect().height;
    return [
      ...(node.scrollWidth > node.clientWidth + 1
        ? [`${name} is cut by ${node.scrollWidth - node.clientWidth}px`] : []),
      ...(height < 44 ? [`${name} is ${Math.round(height)}px tall`] : []),
    ];
  })"""


def test_finish_actions_and_settings_fields_stay_inside_their_containers() -> None:
    """With root font-size 200%, no Policy finish step or action and no
    Settings field, label or control runs past the window or is clipped by
    the editor or sheet that holds it, at every frozen width (#1291)."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page, stylesheet=lambda: "html { font-size: 200% !important; }")
        routes = {
            "/policy?section=identity": ".cm-finish-tray :is(button, ol > li)",
        } | {
            f"/settings?group={group}": (
                ".settings-sheet :is(label, input, select, button, "
                ".settings-field-control)"
            )
            for group in (
                "connection",
                "libraries",
                "providers",
                "reviewer",
                "background",
                "access",
                "appearance",
            )
        }
        failures = []
        for width in (1440, 1100, 1024, 884, 760, 390, 375, 320):
            page.set_viewport_size({"width": width, "height": 900})
            for route, controls in routes.items():
                page.goto("https://react-platform.invalid" + route)
                page.wait_for_load_state("networkidle")
                expect(page.locator("#main-content h1").first).to_be_visible()
                page.evaluate(_TWO_FRAMES)
                assert page.locator(controls).count(), f"{route} has no {controls}"
                failures += [
                    f"{route} at {width}px: {failure}"
                    for failure in page.evaluate(_ESCAPED_CONTROLS, controls)
                ]
                failures += [
                    f"{route} at {width}px: {failure}"
                    for failure in page.evaluate(_CUT_SECTION_PICKER)
                ]
        assert failures == [], "\n".join(failures)


# The rows a segmented control's buttons sit on, and each label that is clipped
# or has a word broken over two lines.
_SEGMENT_LAYOUT = """(id) => {
  const buttons = [...document.querySelectorAll(`#${id} button`)];
  const broken = buttons.flatMap((button) => {
    const label = button.textContent;
    if (button.scrollWidth > button.clientWidth) return [`${label} is clipped`];
    const text = button.firstChild;
    return [...label.matchAll(/\\S+/g)].flatMap((word) => {
      const range = document.createRange();
      range.setStart(text, word.index);
      range.setEnd(text, word.index + word[0].length);
      return range.getClientRects().length > 1 ? [`${label} breaks ${word[0]}`] : [];
    });
  });
  const rows = new Set(buttons.map((button) => Math.round(button.getBoundingClientRect().top)));
  return { segments: buttons.length, rows: rows.size, broken };
}"""


def test_theme_segments_share_a_row_until_the_text_is_too_large() -> None:
    """Theme's three segments share one row on a phone with every word whole,
    and stack one per row at 320px with 200% text, where a row would clip a
    label. Motion's two segments keep the layout they had (#1341)."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 390, "height": 844}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page)
        for width, text, theme_rows, motion_rows in (
            (390, "", 1, 1),
            (320, "", 1, 1),
            (320, "200%", 3, 2),
        ):
            page.set_viewport_size({"width": width, "height": 844})
            page.goto("https://react-platform.invalid/settings?group=appearance")
            expect(page.get_by_role("group", name="Theme")).to_be_visible()
            set_root_text(page, text)
            where = f"at {width}px with {text or 'default'} text"
            assert page.evaluate(_SEGMENT_LAYOUT, "settings-theme") == {
                "segments": 3,
                "rows": theme_rows,
                "broken": [],
            }, f"Theme {where}"
            assert page.evaluate(_SEGMENT_LAYOUT, "settings-reduced_motion") == {
                "segments": 2,
                "rows": motion_rows,
                "broken": [],
            }, f"Motion {where}"
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


# Finish tray steps and actions that run past the editor holding them.
_PAST_THE_EDITOR = """() => {
  const editor = document.querySelector('.cm-policy-editor').getBoundingClientRect();
  return [...document.querySelectorAll('.cm-finish-tray :is(button, ol > li)')]
    .filter((node) => node.getClientRects().length)
    .flatMap((node) => {
      const box = node.getBoundingClientRect();
      return box.left < editor.left - 1 || box.right > editor.right + 1
        ? [`"${node.textContent.trim()}" spans ${Math.round(box.left)}..${Math.round(box.right)}`
          + ` past the editor's ${Math.round(editor.left)}..${Math.round(editor.right)}`]
        : [];
    });
}"""


def _enlarged_cohort(
    stack: ExitStack, width: int, height: int, *, writes_off_handoff: bool = False
) -> Page:
    """A page over the cohort with root font-size 200% and the stream held live."""
    playwright = stack.enter_context(sync_playwright())
    browser = playwright.chromium.launch(headless=True)
    stack.callback(browser.close)
    page = browser.new_page(viewport={"width": width, "height": height}, locale="en-US")
    page.add_init_script(_LIVE_UPDATE_STREAM)
    _serve_cohort(
        page,
        stylesheet=lambda: "html { font-size: 200% !important; }",
        writes_off_handoff=writes_off_handoff,
    )
    return page


def test_write_permission_panel_fits_a_phone_at_200_percent_text() -> None:
    """With root font-size 200%, the writes-off card and the write-permission
    panel it opens keep their heading, text and controls inside themselves and
    the phone's viewport, and nothing scrolls sideways (#1490)."""

    def writes_off(route: Route) -> None:
        payload = cast("dict[str, Any]", rich_payload(route.request.url))
        payload["waiting"]["applying"] = 0
        route.fulfill(content_type="application/json", body=json.dumps(payload))

    with ExitStack() as stack:
        page = _enlarged_cohort(stack, 390, 844, writes_off_handoff=True)
        page.route("**/api/v1/activity?*", writes_off)
        failures = []
        page.goto("https://react-platform.invalid/activity")
        entry = page.locator(".activity-write-summary").get_by_role(
            "button", name="Review write permissions"
        )
        for surface in (".activity-write-summary", "#activity-consent"):
            if surface == "#activity-consent":
                page.set_viewport_size({"width": 390, "height": 844})
                entry.click()
                page.get_by_role(
                    "heading", name="Write permissions", exact=True
                ).wait_for()
            else:
                entry.wait_for()
            for width in (390, 375, 320):
                page.set_viewport_size({"width": width, "height": 844})
                page.evaluate(_TWO_FRAMES)
                where = f"{surface} at {width}px"
                failures += [
                    f"{where}: {failure}"
                    for failure in page.evaluate(
                        _ESCAPED_CONTROLS,
                        f"{surface} :is(h2, p, label, li, button, strong)",
                    )
                ]
                past = page.evaluate(_CONTENT_OVERFLOW, surface)
                if past > 0:
                    failures.append(f"{where}: content runs {past}px past it")
                sideways = page.evaluate(
                    "() => document.documentElement.scrollWidth - innerWidth"
                )
                if sideways > 0:
                    failures.append(f"{where}: the page scrolls {sideways}px sideways")
        assert failures == [], "\n".join(failures)


# Each write plan field card's content past the card's inner right edge.
_PAST_THE_FIELD_CARD = """() => [...document.querySelectorAll('.write-plan-field')].flatMap(field => {
  const card = field.closest('li');
  const style = getComputedStyle(card);
  const right = card.getBoundingClientRect().right - parseFloat(style.borderRightWidth) -
    parseFloat(style.paddingRight);
  const found = card.scrollWidth > card.clientWidth
    ? [`${card.firstElementChild.textContent.trim()} scrolls ${card.scrollWidth - card.clientWidth}px`] : [];
  for (const node of card.querySelectorAll('*')) {
    const box = node.getBoundingClientRect();
    if (box.width && box.right > right + 0.5)
      found.push(`"${node.textContent.trim().slice(0, 30)}" runs ${Math.round(box.right - right)}px past its card`);
  }
  return found;
})"""


def _open_write_permissions(page: Page) -> None:
    page.goto("https://react-platform.invalid/activity")
    page.get_by_role("button", name="Review write permissions").first.click()
    page.get_by_role("heading", name="Write permissions", exact=True).wait_for()
    page.get_by_text("Backup checked.", exact=True).wait_for()
    controls = page.get_by_role("button", name=re.compile("^View fields for "))
    for _ in range(controls.count()):
        controls.first.click()
    page.locator(".write-plan-field").first.wait_for()
    page.evaluate(_TWO_FRAMES)


def test_write_plan_values_line_up_down_the_list() -> None:
    """At 1280px every listed change's New value starts at one left edge, so
    rows of different lengths read as two columns (#1336)."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1280, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page)
        _open_write_permissions(page)
        rows = page.locator(".write-plan-rows > li")
        lengths = rows.evaluate_all("rows => rows.map(row => row.textContent.length)")
        lefts = rows.evaluate_all(
            "rows => rows.map(row => row.querySelector('.write-plan-values > div:last-child')"
            ".getBoundingClientRect().left)"
        )
        assert len(set(lengths)) > 1, lengths
        assert max(lefts) - min(lefts) < 0.5, lefts


def test_write_plan_groups_stay_in_their_cards_at_320px_and_200_percent_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In a plan past the file limit, each group's count and Show cue move to
    their own line and wrap inside the field card at 320px with 200% text (#1336)."""
    monkeypatch.setattr(
        fidelity_cohort,
        "_COHORT_WRITE_PLAN",
        fidelity_cohort.COHORT_WRITE_PLANS["over_limit"],
    )
    with ExitStack() as stack:
        page = _enlarged_cohort(stack, 320, 844)
        _open_write_permissions(page)
        expect(page.get_by_text("23,570 changes")).to_be_visible()
        failures = page.evaluate(_PAST_THE_FIELD_CARD)
        sideways = page.evaluate(
            "() => document.documentElement.scrollWidth - innerWidth"
        )
        if sideways > 0:
            failures.append(f"the page scrolls {sideways}px sideways")
        assert failures == [], "\n".join(failures)


def test_policy_preview_actions_stay_inside_the_editor_at_200_percent_text() -> None:
    """With root font-size 200%, the Policy finish tray's preview-stage steps
    and actions stay inside the editor at 1440, 1200, 1024 and 375px (#1490).
    While it validates, the tray grows past a third of the window and scrolls
    with the page, and the focused command stays in view (#1503)."""
    held: list[Route] = []
    with ExitStack() as stack:
        page = _enlarged_cohort(stack, 1440, 900)
        page.route(
            "**/api/v1/metadata-policy/validate", lambda route: held.append(route)
        )
        failures = []
        for width, height in ((1440, 900), (1200, 900), (1024, 768), (375, 812)):
            page.set_viewport_size({"width": width, "height": height})
            page.goto("https://react-platform.invalid/policy?section=identity")
            page.get_by_role("region", name="Title and subtitle").get_by_role(
                "button", name="Ignore"
            ).click()
            page.get_by_role("button", name="Validate and preview").click()
            page.get_by_role("button", name="Validating…").wait_for()
            page.evaluate(_TWO_FRAMES)
            focus = page.evaluate(
                "() => { const box = document.activeElement.getBoundingClientRect();"
                " return [document.activeElement.textContent.trim(), box.top, box.bottom]; }"
            )
            if focus[1] < 0 or focus[2] > height + 0.5:
                failures.append(f"validating at {width}px: {focus} is off screen")
            held.pop().fallback()
            page.get_by_role("button", name="Review activation").wait_for()
            page.evaluate(_TWO_FRAMES)
            failures += [
                f"preview tray at {width}px: {failure}"
                for failure in page.evaluate(_PAST_THE_EDITOR)
                + page.evaluate(_ESCAPED_CONTROLS, ".cm-finish-tray button")
            ]
        assert failures == [], "\n".join(failures)


def test_policy_tray_beside_the_rail_keeps_its_actions_inside_the_editor() -> None:
    """The tray sits under the chapters only, beside the index, so it takes
    each arrangement by the width it gets: at 100% and 150% text, from just
    over 1024px to 1440px, its steps and actions in preview and activation
    stay inside the editor, each action can be pressed, and the index holds all
    it has at the top of the page (#1960)."""
    styles = {"100%": "", "150%": "html { font-size: 150% !important; }"}
    text = "100%"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page, stylesheet=lambda: styles[text])
        failures = []
        for text in styles:
            for width, height in (
                (1025, 768),
                (1100, 800),
                (1200, 800),
                (1280, 800),
                (1440, 900),
            ):
                where = f"{text} text at {width}x{height}"
                page.set_viewport_size({"width": width, "height": height})
                page.goto("https://react-platform.invalid/policy?section=identity")
                rail = page.locator(".cm-policy-sidebar").evaluate(
                    "node => [node.clientHeight, node.scrollHeight,"
                    " innerHeight - node.getBoundingClientRect().top]"
                )
                if rail[0] < min(rail[1], rail[2]) - 1:
                    failures.append(f"{where}: the index shows {rail[0]} of {rail[1]}")
                page.get_by_role("region", name="Title and subtitle").get_by_role(
                    "button", name="Ignore"
                ).click()
                page.get_by_role("button", name="Validate and preview").click()
                review = page.get_by_role("button", name="Review activation")
                review.wait_for()
                page.evaluate(_TWO_FRAMES)
                failures += [
                    f"{where}, preview: {failure}"
                    for failure in page.evaluate(_PAST_THE_EDITOR)
                    + page.evaluate(_ESCAPED_CONTROLS, ".cm-finish-tray button")
                ]
                review.click(timeout=5000)
                page.get_by_role("button", name="Activate policy").wait_for()
                page.evaluate(_TWO_FRAMES)
                failures += [
                    f"{where}, activation: {failure}"
                    for failure in page.evaluate(_PAST_THE_EDITOR)
                    + page.evaluate(_ESCAPED_CONTROLS, ".cm-finish-tray button")
                ]
                discard = page.get_by_role("button", name="Discard changes")
                discard.click()
                expect(page.get_by_role("button", name="Keep editing")).to_be_focused()
                failures += [
                    f"{where}, discard: {failure}"
                    for failure in page.evaluate(_PAST_THE_EDITOR)
                    + page.evaluate(_ESCAPED_CONTROLS, ".cm-finish-tray button")
                ]
                discard.click()
                expect(page.locator("#policy-identity")).to_be_focused()
                expect(
                    page.get_by_role("button", name="Activate policy")
                ).to_have_count(0)
        assert failures == [], "\n".join(failures)


# Policy › Curation's geometry (#2015): where each control and Save start,
# the right edge of every row, each settings row's name against its control's
# first line, the type of headings and explaining text, Save's look, and
# whether any control is under the floating draft bar.
_CURATION_LAYOUT = """() => {
  const list = document.querySelector('#policy-curation .cm-policy-field-list');
  const rows = [...list.querySelectorAll(':scope > :is(.cm-policy-field, .cm-policy-settings)')];
  const box = (node) => node.getBoundingClientRect();
  const round = (value) => Math.round(value);
  const font = (node) => { const s = getComputedStyle(node); return [s.fontFamily, s.fontSize, s.fontWeight].join(' '); };
  const asin = rows.find((row) => row.getAttribute('aria-label') === 'ASIN');
  const sections = rows.filter((row) => row.matches('.cm-policy-settings'));
  const controls = [...list.querySelectorAll(
    '.cm-segmented, .cm-dropdown-trigger, .cm-policy-settings-value, .cm-policy-settings-footer > button')];
  // The middle of a node's first line of text, so a wrapped name or a taller
  // control (enlarged text) is compared by its first line.
  const lineMiddle = (node) => {
    const range = document.createRange();
    range.selectNodeContents(node);
    const line = [...range.getClientRects()].find((rect) => rect.height > 0);
    return line.top + line.height / 2;
  };
  const firstLine = (label, control) => {
    const target = control.matches('.cm-segmented') ? control.querySelector('button') : control;
    // A row too narrow for both stacks its name above its control.
    const beside = box(label).right <= box(target).left;
    return [label.textContent, beside ? round(lineMiddle(label) - lineMiddle(target)) : 0];
  };
  // Book matching's heading names its only control, so it is that control's label.
  const named = (section) => [
    ...[...section.querySelectorAll('.settings-field-row')].map((row) => [
      row.querySelector('.settings-field-title strong'), row.querySelector('.settings-field-control > :first-child')]),
    ...[...section.querySelectorAll('.cm-policy-settings-control > .cm-segmented')].map((control) => [
      section.querySelector('h3'), control])];
  return {
    lefts: [...new Set(controls.map((node) => round(box(node).left)))].sort((a, b) => a - b),
    settingLeft: round(box(asin.querySelector('.cm-segmented')).left),
    rights: [...new Set(rows.map((row) => round(box(row).right)))],
    offsets: sections.flatMap((section) => named(section).map(([label, control]) => firstLine(label, control))),
    headings: [...new Set([font(asin.querySelector('header strong')),
      ...sections.map((section) => font(section.querySelector('h3')))])],
    text: [...new Set([getComputedStyle(asin.querySelector('header p')).fontSize,
      ...sections.flatMap((section) => [...section.querySelectorAll('p')]
        .filter((node) => node.textContent.trim())
        .map((node) => getComputedStyle(node).fontSize))])],
    saves: sections.map((section) => {
      const save = section.querySelector('.cm-policy-settings-footer > button');
      const inside = box(save).bottom <= box(section).bottom && box(save).top >= box(section).top;
      return [save.textContent, inside, getComputedStyle(save).backgroundColor];
    }),
    accent: getComputedStyle(document.querySelector('.cm-segmented button[aria-pressed="true"]')).backgroundColor,
  };
}"""

_UNDER_THE_DRAFT_BAR = """() => {
  const tray = document.querySelector('.cm-finish-tray');
  if (getComputedStyle(tray).position !== 'sticky') return {sticky: false, hidden: [], end: 0};
  const hidden = [];
  for (const node of document.querySelectorAll('#policy-curation :is(button, a, summary)')) {
    if (node.offsetParent === null || node.disabled) continue;
    node.focus();
    if (document.activeElement !== node) continue;
    const control = node.getBoundingClientRect();
    const bar = tray.getBoundingClientRect();
    if (control.bottom > bar.top + 0.5 && control.top < bar.bottom) hidden.push(node.textContent.trim());
  }
  window.scrollTo(0, document.scrollingElement.scrollHeight);
  const rows = document.querySelectorAll(
    '#policy-curation .cm-policy-field-list > :is(.cm-policy-field, .cm-policy-settings)');
  const last = rows[rows.length - 1].getBoundingClientRect();
  return {sticky: true, hidden, end: Math.round(tray.getBoundingClientRect().top - last.bottom)};
}"""


_TASTE_LINK_HEIGHT = """() => {
  const link = document.querySelector('a.cm-policy-settings-value');
  return [link.getBoundingClientRect().height, parseFloat(getComputedStyle(link).minHeight)];
}"""


def test_policy_curation_sections_share_the_field_grid() -> None:
    """Current covers, Description advice and Book matching sit on the policy
    field grid: every control and Save start at the Setting column (or the
    Option column's dropdowns), every row ends at one right edge, each row's
    name (and Book matching's heading) is level with its control's first
    line, also with enlarged text, one heading style and one explaining size
    serve every section and ASIN, Save sits inside its section and fills in
    only once there is something to save, and no control is left under the
    floating draft bar. On a phone everything starts at one edge (#2015)."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page)
        failures: list[str] = []
        for scheme in ("light", "dark"):
            page.emulate_media(color_scheme=scheme)
            for width, height in (
                (1440, 900),
                (1280, 800),
                (1024, 768),
                (700, 800),
                (390, 844),
            ):
                where = f"{scheme} at {width}x{height}"
                page.set_viewport_size({"width": width, "height": height})
                page.goto("https://react-platform.invalid/policy?section=curation")
                region = page.get_by_role("region", name="Book matching")
                region.get_by_role("button", name="Save book matching").wait_for()
                page.evaluate(_TWO_FRAMES)
                found = page.evaluate(_CURATION_LAYOUT)
                phone = width < 761
                lefts = found["lefts"]
                if (
                    (len(lefts) != 1)
                    if phone
                    else (lefts[0] != found["settingLeft"] or len(lefts) != 2)
                ):
                    failures.append(f"{where}: controls start at {lefts}")
                if len(found["rights"]) != 1:
                    failures.append(f"{where}: rows end at {found['rights']}")
                if not phone:
                    failures += [
                        f"{where}: {name} is {offset}px off its control's first line"
                        for name, offset in found["offsets"]
                        if abs(offset) > 2
                    ]
                if len(found["headings"]) != 1 or len(found["text"]) != 1:
                    failures.append(
                        f"{where}: type {found['headings']} {found['text']}"
                    )
                for name, inside, background in found["saves"]:
                    if not inside or background == found["accent"]:
                        failures.append(
                            f"{where}: {name} {inside} {background} at rest"
                        )
                # A change fills its section's Save in, and only that one.
                region.get_by_role("button", name="Same title and every author").click()
                changed = page.evaluate(_CURATION_LAYOUT)["saves"]
                filled = [
                    name
                    for name, _, background in changed
                    if background == found["accent"]
                ]
                if filled != ["Save book matching"]:
                    failures.append(f"{where}: filled after a change {filled}")
                bar = page.evaluate(_UNDER_THE_DRAFT_BAR)
                if bar["hidden"] or bar["end"] < 0:
                    failures.append(f"{where}: under the draft bar {bar}")
                # Switching by taste's one-line link keeps the height of a
                # segmented track, also in Safari's engine (#2591).
                link, least = page.evaluate(_TASTE_LINK_HEIGHT)
                if abs(link - least) > 1:
                    failures.append(f"{where}: taste link {link}px, not {least}px")
        # Enlarged text makes segments taller and wraps long names; first
        # lines stay level wherever a name sits beside its control.
        page.set_viewport_size({"width": 1440, "height": 900})
        for size in ("150%", "200%"):
            page.goto("https://react-platform.invalid/policy?section=curation")
            page.get_by_role("button", name="Save book matching").wait_for()
            page.evaluate(f"document.documentElement.style.fontSize = '{size}'")
            page.evaluate(_TWO_FRAMES)
            failures += [
                f"text at {size}: {name} is {offset}px off its control's first line"
                for name, offset in page.evaluate(_CURATION_LAYOUT)["offsets"]
                if abs(offset) > 2
            ]
        assert failures == [], "\n".join(failures)


def test_activity_paging_keeps_the_focused_control_in_view() -> None:
    """Moving to the next Activity page or changing the page size from the
    keyboard keeps the control that has focus in view, clear of the masthead,
    once the new page's rows have rendered, on wide and short windows and
    phones (#1490)."""

    def three_pages(route: Route) -> None:
        payload = cast("dict[str, Any]", rich_payload(route.request.url))
        ledger = payload["ledger"]
        ledger |= {"page_count": 3, "total": 3 * ledger["page_size"]}
        # A full page, so a larger page size renders more rows.
        events = payload["events"]
        payload["events"] = (
            events
            + [
                {
                    **event,
                    "event_id": f"{event['event_id']}-{copy}",
                    "change_id": f"{event['change_id']}-{copy}",
                }
                for copy in range(ledger["page_size"])
                for event in events
                if not event["check_group"]
            ]
        )[: ledger["page_size"]]
        route.fulfill(content_type="application/json", body=json.dumps(payload))

    in_view = """node => {
      const box = node.getBoundingClientRect();
      const masthead = document.querySelector('.masthead').getBoundingClientRect();
      return box.top >= Math.max(0, masthead.bottom) - 1 && box.bottom <= innerHeight + 1;
    }"""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 1440, "height": 900}, locale="en-US")
        page.add_init_script(_LIVE_UPDATE_STREAM)
        _serve_cohort(page)
        page.route("**/api/v1/activity?*", three_pages)
        failures = []
        for width, height in ((1440, 900), (1440, 600), (390, 844), (320, 640)):
            where = f"{width}x{height}"
            page.set_viewport_size({"width": width, "height": height})
            page.goto(
                "https://react-platform.invalid/activity"
                "?eventType=all&rangeDays=30&page=1&pageSize=25"
            )
            following = page.get_by_role("button", name="Next", exact=True)
            following.scroll_into_view_if_needed()
            following.focus()
            page.keyboard.press("Enter")
            page.wait_for_url(re.compile(r"[?&]page=2(&|$)"))
            expect(following).to_be_focused()
            page.wait_for_timeout(300)
            if not following.evaluate(in_view):
                failures.append(f"{where}: Next is out of view")
            size = page.get_by_role("combobox", name="Events per activity page")
            size.scroll_into_view_if_needed()
            size.focus()
            page.keyboard.press("Enter")
            page.get_by_role("option", name="50 per page").focus()
            page.keyboard.press("Enter")
            page.wait_for_url(re.compile(r"[?&]pageSize=50(&|$)"))
            expect(page.locator(".cm-activity-event-group article")).to_have_count(48)
            expect(size).to_be_focused()
            page.wait_for_timeout(300)
            if not size.evaluate(in_view):
                failures.append(f"{where}: the page size is out of view")
        assert failures == [], "\n".join(failures)


# Layout shifts, and where the first works row stands when it first paints.
_FIRST_ROW_AND_SHIFTS = """(() => {
  window.__shifts = [];
  new PerformanceObserver(list => {
    for (const entry of list.getEntries())
      if (!entry.hadRecentInput) window.__shifts.push([entry.startTime, entry.value]);
  }).observe({type: 'layout-shift', buffered: true});
  const look = () => {
    const row = document.querySelector('.library-work-row');
    if (row && row.getBoundingClientRect().height) {
      window.__firstRow = {at: performance.now(), top: row.getBoundingClientRect().top + scrollY};
      return;
    }
    requestAnimationFrame(look);
  };
  requestAnimationFrame(look);
})()"""


# Writes enabled for a consented destination: the handoff names its library as
# Settings does, so it also waits on the settings read.
_CONSENTED_HANDOFF = {
    **_WRITES_OFF_CONSENT,
    "capabilities": [
        {
            "connection": "primary",
            "library": "Household ebooks",
            "state": "allowed",
            "destinations": [
                {
                    "destination": "title",
                    "state": "allowed",
                    "consented": True,
                    "prepared": 2,
                }
            ],
        }
    ],
    "waiting": {
        "applying": 0,
        "awaiting_permission": 0,
        "awaiting_preparation": 0,
        "held_for_recovery": 0,
        "retrying": 0,
        "scheduled": 2,
    },
}


def test_library_handoff_arrives_with_the_works() -> None:
    """With the handoff's consent read held for 1.5s, and, while writes are
    enabled, the settings read that names its library held 1s longer, the works
    appear with the handoff above them, so from the moment the first row paints
    nothing moves it (#1291)."""
    held: list[Route] = []
    held_settings: list[Route] = []
    for consent, width in (
        (_WRITES_OFF_CONSENT, 1440),
        (_WRITES_OFF_CONSENT, 390),
        (_CONSENTED_HANDOFF, 1440),
        (_CONSENTED_HANDOFF, 390),
    ):
        held.clear()
        held_settings.clear()
        hold_settings = consent is _CONSENTED_HANDOFF
        where = ("enabled" if hold_settings else "off", width)
        with ExitStack() as stack:
            playwright = stack.enter_context(sync_playwright())
            browser = playwright.chromium.launch(headless=True)
            stack.callback(browser.close)
            page = browser.new_page(
                viewport={"width": width, "height": 900}, locale="en-US"
            )
            page.add_init_script(_LIVE_UPDATE_STREAM)
            page.add_init_script(_FIRST_ROW_AND_SHIFTS)
            _serve_cohort(page, writes_off_handoff=True)
            page.route(
                "**/api/v1/activity/consent-state", lambda route: held.append(route)
            )
            if hold_settings:
                page.route(
                    "**/api/v1/settings", lambda route: held_settings.append(route)
                )
            page.goto("https://react-platform.invalid/library?lens=all")
            page.wait_for_timeout(1_500)
            assert held, "the consent read was never made"
            for route in held:
                route.fulfill(content_type="application/json", body=json.dumps(consent))
            if hold_settings:
                page.wait_for_timeout(1_000)
                assert held_settings, "the settings read was never made"
                page.unroute("**/api/v1/settings")
                for route in held_settings:
                    route.fallback()
            heading = page.locator(".cm-library-handoff h2")
            expect(heading).to_be_visible()
            if hold_settings:
                expect(heading).to_contain_text("Writes are on")
            expect(page.locator(".library-work-row").first).to_be_visible()
            page.wait_for_timeout(2_000)
            first = page.evaluate("() => window.__firstRow")
            now = page.evaluate(
                "() => document.querySelector('.library-work-row')"
                ".getBoundingClientRect().top + scrollY"
            )
            moved = sum(
                value
                for start, value in page.evaluate("() => window.__shifts")
                if start >= first["at"] - 1
            )
            assert abs(now - first["top"]) <= 1, (where, first, now)
            assert moved == 0, (where, moved)


def test_library_progress_card_and_run_box_line_keep_their_places() -> None:
    """Status and the Library progress card precede Events at all widths.
    A finished run's line sits in its box beside its button, never in it,
    and no width scrolls sideways (#1335)."""

    def progress(page: Page, state: str) -> None:
        def fulfill(route: Route) -> None:
            if state == "loading":
                return
            if state == "failed":
                route.fulfill(
                    status=503,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "error": {"code": "unavailable"},
                            "schema_version": "review-error-v1",
                        }
                    ),
                )
                return
            route.fulfill(
                content_type="application/json",
                body=json.dumps(LIBRARY_PROGRESS_STATES[state]),
            )

        page.route("**/api/v1/library/progress", fulfill)

    def no_sideways_scroll(page: Page, width: int) -> None:
        assert page.evaluate(
            "() => document.documentElement.scrollWidth"
            " <= document.documentElement.clientWidth"
        ), width

    activity = (
        "https://react-platform.invalid/activity"
        "?eventType=all&rangeDays=30&page=1&pageSize=25"
    )
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        for width in (320, 390, 1280):
            page = browser.new_page(
                viewport={"width": width, "height": 844}, locale="en-US"
            )
            _serve_cohort(page)
            progress(page, "two_libraries")
            page.goto(activity + "#activity-library-progress")
            card = page.get_by_role("region", name="Library progress")
            expect(card).to_contain_text("1,840 of 2,026 works settled")
            ledger = page.locator(".cm-activity-ledger")
            # Both lists are shown in full at every width.
            expect(card.locator("details")).to_have_count(0)
            expect(card.get_by_role("heading", name="By library")).to_be_visible()
            expect(
                card.get_by_role("heading", name="Fields that need you")
            ).to_be_visible()
            expect(card.get_by_role("listitem")).to_have_count(6)
            mine = card.bounding_box()
            status = page.locator(".cm-activity-status").bounding_box()
            assert mine is not None and status is not None
            assert mine["y"] >= status["y"] + status["height"] - 1, (width, mine)
            expect(ledger).to_have_count(0)
            page.get_by_role("button", name="Events", exact=True).click()
            expect(ledger).to_be_visible()
            expect(card).to_have_count(0)
            page.get_by_role("button", name="Progress", exact=True).click()
            expect(card).to_be_visible()
            _fits_its_container(page, ".activity-library-progress", width)
            no_sideways_scroll(page, width)
            page.close()

            # One library, a read still counting and a failed read all fit.
            for state, words in (
                ("one_library", "184 of 184 works settled"),
                ("loading", "Counting works…"),
                ("failed", "Library progress could not be loaded."),
            ):
                page = browser.new_page(
                    viewport={"width": width, "height": 844}, locale="en-US"
                )
                _serve_cohort(page)
                progress(page, state)
                page.goto(activity + "#activity-library-progress")
                card = page.get_by_role("region", name="Library progress")
                expect(card).to_contain_text(words)
                _fits_its_container(page, ".activity-library-progress", width)
                no_sideways_scroll(page, width)
                page.close()

            page = browser.new_page(
                viewport={"width": width, "height": 844}, locale="en-US"
            )
            _serve_cohort(page)
            page.route(
                "**/api/v1/review-preparation",
                lambda route: route.fulfill(
                    content_type="application/json",
                    body=json.dumps(
                        finished_preparation("completed_with_failures", failed=3)
                    ),
                ),
            )
            page.goto("https://react-platform.invalid/library?lens=all")
            line = page.locator(".preparation-summary-progress")
            expect(line).to_contain_text("works settled")
            assert (
                page.locator(
                    ".preparation-summary .preparation-summary-progress"
                ).count()
                == 0
            )
            expect(
                page.get_by_role("button", name=re.compile("^Preparation completed"))
            ).to_be_visible()
            # Open in Activity sits on its own line, below the counts.
            counts_box = line.locator(".library-progress-line").bounding_box()
            onward = line.get_by_role("link", name="Open in Activity").bounding_box()
            assert counts_box is not None and onward is not None
            assert onward["y"] >= counts_box["y"] + counts_box["height"] - 1, (
                width,
                onward,
            )
            _fits_its_container(page, ".preparation-summary-box", width)
            no_sideways_scroll(page, width)
            page.close()


# The element's box grown by `pad` px (the global focus ring: 3 px wide, 3 px
# out) against every ancestor up to `stop` whose overflow clips: the ancestors
# that would cut the ring, by class.
_RING_CLIPPERS = """
([selector, stop, pad]) => {
  const element = document.querySelector(selector);
  const ring = element.getBoundingClientRect();
  const clippers = [];
  for (let node = element.parentElement; node; node = node.parentElement) {
    const style = getComputedStyle(node);
    if (style.overflowX !== 'visible' || style.overflowY !== 'visible') {
      const box = node.getBoundingClientRect();
      const left = box.left + node.clientLeft;
      const top = box.top + node.clientTop;
      if (
        ring.left - pad < left - 0.5 || ring.top - pad < top - 0.5
        || ring.right + pad > left + node.clientWidth + 0.5
        || ring.bottom + pad > top + node.clientHeight + 0.5
      ) clippers.push(node.className || node.tagName);
    }
    if (node.matches(stop)) break;
  }
  return clippers;
}
"""

# Each line box of the run's line, against the frame's inside edges: how far
# the furthest piece of text sticks out, in px (0 or less when all is inside).
_LINE_OUTSIDE_FRAME = """
() => {
  const frame = document.querySelector('.preparation-summary-box');
  const line = frame.querySelector('.preparation-summary-progress');
  const box = frame.getBoundingClientRect();
  const left = box.left + frame.clientLeft;
  const right = left + frame.clientWidth;
  const range = document.createRange();
  range.selectNodeContents(line);
  let worst = -Infinity;
  for (const rect of range.getClientRects()) {
    if (rect.width === 0) continue;
    worst = Math.max(worst, left - rect.left, rect.right - right);
  }
  return worst;
}
"""


def _serve_run_box(page: Page, progress: Callable[[Route], None]) -> None:
    """The cohort with a cleanly finished run in Library's box (#1335)."""
    _serve_cohort(page)
    page.route(
        "**/api/v1/review-preparation",
        lambda route: route.fulfill(
            content_type="application/json",
            body=json.dumps(finished_preparation("completed_clean")),
        ),
    )
    page.route("**/api/v1/library/progress", progress)


def _progress_route(state: str) -> Callable[[Route], None]:
    def fulfill(route: Route) -> None:
        route.fulfill(
            content_type="application/json",
            body=json.dumps(LIBRARY_PROGRESS_STATES[state]),
        )

    return fulfill


def test_library_progress_run_box_never_cuts_a_focus_ring() -> None:
    """A finished run's frame never cuts the global focus ring, of the run's
    button or of the line while Try again reads (#1335)."""

    def tab_to(page: Page, locator: Any) -> None:
        for _ in range(60):
            page.keyboard.press("Tab")
            if locator.evaluate("node => node === document.activeElement"):
                return
        raise AssertionError("the keyboard never reached it")

    def failing_then_held(reads: list[Route]) -> Callable[[Route], None]:
        # The first read refuses; every later one waits, so the line holds
        # its place while the counts read again.
        def fulfill(route: Route) -> None:
            reads.append(route)
            if len(reads) == 1:
                route.fulfill(
                    status=503,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "error": {"code": "unavailable"},
                            "schema_version": "review-error-v1",
                        }
                    ),
                )

        return fulfill

    library = "https://react-platform.invalid/library?lens=all"
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        for width in (320, 1280):
            page = browser.new_page(
                viewport={"width": width, "height": 844}, locale="en-US"
            )
            _serve_run_box(page, _progress_route("two_libraries"))
            page.goto(library)
            expect(page.locator(".preparation-summary-progress")).to_contain_text(
                "works settled"
            )
            button = page.get_by_role(
                "button", name=re.compile("^Preparation complete")
            )
            tab_to(page, button)
            assert button.evaluate("node => node.matches(':focus-visible')")
            clippers = page.evaluate(
                _RING_CLIPPERS, [".preparation-summary", ".library-works", 6]
            )
            assert clippers == [], (width, "run's button", clippers)
            page.close()

            # Try again holds focus on the line while the counts read again.
            page = browser.new_page(
                viewport={"width": width, "height": 844}, locale="en-US"
            )
            # With the stream down the page polls preparation, and a polled
            # snapshot reads Library's counts again in the background (#2328).
            # A live stream leaves Try again's read the only one after the
            # refusal, so nothing replaces the button while the keyboard
            # reaches it.
            page.add_init_script(_LIVE_UPDATE_STREAM)
            reads: list[Route] = []
            _serve_run_box(page, failing_then_held(reads))
            page.goto(library)
            retry = page.get_by_role("button", name="Try again")
            expect(retry).to_be_visible()
            tab_to(page, retry)
            assert len(reads) == 1
            # Try again focuses the line before it asks, so the press waits
            # for its read before anything counts them.
            with page.expect_request("**/api/v1/library/progress"):
                page.keyboard.press("Enter")
            line = page.locator(".preparation-summary-progress")
            expect(line).to_be_focused()
            assert line.evaluate("node => node.matches(':focus-visible')")
            clippers = page.evaluate(
                _RING_CLIPPERS, [".preparation-summary-progress", ".library-works", 6]
            )
            assert clippers == [], (width, "line", clippers)
            assert len(reads) == 2
            page.close()


def test_library_progress_largest_counts_wrap_inside_the_run_box() -> None:
    """At 320 px with 200% text the largest counts wrap inside a finished
    run's frame, and the page does not scroll sideways (#1335)."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        page = browser.new_page(viewport={"width": 320, "height": 844}, locale="en-US")
        _serve_run_box(page, _progress_route("largest_counts"))
        page.goto("https://react-platform.invalid/library?lens=all")
        expect(page.locator(".preparation-summary-progress")).to_contain_text(
            "of 1,000,000 works settled"
        )
        set_root_text(page, "200%")
        outside = page.evaluate(_LINE_OUTSIDE_FRAME)
        assert outside <= 0, f"the line sticks out of its frame by {outside}px"
        assert page.evaluate(
            "() => document.documentElement.scrollWidth"
            " <= document.documentElement.clientWidth"
        )
        page.close()


# The focus ring a focused control draws (its outline width plus offset past its
# border box), and the sides of it that an ancestor which clips its overflow
# cuts off. Read while the control has keyboard focus.
_RING_CUT = """node => {
  const own = getComputedStyle(node)
  const ring = parseFloat(own.outlineWidth) + parseFloat(own.outlineOffset)
  const box = node.getBoundingClientRect()
  const cut = new Set()
  for (let up = node.parentElement; up; up = up.parentElement) {
    const style = getComputedStyle(up)
    if (style.overflowX === 'visible' && style.overflowY === 'visible') continue
    const edge = up.getBoundingClientRect()
    const left = edge.left + up.clientLeft
    const top = edge.top + up.clientTop
    if (box.left - ring < left - 0.5) cut.add('left')
    if (box.right + ring > left + up.clientWidth + 0.5) cut.add('right')
    if (box.top - ring < top - 0.5) cut.add('top')
    if (box.bottom + ring > top + up.clientHeight + 0.5) cut.add('bottom')
  }
  return own.outlineStyle === 'none' ? ['no ring'] : [...cut]
}"""


def test_focus_rings_on_the_work_screen_are_never_cut_off() -> None:
    """A field tab, a value card and the controls at a phone's page edge show
    their whole focus ring. The tabs' strip scrolls sideways and clips above
    and below, the value panel clips its rounded corners, and on a phone the
    frameless workspace no longer clips at the page's edge."""
    with ExitStack() as stack:
        playwright = stack.enter_context(sync_playwright())
        browser = playwright.chromium.launch(headless=True)
        stack.callback(browser.close)
        for width, height, text in (
            (1440, 900, ""),
            (390, 844, ""),
            (320, 844, "html { font-size: 200% !important; }"),
        ):
            # Reduced motion, so the strip scrolls a focused tab in at once
            # rather than smoothly, and each ring is measured where it settles.
            page = browser.new_page(
                viewport={"width": width, "height": height},
                locale="en-US",
                reduced_motion="reduce",
            )
            _serve_cohort(page, stylesheet=partial(str, text))
            page.goto(
                "https://react-platform.invalid/library?lens=all&preview=case-1&field=title"
            )
            tabs = page.locator(".field-filmstrip button")
            expect(tabs.first).to_be_visible()
            # Tab along the strip from its first tab: each one the keyboard
            # reaches is scrolled fully into the strip, ring and all.
            page.keyboard.press("Shift")
            tabs.first.focus()
            for index in range(tabs.count()):
                if index:
                    page.keyboard.press("Tab")
                tab = tabs.nth(index)
                expect(tab).to_be_focused()
                assert tab.evaluate(_RING_CUT) == [], (width, tab.inner_text())
            choice = page.locator(".metadata-choice > .choice-select").first
            choice.focus()
            # The ring goes round the whole card, inside its edge, so it never
            # crosses the radio or the source line under the value.
            card = page.locator(".metadata-choice:has(> .choice-select:focus-visible)")
            expect(card).to_have_count(1)
            assert (
                choice.evaluate("node => getComputedStyle(node).outlineStyle") == "none"
            )
            assert card.evaluate(_RING_CUT) == [], width
            for name in ("Show more source values",) + (
                ("Back to works",) if width < 761 else ()
            ):
                control = page.get_by_role("button", name=name, exact=True)
                control.focus()
                assert control.evaluate(_RING_CUT) == [], (width, name)
            page.close()


@pytest.mark.parametrize("width", [320, 390])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_mobile_library_picker_reaches_every_view_and_browser_back(
    width: int, scheme: str
) -> None:
    """The phone replaces all six segments with one labelled native picker."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": width, "height": 844})
            page.emulate_media(
                color_scheme=cast("Any", scheme), reduced_motion="reduce"
            )
            _serve_cohort(page, writes_off_handoff=True)
            page.goto("https://react-platform.invalid/library?lens=all")
            picker = page.get_by_role("combobox", name="Library view")
            expect(picker).to_have_value("works")
            expect(picker.locator("option")).to_have_text(
                ["Works", "Covers", "Duplicates", "Names", "Genres", "File health"]
            )
            expect(page.get_by_role("group", name="Library views")).to_be_hidden()
            for view in (
                "covers",
                "duplicates",
                "names",
                "genres",
                "file_health",
                "works",
            ):
                picker.focus()
                expect(picker).to_be_focused()
                picker.select_option(view)
                expect(picker).to_have_value(view)
                expect(page.locator("main [data-route-focus]")).to_be_focused()
                assert page.evaluate("document.documentElement.scrollWidth") <= width
                box = picker.bounding_box()
                assert box and box["height"] >= 44
            page.go_back()
            expect(picker).to_have_value("file_health")
            # Enlarged type keeps the full label and the same reachable routes.
            set_root_text(page, "200%")
            picker.select_option("works")
            expect(picker).to_have_value("works")
            assert page.evaluate("document.documentElement.scrollWidth") <= width
            page.set_viewport_size({"width": 1440, "height": 900})
            expect(picker).to_be_hidden()
            segments = page.get_by_role("group", name="Library views")
            expect(segments).to_be_visible()
            expect(segments.get_by_role("button")).to_have_count(6)
        finally:
            browser.close()


@pytest.mark.parametrize("width", [320, 390])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_mobile_works_keeps_search_status_and_books_in_reach(
    width: int, scheme: str
) -> None:
    """Writes off and waiting retain their recovery links above visible books."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": width, "height": 720})
            page.emulate_media(
                color_scheme=cast("Any", scheme), reduced_motion="reduce"
            )
            page.add_init_script(_LIVE_UPDATE_STREAM)
            _serve_cohort(page, writes_off_handoff=True)
            page.goto("https://react-platform.invalid/library?lens=all")
            first = page.locator("button.library-work-row").first
            expect(first).to_be_visible()
            expect(page.get_by_role("searchbox")).to_be_visible()
            filters = page.get_by_role("combobox", name="Filter works")
            expect(filters).to_be_visible()
            search = page.get_by_role("searchbox")
            search_box = search.bounding_box()
            filter_box = filters.bounding_box()
            assert search_box and filter_box
            assert abs(search_box["y"] - filter_box["y"]) <= 1
            # Below 16px a phone zooms into a control it gives focus.
            for control in (search, filters):
                expect(control).to_have_css("font-size", "16px")
            expect(
                page.get_by_role("button", name=re.compile("^Attention"))
            ).to_be_visible()
            expect(
                page.get_by_role("link", name="Review write permissions")
            ).to_be_visible()
            expect(
                page.get_by_role("link", name="Review write activity")
            ).to_be_visible()
            page.evaluate("document.fonts.ready")
            handoff = page.locator(".cm-library-handoff.is-compact.is-off")
            explanation = handoff.locator("p")
            expect(explanation).to_contain_text("Preparation continues meanwhile.")
            expect(explanation).to_be_visible()
            expect(page.locator(".library-source-cue")).to_be_visible()
            permission = handoff.get_by_role("link", name="Review write permissions")
            activity = handoff.get_by_role("link", name="Review write activity")
            expect(permission).to_have_text("Write permissions", use_inner_text=True)
            expect(activity).to_have_text("Write activity", use_inner_text=True)
            permission_box = permission.bounding_box()
            activity_box = activity.bounding_box()
            explanation_box = explanation.bounding_box()
            assert permission_box and activity_box and explanation_box
            assert abs(permission_box["y"] - activity_box["y"]) <= 1
            assert min(permission_box["height"], activity_box["height"]) >= 44
            assert (
                0
                <= permission_box["y"]
                - (explanation_box["y"] + explanation_box["height"])
                <= 8
            )
            heading_box = page.locator("#library-works-title").bounding_box()
            works_box = page.locator(".library-works").bounding_box()
            assert heading_box and works_box
            assert 4 <= heading_box["x"] - works_box["x"] <= 8
            title = first.locator(".library-work-title").bounding_box()
            assert title and title["y"] + title["height"] <= 700
            assert page.evaluate("document.documentElement.scrollWidth") <= width
            first.click()
            expect(page.locator(".selected-work-header")).to_be_visible()
            expect(page.locator(".field-filmstrip")).to_be_visible()
            expect(page.locator(".direct-choice-grid")).to_be_visible()
            expect(page.get_by_role("button", name="Back to works")).to_be_visible()
            page.get_by_role("button", name="Back to works").click()
            expect(first).to_be_visible()
            expect(page.get_by_role("searchbox")).to_have_value("")
            toolbar_top = page.locator(".library-header").evaluate(
                "node => node.getBoundingClientRect().top + scrollY"
            )
            search.fill("Spoken stories")
            expect(page).to_have_url(re.compile(r"q=Spoken"))
            filters.select_option("needs_attention")
            expect(page).to_have_url(re.compile(r"lens=needs_attention"))
            expect(search).to_have_value("Spoken stories")
            search.fill("Current")
            expect(page).to_have_url(re.compile(r"q=Current"))
            expect(filters).to_have_value("needs_attention")
            expect(search).to_be_focused()
            assert (
                page.locator(".library-header").evaluate(
                    "node => node.getBoundingClientRect().top + scrollY"
                )
                == toolbar_top
            )
        finally:
            browser.close()
