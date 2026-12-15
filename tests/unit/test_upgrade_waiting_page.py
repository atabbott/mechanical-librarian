"""The upgrade waiting page's HTTP surface (#2163).

The app serves three health words, the sign-in stylesheet and theme script, and
one fixed page per reason, with the review app's Host check and security
headers. It reads nothing from the request into what it answers.
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping

import pytest
from starlette.testclient import TestClient

from mechanical_librarian.application.metadata_report import LedgerFromNewerBuild
from mechanical_librarian.interfaces.web import review_frontend
from mechanical_librarian.interfaces.web.upgrade_waiting import (
    COPY,
    WAITING_CSS,
    Waiting,
    create_upgrade_waiting_app,
    waiting_html,
)

_ORIGIN = "https://library.example"
_REASONS = list(Waiting)
_GUIDE = (
    "https://github.com/atabbott/mechanical-librarian/blob/main/docs/operations/"
    "upgrades.md#the-waiting-page"
)


def _client(
    reason: Waiting = Waiting.MAY_HAVE_RECEIVED,
    origin: str = _ORIGIN,
    *,
    trusted_proxy_ips: tuple[str, ...] = (),
    require_forwarding: bool = False,
) -> TestClient:
    application = create_upgrade_waiting_app(
        reason,
        canonical_origin=origin,
        trusted_proxy_ips=trusted_proxy_ips,
        require_forwarding=require_forwarding,
    )
    return TestClient(application, base_url=origin)


def _secured(headers: Mapping[str, str], *, hsts: bool) -> None:
    assert headers.get("content-security-policy", "").startswith("default-src 'none'")
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("cache-control") == "no-store, private"
    assert headers.get("referrer-policy") == "no-referrer"
    assert (headers.get("strict-transport-security") is not None) is hsts
    assert headers.get("set-cookie") is None


def test_the_health_words_say_not_ready() -> None:
    client = _client()
    live = client.get("/health/live", headers={"host": "elsewhere.example"})
    ready = client.get("/health/ready", headers={"host": "elsewhere.example"})
    assert (live.status_code, live.text) == (200, "ok\n")
    assert (ready.status_code, ready.text) == (503, "upgrade_waiting\n")
    assert ready.headers["content-type"] == "text/plain; charset=utf-8"
    _secured(ready.headers, hsts=True)


@pytest.mark.parametrize("reason", _REASONS, ids=[reason.value for reason in _REASONS])
def test_every_reason_waits_on_the_owner(reason: Waiting) -> None:
    """#2208: the page is never checked again until the owner acts and
    restarts, so a monitor hears needs_owner whatever the reason, from any
    host."""
    owner = _client(reason).get("/health/owner", headers={"host": "x.example"})
    assert (owner.status_code, owner.text) == (503, "needs_owner\n")
    assert owner.headers["content-type"] == "text/plain; charset=utf-8"
    _secured(owner.headers, hsts=True)
    _secured(
        _client(reason, origin="http://library.example").get("/health/owner").headers,
        hsts=False,
    )


@pytest.mark.parametrize("reason", _REASONS, ids=[reason.value for reason in _REASONS])
def test_each_reason_has_one_fixed_page(reason: Waiting) -> None:
    """The same bytes at every path, query and cookie: one `h1`, the title
    and the reason's words, as a 503 that sets no cookie."""
    client = _client(reason)
    client.cookies.update({"ml_session": "x", "ml_theme": "dark"})
    pages = [
        client.get(path)
        for path in ("/", "/review/queue?case=<b>x</b>", "/api/v1/review-cases", "/x")
    ]
    assert {page.status_code for page in pages} == {503}
    assert {page.content for page in pages} == {waiting_html(reason).encode()}
    page = pages[0]
    assert page.headers["content-type"] == "text/html; charset=utf-8"
    _secured(page.headers, hsts=True)
    assert page.text.count("<h1") == 1
    assert "<title>Not started · Mechanical Librarian</title>" in page.text
    (paragraph,) = re.findall(r"<p>(.*?)</p>", page.text)
    assert html.unescape(re.sub(r"<[^>]+>", "", paragraph)) == COPY[reason]
    assert "<b>" not in page.text
    assert "<form" not in page.text and "<button" not in page.text


