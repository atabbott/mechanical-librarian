"""What a start answers while it checks its database (#2852).

Nothing is live, ready or signed in yet: the health paths say `checking`, an
API request of any method is refused with that code and never with 401, and any
other address is one fixed page that tells nothing about the library.
"""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Mapping
from typing import Any, cast

import pytest
from starlette.testclient import TestClient
from starlette.types import Message

from mechanical_librarian.interfaces.web import review_frontend
from mechanical_librarian.interfaces.web.review_frontend import (
    CHECKING_JS,
    WAITING_CSS,
)
from mechanical_librarian.interfaces.web.upgrade_waiting import (
    COPY,
    checking_html,
    create_checking_app,
)

_ORIGIN = "https://library.example"
_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "PROPFIND"]
_HEALTH = ["/health/live", "/health/ready", "/health/owner"]


def _client(
    origin: str = _ORIGIN,
    *,
    trusted_proxy_ips: tuple[str, ...] = (),
    require_forwarding: bool = False,
) -> TestClient:
    return TestClient(
        create_checking_app(
            canonical_origin=origin,
            trusted_proxy_ips=trusted_proxy_ips,
            require_forwarding=require_forwarding,
        ),
        base_url=origin,
        follow_redirects=False,
    )


def _secured(headers: Mapping[str, str], *, hsts: bool = True) -> None:
    assert headers.get("content-security-policy", "").startswith("default-src 'none'")
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"
    assert headers.get("cache-control") == "no-store, private"
    assert headers.get("referrer-policy") == "no-referrer"
    assert (headers.get("strict-transport-security") is not None) is hsts
    assert headers.get("set-cookie") is None
    assert headers.get("location") is None
    assert headers.get("connection") == "close"


@pytest.mark.parametrize("path", _HEALTH)
@pytest.mark.parametrize("method", _METHODS)
def test_no_health_path_reads_as_up(path: str, method: str) -> None:
    """From any host, as on the server: a monitor asks by address."""
    answer = _client().request(method, path, headers={"host": "x.example"})
    assert (answer.status_code, answer.text) == (503, "checking\n")
    assert answer.headers["content-type"] == "text/plain; charset=utf-8"
    assert answer.headers["retry-after"] == "5"
    _secured(answer.headers)


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/operations/status",
        "/api/v1/live-updates",
        "/api/v1/session/login",
        "/api/setup/claim",
        "/api/",
    ],
)
@pytest.mark.parametrize("method", _METHODS)
def test_an_api_request_is_told_to_ask_again_never_to_sign_in(
    path: str, method: str
) -> None:
    client = _client()
    client.cookies.set("ml_session", "x")
    answer = client.request(method, path, content=b'{"password":"x"}')
    assert answer.status_code == 503
    assert answer.json() == {
        "error": {"code": "checking"},
        "schema_version": "review-error-v1",
    }
    assert answer.headers["retry-after"] == "5"
    _secured(answer.headers)


def test_any_other_address_is_the_one_fixed_page() -> None:
    client = _client()
    client.cookies.update({"ml_session": "x", "ml_theme": "dark"})
    answers = [
        client.get("/"),
        client.get("/library?sort=<b>title</b>"),
        client.get("/login"),
        client.get("/apiary"),
        client.get("/assets/review-app/assets/index.js"),
        client.post("/finish-update", content=b"password=x"),
    ]
    assert {answer.status_code for answer in answers} == {503}
    assert {answer.content for answer in answers} == {checking_html().encode()}
    for answer in answers:
        assert answer.headers["content-type"] == "text/html; charset=utf-8"
        assert answer.headers["retry-after"] == "5"
        _secured(answer.headers)
    head = client.head("/library")
    assert head.status_code == 503


def test_the_page_says_what_is_happening_and_nothing_of_the_library() -> None:
    page = checking_html()
    shown = re.sub(r"<[^>]+>", " ", page[page.index("<main") :])
    assert html.unescape(" ".join(shown.split())) == " ".join(
        [COPY["checking_heading"], COPY["checking"], COPY["silent"]]
    )
    # No count, step or time, no sign-in and nothing to press.
    assert re.search(r"\d", shown.replace("&#x27;", "")) is None
    assert "<form" not in page and "<button" not in page and "<a " not in page
    assert f"<title>{COPY['checking_title']}</title>" in page


def test_the_page_reads_to_a_screen_reader() -> None:
    """One heading names the section; the text that changes is one polite
    live region, and what is not true yet is hidden from everyone."""
    page = checking_html()
    assert page.count("<h1") == 1 and "<h2" not in page
    assert '<html lang="en">' in page
    assert 'aria-labelledby="waiting-title"' in page
    assert '<h1 id="waiting-title">' in page
    assert page.count('role="status"') == 1
    status = page[page.index('role="status"') : page.index("</section>")]
    states = re.findall(r'<p data-state="(\w+)"([^>]*)>([^<]*)</p>', status)
    assert [(state, " hidden" in rest) for state, rest, _ in states] == [
        ("checking", False),
        ("silent", True),
    ]
    for state, rest, words in states:
        assert html.unescape(words) == COPY[state]
        assert f'data-heading="{COPY[f"{state}_heading"]}"' in rest
        assert f'data-title="{COPY[f"{state}_title"]}"' in rest


