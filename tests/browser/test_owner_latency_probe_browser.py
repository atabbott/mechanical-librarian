"""The live latency probe against the real composed app (#2341)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Route, expect, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from scripts import owner_latency_probe
from starlette.types import ASGIApp, Receive, Scope, Send

from mechanical_librarian.application.review_application import ReviewApplication
from mechanical_librarian.infrastructure.configuration import ReviewWebConfiguration
from mechanical_librarian.interfaces.web import app as web_app
from mechanical_librarian.interfaces.web.react_assets import ReactAssetLoader
from tests.support import owner_responsiveness

_SESSION = {
    ("POST", "/api/v1/session/login"),
    ("POST", "/api/v1/session/logout"),
}


def _opens_a_work_that_has_no_case(origin: str) -> None:
    """The fixture's last work has a report and no review case."""
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            probe = owner_latency_probe._Probe(browser, origin, "synthetic-owner")
            context = browser.new_context(service_workers="block")
            context.route("**/*", probe._guard)
            context.add_init_script(owner_latency_probe._TIMING)
            page = context.new_page()
            page.goto(origin + "/library?lens=all")
            probe._sign_in(page, "sign_in")
            page.locator("#library-query").fill("0119")
            row = page.locator("button.library-work-row")
            expect(row).to_have_count(1)
            probe._measure(page, "selected_detail", row.click)
            assert "work=" in page.url and "preview=" not in page.url
            assert probe.samples["selected_detail"][0] > 0
        finally:
            browser.close()


def _never_times_a_failed_evidence_read(origin: str) -> None:
    """A work with no case shows its header at once; when its evidence read
    fails, the probe records nothing for opening it."""

    failed: list[str] = []

    def failing(route: Route) -> None:
        failed.append(route.request.url)
        route.fulfill(status=500, body="{}", content_type="application/json")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        try:
            probe = owner_latency_probe._Probe(browser, origin, "synthetic-owner")
            context = browser.new_context(service_workers="block")
            context.route("**/*", probe._guard)
            # Routes added later are tried first, so this answers before the guard.
            context.route(
                lambda url: urlsplit(url).path == "/api/v1/library/report", failing
            )
            context.add_init_script(owner_latency_probe._TIMING)
            page = context.new_page()
            page.goto(origin + "/library?lens=all")
            probe._sign_in(page, "sign_in")
            page.set_default_timeout(3_000)
            page.locator("#library-query").fill("0119")
            row = page.locator("button.library-work-row")
            expect(row).to_have_count(1)
            with pytest.raises(PlaywrightTimeoutError):
                probe._measure(page, "selected_detail", row.click)
            expect(
                page.locator(".library-work-summary-reason[role=alert]")
            ).to_be_visible()
            assert "selected_detail" not in probe.samples, failed
        finally:
            browser.close()


def test_the_probe_measures_each_interaction_and_only_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        web_app,
        "ReactAssetLoader",
        lambda: ReactAssetLoader(Path(os.environ["ML_REACT_ASSET_DIR"])),
    )
    received: list[tuple[str, str]] = []
    compose = owner_responsiveness.create_review_app

    def recording(
        application: ReviewApplication, review: ReviewWebConfiguration
    ) -> ASGIApp:
        app: ASGIApp = compose(application, review)

        async def record(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] == "http":
                received.append((scope["method"], scope["path"]))
            await app(scope, receive, send)

        return record

    monkeypatch.setattr(owner_responsiveness, "create_review_app", recording)
    with owner_responsiveness.running_owner_fixture(tmp_path, 120, prepare=True) as (
        _,
        origin,
    ):
        report = owner_latency_probe.measure(
            origin, "synthetic-owner", cold=2, warm=1, search="Synthetic"
        )
        _opens_a_work_that_has_no_case(origin)
        _never_times_a_failed_evidence_read(origin)
        with pytest.raises(owner_latency_probe.ProbeRefused, match="sign_in_refused"):
            owner_latency_probe.measure(
                origin, "not-the-password", cold=1, warm=1, search="Synthetic"
            )

    interactions = report["interactions"]
    assert isinstance(interactions, dict)
    assert {name: value["n"] for name, value in interactions.items()} == {
        "cold_sign_in_page": 2,
        "cold_sign_in": 2,
        "cold_full_reload": 2,
    } | dict.fromkeys(
        (
            "warm_full_reload",
            "warm_sign_in",
            "negative_search",
            "clear_search",
            "search",
            "pagination",
            "selected_detail",
            "activity_navigation",
            "activity_negative",
            "activity_clear",
            "activity_filter",
            "activity_search",
            "activity_range",
            "activity_expansion",
            "policy_navigation",
            "settings_navigation",
            "library_navigation",
            "attention_status",
            "preparation_status",
        ),
        1,
    )
    # This library's history fits one page.
    assert report["not_measured"] == ["activity_deep"]
    assert all(
        0 < value["p50_ms"] <= value["p95_ms"] <= value["max_ms"]
        for value in interactions.values()
    )
    # What the install received, not what the probe says it sent.
    assert {request for request in received if request[0] != "GET"} == _SESSION
    printed = json.dumps(report)
    for private in ("Synthetic", "127.0.0.1", "books-", "synthetic-owner"):
        assert private not in printed