@pytest.mark.parametrize("reason", _REASONS, ids=[reason.value for reason in _REASONS])
def test_the_guide_is_linked_and_nothing_is_code(reason: Waiting) -> None:
    """Only the refusals that name the upgrades guide link it, and no reason
    names a command to run (#2155): a start runs the regeneration itself."""
    (paragraph,) = re.findall(r"<p>(.*?)</p>", waiting_html(reason))
    links = re.findall(r"<a [^>]*>[^<]*</a>", paragraph)
    named = reason in {Waiting.NEWER_BUILD, Waiting.MAY_HAVE_RECEIVED}
    assert links == (
        [f'<a href="{_GUIDE}" rel="noreferrer">Upgrades</a>'] if named else []
    )
    assert "<code>" not in paragraph
    assert "regenerate-derived" not in paragraph


def test_the_page_names_the_servers_own_refusals() -> None:
    assert set(COPY) == {"title", "brand", "heading", "guide", *Waiting}
    assert COPY[Waiting.NEWER_BUILD] == str(LedgerFromNewerBuild())


def test_the_stylesheet_and_theme_script_are_the_sign_in_pages() -> None:
    client = _client()
    css = client.get("/assets/waiting.css")
    script = client.get("/assets/theme.js")
    assert (css.status_code, css.text) == (200, WAITING_CSS)
    assert css.text.startswith(review_frontend.LOGIN_CSS)
    assert css.headers["content-type"] == "text/css; charset=utf-8"
    assert "@font-face" not in css.text
    assert (script.status_code, script.text) == (200, review_frontend.THEME_JS)
    assert script.headers["content-type"].startswith("text/javascript")
    _secured(css.headers, hsts=True)
    page = client.get("/").text
    assert re.findall(r'(?:src|href)="([^"]+)"', page) == [
        "/assets/theme.js",
        "/assets/waiting.css",
        _GUIDE,
    ]


def test_another_host_is_refused_outside_health() -> None:
    client = _client()
    refused = client.get("/", headers={"host": "rebound.example"})
    assert refused.status_code == 400
    assert refused.json() == {
        "error": {"code": "invalid_origin"},
        "schema_version": "review-error-v1",
    }
    _secured(refused.headers, hsts=True)
    assert client.get("/assets/waiting.css", headers={"host": "x"}).status_code == 400


def test_a_proxy_is_trusted_only_as_configured() -> None:
    proxied = _client(trusted_proxy_ips=("testclient",), require_forwarding=True)
    forwarded = {"x-forwarded-host": "library.example", "x-forwarded-proto": "https"}
    assert proxied.get("/", headers=forwarded).status_code == 503
    assert proxied.get("/").status_code == 400
    stranger = _client(trusted_proxy_ips=("192.0.2.1",), require_forwarding=True)
    assert stranger.get("/", headers=forwarded).status_code == 400


@pytest.mark.parametrize(
    "method", ["POST", "PUT", "PATCH", "DELETE"], ids=["post", "put", "patch", "delete"]
)
def test_no_unsafe_method_is_accepted(method: str) -> None:
    client = _client()
    for path in (
        "/",
        "/health/ready",
        "/health/owner",
        "/assets/waiting.css",
        "/api/v1/session/login",
    ):
        answer = client.request(method, path, content=b"{}")
        assert answer.status_code == 405, path
        _secured(answer.headers, hsts=True)


def test_head_answers_without_a_body() -> None:
    answer = _client().head("/anything")
    assert (answer.status_code, answer.content) == (503, b"")
    assert answer.headers["content-type"] == "text/html; charset=utf-8"


def test_plain_http_sends_no_hsts() -> None:
    client = _client(origin="http://library.example")
    _secured(client.get("/").headers, hsts=False)
    _secured(client.get("/health/ready").headers, hsts=False)