def test_the_page_loads_only_its_own_stylesheet_and_scripts() -> None:
    client = _client()
    assert re.findall(r'(?:src|href)="([^"]+)"', client.get("/").text) == [
        "/assets/theme.js",
        "/assets/checking.js",
        "/assets/waiting.css",
    ]
    for path, body, kind in (
        ("/assets/theme.js", review_frontend.THEME_JS, "text/javascript"),
        ("/assets/checking.js", CHECKING_JS, "text/javascript"),
        ("/assets/waiting.css", WAITING_CSS, "text/css"),
    ):
        answer = client.get(path)
        assert (answer.status_code, answer.text) == (200, body)
        assert answer.headers["content-type"].startswith(kind)
        assert "retry-after" not in answer.headers
        _secured(answer.headers)


def test_the_page_loads_itself_again_unless_its_script_runs() -> None:
    """The refresh stands in the page itself: a tab whose script or styling
    never arrives leaves the page all the same. The script calls it off
    (tests/browser/test_checking_page_browser.py)."""
    page = checking_html()
    (seconds,) = re.findall(r'<meta http-equiv="refresh" content="(\d+)">', page)
    assert int(seconds) >= 15
    assert "<noscript" not in page


def test_the_script_asks_after_one_second_then_every_three() -> None:
    """A small library is checked in about a second. The questions after the
    first stay as far apart as before: the page has a small processor share."""
    assert re.findall(r"setTimeout\(ask, (\d+)\)", CHECKING_JS) == ["3000", "1000"]
    assert CHECKING_JS.endswith("  setTimeout(ask, 1000);\n})();\n")


def test_the_script_forgets_a_miss_once_the_check_answers() -> None:
    """Only three misses in a row say that answers stopped."""
    assert "      missed = 0;\n      show('checking');" in CHECKING_JS


def test_the_silent_words_are_the_owners() -> None:
    assert COPY["silent"] == (
        "Mechanical Librarian has stopped answering. This page opens it if it "
        "starts again. If it does not, or this keeps happening, check the "
        "container and its log."
    )


def test_the_script_acts_only_on_whole_words_readiness_can_answer() -> None:
    """A proxy's own page, whatever its status, is not one of them; `draining`
    is a server about to stop, whose next answer may never come."""
    assert re.findall(r"word === '([^']*)'", CHECKING_JS) == [
        r"ready\n",
        r"upgrade_waiting\n",
        r"checking\n",
    ]
    assert CHECKING_JS.count("location.reload()") == 1
    assert ".ok" not in CHECKING_JS and ".status" not in CHECKING_JS


def test_another_host_is_refused_outside_health() -> None:
    client = _client()
    for path in ("/", "/api/v1/operations/status", "/assets/waiting.css"):
        refused = client.get(path, headers={"host": "rebound.example"})
        assert refused.status_code == 400
        assert refused.json()["error"] == {"code": "invalid_origin"}
        _secured(refused.headers)


def test_a_proxy_is_trusted_only_as_configured() -> None:
    proxied = _client(trusted_proxy_ips=("testclient",), require_forwarding=True)
    forwarded = {"x-forwarded-host": "library.example", "x-forwarded-proto": "https"}
    assert proxied.get("/", headers=forwarded).status_code == 503
    assert proxied.get("/").status_code == 400
    stranger = _client(trusted_proxy_ips=("192.0.2.1",), require_forwarding=True)
    assert stranger.get("/", headers=forwarded).status_code == 400


def test_a_plain_http_origin_sends_no_transport_promise() -> None:
    answer = _client("http://library.example").get("/")
    assert answer.status_code == 503
    _secured(answer.headers, hsts=False)


def test_a_large_body_is_not_read_to_its_end() -> None:
    """A small body is read, so closing does not cost its client the answer;
    an endless one is left at 64 KiB."""
    application = create_checking_app(
        canonical_origin=_ORIGIN, trusted_proxy_ips=(), require_forwarding=False
    )
    read: list[int] = []
    sent: list[Message] = []

    async def receive() -> Message:
        read.append(1)
        assert len(read) < 10
        return {"type": "http.request", "body": b"x" * 16_384, "more_body": True}

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "https",
        "path": "/api/v1/session/login",
        "query_string": b"",
        "headers": [(b"host", b"library.example")],
        "client": ("127.0.0.1", 1),
    }
    asyncio.run(cast(Any, application(scope, receive, send)))
    assert len(read) == 5
    assert sent[0]["status"] == 503
