"""The upgrade waiting page's HTTP surface (#2163).

The app serves three health words, the sign-in stylesheet and theme script, and
one fixed page per reason, with the review app's Host check and security
headers. It reads nothing from the request into what it answers. A reset's
page (#2156) also takes the owner's confirmation, checked in a fixed order.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
from argon2 import PasswordHasher
from starlette.testclient import TestClient
from starlette.types import Message

from mechanical_librarian.application.metadata_report import LedgerFromNewerBuild
from mechanical_librarian.domain.validation import owner_password
from mechanical_librarian.interfaces.web import review_frontend, upgrade_waiting
from mechanical_librarian.interfaces.web.upgrade_waiting import (
    COPY,
    FinishUpdate,
    ResetPending,
    Waiting,
    create_upgrade_waiting_app,
    finish_update,
    finishing_html,
    reset_html,
    waiting_html,
)

_ORIGIN = "https://library.example"
# The reasons with one fixed page; a reset's page takes a confirmation.
_REASONS = [reason for reason in Waiting if reason is not Waiting.RESET]
_GUIDE = (
    "https://github.com/atabbott/mechanical-librarian/blob/main/docs/operations/"
    "upgrades.md#the-waiting-page"
)


def _client(
    reason: Waiting = Waiting.NEWER_BUILD,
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
    words = html.unescape(re.sub(r"<[^>]+>", "", paragraph))
    assert words == COPY[reason].replace("{uid}", str(os.geteuid()))
    assert "{" not in words
    assert "<b>" not in page.text
    assert "<form" not in page.text and "<button" not in page.text


@pytest.mark.parametrize("reason", _REASONS, ids=[reason.value for reason in _REASONS])
def test_the_guide_is_linked_and_nothing_is_code(reason: Waiting) -> None:
    """Only the refusals that name the upgrades guide link it, and no reason
    names a command to run (#2155): a start runs the regeneration itself."""
    (paragraph,) = re.findall(r"<p>(.*?)</p>", waiting_html(reason))
    links = re.findall(r"<a [^>]*>[^<]*</a>", paragraph)
    named = reason in {Waiting.NEWER_BUILD, Waiting.NO_ACCESS}
    assert links == (
        [f'<a href="{_GUIDE}" rel="noreferrer">Upgrades</a>'] if named else []
    )
    assert "<code>" not in paragraph
    assert "regenerate-derived" not in paragraph


def test_the_page_names_the_servers_own_refusals() -> None:
    assert set(COPY) == {
        "title",
        "brand",
        "heading",
        "guide",
        *Waiting,
        *_RESET_WORDS,
        # The start's page (#2852), tested in test_checking_page.py.
        "checking_title",
        "checking_heading",
        "checking",
        "silent_title",
        "silent_heading",
        "silent",
    }
    assert COPY[Waiting.NEWER_BUILD] == str(LedgerFromNewerBuild())


def test_the_stylesheet_and_theme_script_are_the_sign_in_pages() -> None:
    client = _client()
    css = client.get("/assets/waiting.css")
    script = client.get("/assets/theme.js")
    assert (css.status_code, css.text) == (200, review_frontend.WAITING_CSS)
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


# --- A reset's page and its confirmation (#2156) ------------------------------

# Every key the reset's pages add to the one table of words.
_RESET_WORDS = (
    "reset_kept",
    "reset_kept_no_password",
    "reset_copy",
    "reset_previous",
    "password",
    "finish",
    "enter_password",
    "wrong_password",
    "throttled",
    "throttled_all",
    "restarted",
    "out_of_date",
    "no_password",
    "password_unusable",
    "hash_unreadable",
    "finishing_title",
    "finishing_heading",
    "finishing",
    "finishing_link",
)
_PASSWORD = "correct horse battery"
_DIGEST = "d" * 64
_PENDING = ResetPending(
    ("the test shelf and its labels", "Links <b>to</b> sources"), _DIGEST
)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _finish(
    pending: ResetPending = _PENDING,
    *,
    verifier: bool = True,
    unavailable: str | None = None,
    clock: _Clock | None = None,
) -> tuple[FinishUpdate, list[None]]:
    """A confirmation whose password is `_PASSWORD`, and the calls to stop."""
    stopped: list[None] = []
    finish = FinishUpdate(
        pending,
        (lambda password: password == _PASSWORD) if verifier else None,
        unavailable,
        stop=lambda: stopped.append(None),
        clock=clock or _Clock(),
    )
    return finish, stopped


def _reset_client(
    finish: FinishUpdate,
    origin: str = _ORIGIN,
    *,
    trusted_proxy_ips: tuple[str, ...] = (),
) -> TestClient:
    application = create_upgrade_waiting_app(
        finish,
        canonical_origin=origin,
        trusted_proxy_ips=trusted_proxy_ips,
        require_forwarding=False,
    )
    return TestClient(application, base_url=origin)


def _form(finish: FinishUpdate, password: str = _PASSWORD, **changes: str) -> str:
    fields = {"password": password, "token": finish.token, "digest": _DIGEST}
    return urlencode({**fields, **changes})


def _post(
    client: TestClient,
    body: str | bytes,
    *,
    origin: str | None = _ORIGIN,
    headers: Mapping[str, str] | None = None,
) -> Any:
    sent = {"content-type": "application/x-www-form-urlencoded"}
    if origin is not None:
        sent["origin"] = origin
    return client.post(
        "/finish-update",
        content=body.encode() if type(body) is str else body,
        headers=sent | dict(headers or {}),
    )


def _status(page: str) -> str:
    (line,) = re.findall(r'<p id="finish-status" role="alert">(.*?)</p>', page)
    return html.unescape(line)


def test_a_reset_needs_its_confirmation() -> None:
    with pytest.raises(ValueError):
        _client(Waiting.RESET)


def test_the_reset_page_names_what_it_resets_and_asks_for_the_password() -> None:
    """The same bytes at every path, as a 503 that sets no cookie: the
    steps' words escaped, what is kept, and the form with this process's
    token and the page's digest. The page sends its Origin with the form
    (`no-referrer` makes a form's Origin `null`)."""
    finish, stopped = _finish()
    client = _reset_client(finish)
    pages = [client.get(path) for path in ("/", "/finish-update", "/x?y=<b>z</b>")]
    assert {page.status_code for page in pages} == {503}
    assert {page.content for page in pages} == {reset_html(finish).encode()}
    page = pages[0].text
    _secured(pages[0].headers, hsts=True)
    assert page.count("<h1") == 1
    assert '<meta name="referrer" content="same-origin">' in page
    assert re.findall(r"<li>(.*?)</li>", page) == [
        "the test shelf and its labels",
        "Links &lt;b&gt;to&lt;/b&gt; sources",
    ]
    # The lead, then the list, what is kept, the restore point and the way
    # back, all before the field.
    before, form = page.split("<form", 1)
    assert re.findall(r"<p>(.*?)</p>", before) == [
        html.escape(COPY[key])
        for key in (Waiting.RESET, "reset_kept", "reset_copy", "reset_previous")
    ]
    assert before.index("</ul>") < before.index(html.escape(COPY["reset_kept"]))
    for key in ("password", "finish"):
        assert html.escape(COPY[key]) in form
    # The page validates the field itself, so an empty one gets its line.
    assert '<form method="post" action="/finish-update" novalidate>' in page
    assert re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">', page) == [
        ("token", finish.token),
        ("digest", _DIGEST),
    ]
    assert _status(page) == ""
    assert 'autocomplete="current-password"' in page and "aria-invalid" not in page
    assert "autofocus" not in page
    assert stopped == []
    assert len(finish.token) >= 43 and finish.token != _finish()[0].token


def test_the_reset_page_says_when_the_confirmation_was_out_of_date() -> None:
    """The start's own second attempt found another ledger: the page says
    the database changed, not that the container restarted."""
    finish, _ = _finish(ResetPending(_PENDING.words, _DIGEST, out_of_date=True))
    page = _reset_client(finish).get("/").text
    assert _status(page) == COPY["out_of_date"]
    assert COPY["out_of_date"].startswith("The database changed after")
    assert _status(page) != COPY["restarted"]
    assert " autofocus>" in page


@pytest.mark.parametrize(
    "status",
    [
        "enter_password",
        "wrong_password",
        "throttled",
        "throttled_all",
        "restarted",
        "out_of_date",
    ],
    ids=str,
)
def test_focus_starts_in_the_field_whenever_a_line_is_shown(status: str) -> None:
    """Each refusal is a new page: focus goes back to the field, which the
    line describes."""
    finish, _ = _finish()
    page = reset_html(finish, status)
    (field,) = re.findall(r'<input id="password"[^>]*>', page)
    assert field.endswith(" autofocus>")
    assert 'aria-describedby="finish-status"' in field
    assert _status(page) == COPY[status]
    assert page.count("autofocus") == 1


@pytest.mark.parametrize(
    ("unavailable", "kept"),
    [
        ("no_password", "reset_kept_no_password"),
        ("password_unusable", "reset_kept"),
        ("hash_unreadable", "reset_kept"),
    ],
    ids=["no_password", "password_unusable", "hash_unreadable"],
)
def test_without_a_verifier_the_page_offers_no_form(
    unavailable: str, kept: str
) -> None:
    """No usable owner password: the page lists the reset, says what is
    kept and why it cannot finish, and nothing accepts a confirmation. It
    leaves out the restore point, which no attempt can take, and the
    previous build's line, which the reason replaces; with no owner
    password the kept line does not name one."""
    finish, _ = _finish(verifier=False, unavailable=unavailable)
    client = _reset_client(finish)
    page = client.get("/").text
    assert "<form" not in page and "<input" not in page
    assert re.findall(r"<p(?: role=\"alert\")?>(.*?)</p>", page) == [
        html.escape(COPY[key]) for key in (Waiting.RESET, kept, unavailable)
    ]
    assert re.findall(r'<p role="alert">(.*?)</p>', page) == [
        html.escape(COPY[unavailable])
    ]
    assert html.escape(COPY["reset_copy"]) not in page
    assert html.escape(COPY["reset_previous"]) not in page
    assert ("owner password are kept" in page) is (unavailable != "no_password")
    assert _post(client, _form(finish)).status_code == 405
    assert finish.confirmed is None


def test_the_reset_health_words_say_not_ready_and_waiting_on_the_owner() -> None:
    """S7: a reset changes no health route."""
    client = _reset_client(_finish()[0])
    host = {"host": "elsewhere.example"}
    assert (client.get("/health/live", headers=host).text) == "ok\n"
    ready = client.get("/health/ready", headers=host)
    owner = client.get("/health/owner", headers=host)
    assert (ready.status_code, ready.text) == (503, "upgrade_waiting\n")
    assert (owner.status_code, owner.text) == (503, "needs_owner\n")
    for method in ("POST", "PUT", "DELETE"):
        assert client.request(method, "/health/ready").status_code == 405


def test_the_owner_password_finishes_the_upgrade_and_stops_the_server() -> None:
    finish, stopped = _finish()
    answer = _post(_reset_client(finish), _form(finish))
    assert answer.status_code == 200
    assert answer.content == finishing_html().encode()
    assert answer.headers["content-type"] == "text/html; charset=utf-8"
    _secured(answer.headers, hsts=True)
    assert "<title>Upgrading · Mechanical Librarian</title>" in answer.text
    # Its own line, then a plain link to the start page: reloading this
    # answer would send the form again.
    assert re.findall(r"<p>(.*?)</p>", answer.text) == [
        COPY["finishing"],
        f'<a href="/">{COPY["finishing_link"]}</a>',
    ]
    # Nothing answers during the upgrade itself, and the page says so.
    assert COPY["finishing"] == (
        "Mechanical Librarian starts in a few minutes. Until then the link "
        "below does not answer."
    )
    assert "<form" not in answer.text
    assert (finish.confirmed, stopped) == (_DIGEST, [None])


@pytest.mark.parametrize(
    ("origin", "headers"),
    [
        (None, {}),
        ("null", {}),
        ("https://library.example.evil", {}),
        ("http://library.example", {}),
    ],
    ids=["none", "null", "other", "other_scheme"],
)
def test_a_confirmation_needs_the_exact_origin(
    origin: str | None, headers: dict[str, str]
) -> None:
    finish, stopped = _finish()
    answer = _post(_reset_client(finish), _form(finish), origin=origin)
    assert answer.status_code == 403
    assert answer.json()["error"] == {"code": "origin"}
    _secured(answer.headers, hsts=True)
    assert (finish.confirmed, stopped) == (None, [])


def test_the_host_is_checked_before_the_origin() -> None:
    finish, _ = _finish()
    answer = _post(
        _reset_client(finish), _form(finish), headers={"host": "rebound.example"}
    )
    assert answer.status_code == 400
    assert answer.json()["error"] == {"code": "invalid_origin"}


def test_a_body_over_four_kibibytes_is_refused() -> None:
    finish, _ = _finish()
    client = _reset_client(finish)
    padded = _form(finish, password="p" * (4096 - len(_form(finish, password=""))))
    assert len(padded) == 4096
    # At the limit the body is read: its password is too long to check.
    within = _post(client, padded)
    assert (within.status_code, _status(within.text)) == (400, COPY["enter_password"])
    answer = _post(client, padded + "p")
    assert answer.status_code == 413
    assert answer.json()["error"] == {"code": "body_too_large"}
    assert finish.confirmed is None


def test_a_client_that_leaves_mid_body_is_answered_without_an_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Part of the body, then `http.disconnect`: the route answers 400
    itself, so no exception reaches the server and its log has no
    traceback; nothing is counted or confirmed."""
    finish, stopped = _finish()
    application = create_upgrade_waiting_app(
        finish,
        canonical_origin=_ORIGIN,
        trusted_proxy_ips=(),
        require_forwarding=False,
    )
    messages: list[Message] = [
        {"type": "http.request", "body": b"password=corr", "more_body": True},
        {"type": "http.disconnect"},
    ]
    sent: list[Message] = []

    async def receive() -> Message:
        if messages:
            return messages.pop(0)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(message: Message) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": "/finish-update",
        "raw_path": b"/finish-update",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"library.example"),
            (b"origin", _ORIGIN.encode()),
            (b"content-type", b"application/x-www-form-urlencoded"),
        ],
        "client": ("192.0.2.1", 50000),
        "server": ("library.example", 443),
    }
    with caplog.at_level(logging.DEBUG):
        asyncio.run(application(scope, receive, send))
    assert [message["type"] for message in sent][0] == "http.response.start"
    assert sent[0]["status"] == 400
    body = b"".join(message.get("body", b"") for message in sent[1:])
    assert json.loads(body)["error"] == {"code": "request"}
    assert [record for record in caplog.records if record.exc_info] == []
    assert (finish.confirmed, stopped, len(finish._attempts)) == (None, [], 0)


@pytest.mark.parametrize(
    "body",
    [
        "password=x&token=t",
        "password=x&password=y&token=t&digest=d",
        "password=x&token=t&digest=d&extra=1",
        "password=x&token=t&digest=d&",
        "password=x&token&digest=d",
        "password=%ff&token=t&digest=d",
        b"password=\xc3\xa9&token=t&digest=d",
        "",
    ],
    ids=[
        "missing",
        "twice",
        "extra",
        "empty_field",
        "no_value",
        "not_utf8",
        "not_ascii",
        "empty",
    ],
)
def test_a_body_that_is_not_the_three_fields_is_refused(body: str | bytes) -> None:
    finish, _ = _finish()
    answer = _post(_reset_client(finish), body)
    assert answer.status_code == 400
    assert answer.json()["error"] == {"code": "request"}
    assert finish.confirmed is None


@pytest.mark.parametrize("field", ["token", "digest"], ids=str)
def test_a_stale_page_says_the_container_restarted_and_is_not_counted(
    field: str,
) -> None:
    """Another process's token or another page's digest, as from a page
    left open across a restart: nothing is reset, the page is shown again
    with this process's, it says the container restarted (the database did
    not change), and no attempt is counted."""
    finish, stopped = _finish()
    client = _reset_client(finish)
    for _ in range(6):
        answer = _post(client, _form(finish, **{field: "0" * 43}))
        assert answer.status_code == 409
        assert answer.content == reset_html(finish, "restarted").encode()
    assert _status(answer.text) == COPY["restarted"]
    assert COPY["restarted"].startswith("The container restarted after")
    assert _status(answer.text) != COPY["out_of_date"]
    assert _post(client, _form(finish)).status_code == 200
    assert stopped == [None]


@pytest.mark.parametrize(
    "password", ["", "é" * 512 + "x"], ids=["empty", "over_1024_bytes"]
)
def test_a_password_outside_its_bounds_asks_for_it(password: str) -> None:
    """It is checked before the throttle: it is never verified, so it uses
    up no attempt, however many times it is sent."""
    finish, stopped = _finish()
    client = _reset_client(finish)
    for _ in range(6):
        answer = _post(client, _form(finish, password=password))
        assert answer.status_code == 400
        assert _status(answer.text) == COPY["enter_password"]
        assert 'aria-invalid="true"' in answer.text
    assert len(finish._attempts) == 0
    for _ in range(4):
        assert _post(client, _form(finish, password="wrong")).status_code == 401
    assert _post(client, _form(finish)).status_code == 200
    assert stopped == [None]


@pytest.mark.parametrize(
    "password",
    ["é" * 500 + "x" * 24, "€" * 341 + "x", "\U0001f4da" * 256],
    ids=["two_byte", "three_byte", "four_byte"],
)
def test_the_longest_password_setup_and_sign_in_take_is_verified(
    password: str,
) -> None:
    """Setup, password change and sign-in bound the owner password at 1,024
    UTF-8 bytes (`owner_password`, `ReviewWeb.login`), so the form takes the
    same bound, and such a password percent-encoded fits its body."""
    assert owner_password(password) and len(password.encode()) == 1024
    finish, stopped = _finish()
    finish.verifier = lambda given: given == password
    body = _form(finish, password=password)
    assert len(body) <= 4096
    assert _post(_reset_client(finish), body).status_code == 200
    assert stopped == [None]


def test_a_wrong_password_is_not_accepted() -> None:
    finish, stopped = _finish()
    answer = _post(_reset_client(finish), _form(finish, password="wrong"))
    assert answer.status_code == 401
    assert answer.content == reset_html(finish, "wrong_password").encode()
    assert _status(answer.text) == COPY["wrong_password"]
    assert 'aria-invalid="true"' in answer.text
    _secured(answer.headers, hsts=True)
    assert (finish.confirmed, stopped) == (None, [])


def test_a_verifier_that_raises_answers_with_a_fixed_code_and_no_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A wrong password is `False`; a raise is a fault no password can
    satisfy. The route answers `500 runtime` with the security headers, as
    sign-in does, logs no traceback and confirms nothing."""

    def broken(_password: str) -> bool:
        raise RuntimeError("hasher fault")

    stopped: list[None] = []
    finish = FinishUpdate(
        _PENDING, broken, None, stop=lambda: stopped.append(None), clock=_Clock()
    )
    with caplog.at_level(logging.DEBUG):
        answer = _post(_reset_client(finish), _form(finish))
    assert answer.status_code == 500
    assert answer.json()["error"] == {"code": "runtime"}
    _secured(answer.headers, hsts=True)
    assert "hasher fault" not in answer.text
    assert [record for record in caplog.records if record.exc_info] == []
    assert (finish.confirmed, stopped) == (None, [])


def test_attempts_are_throttled_per_client_before_the_password() -> None:
    """Five attempts from one client in five minutes, then 429 without
    checking the password; a password outside its bounds is still refused
    as such, before the throttle; another client still gets its five, and
    the window frees them."""
    clock = _Clock()
    finish, stopped = _finish(clock=clock)
    client = _reset_client(finish, trusted_proxy_ips=("testclient",))
    first = {"x-forwarded-for": "192.0.2.1"}
    for _ in range(5):
        answer = _post(client, _form(finish, "wrong"), headers=first)
        assert answer.status_code == 401
    throttled = _post(client, _form(finish), headers=first)
    assert throttled.status_code == 429
    assert _status(throttled.text) == COPY["throttled"]
    empty = _post(client, _form(finish, ""), headers=first)
    assert (empty.status_code, _status(empty.text)) == (400, COPY["enter_password"])
    assert finish.confirmed is None
    other = {"x-forwarded-for": "192.0.2.2"}
    assert _post(client, _form(finish, "wrong"), headers=other).status_code == 401
    clock.now += 300
    assert _post(client, _form(finish), headers=first).status_code == 200
    assert stopped == [None]


def test_the_overall_throttle_caps_every_client_together() -> None:
    clock = _Clock()
    finish, _ = _finish(clock=clock)
    for number in range(100):
        assert finish.admit(f"client:{number // 5}")
        clock.now += 1
    assert not finish.admit("client:new")
    clock.now = 1000.0 + 300
    assert finish.admit("client:new")


def test_a_device_refused_by_the_overall_cap_is_not_told_its_own_attempts() -> None:
    """Twenty devices spend the hundred attempts the page allows in five
    minutes. A device that has made no attempt is then refused by the overall
    cap: the line names the last five minutes, not this device (#2616). A
    device that spent its own five is still told it did."""
    clock = _Clock()
    finish, _ = _finish(clock=clock)
    client = _reset_client(finish, trusted_proxy_ips=("testclient",))
    for number in range(100):
        sender = {"x-forwarded-for": f"192.0.2.{number // 5 + 1}"}
        answer = _post(client, _form(finish, "wrong"), headers=sender)
        assert answer.status_code == 401
    fresh = _post(client, _form(finish), headers={"x-forwarded-for": "198.51.100.7"})
    assert fresh.status_code == 429
    assert _status(fresh.text) != COPY["throttled"]
    assert _status(fresh.text) == (
        "Too many password attempts in the last five minutes. Wait five minutes, "
        "then try again."
    )
    # Both limits reached: this device spent its own five, so it is told so.
    spent = _post(client, _form(finish), headers={"x-forwarded-for": "192.0.2.1"})
    assert (spent.status_code, _status(spent.text)) == (429, COPY["throttled"])


def test_the_password_is_verified_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Argon2 runs in the thread pool, as sign-in's does."""
    seen: list[object] = []

    async def pooled(function: Any, *arguments: Any) -> Any:
        seen.append(arguments)
        return function(*arguments)

    monkeypatch.setattr(upgrade_waiting, "run_in_threadpool", pooled)
    finish, _ = _finish()
    assert _post(_reset_client(finish), _form(finish)).status_code == 200
    assert seen == [(_PASSWORD,)]


def _hash_file(path: Path, password: str = _PASSWORD) -> Path:
    path.write_text(PasswordHasher().hash(password), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_file_mode_checks_the_owner_password_hash_file(tmp_path: Path) -> None:
    finish = finish_update(_PENDING, _hash_file(tmp_path / "owner.hash"), lambda: None)
    assert finish.unavailable is None and finish.verifier is not None
    assert finish.verifier(_PASSWORD) and not finish.verifier("wrong")


@pytest.mark.parametrize("fault", ["absent", "readable"], ids=str)
def test_an_unreadable_hash_file_offers_no_form(tmp_path: Path, fault: str) -> None:
    path = tmp_path / "owner.hash"
    if fault == "readable":
        _hash_file(path).chmod(0o644)
    finish = finish_update(_PENDING, path, lambda: None)
    assert (finish.verifier, finish.unavailable) == (None, "hash_unreadable")


def test_store_mode_checks_the_verifier_admission_read() -> None:
    pending = ResetPending((), _DIGEST, owner_verifier=PasswordHasher().hash(_PASSWORD))
    finish = finish_update(pending, None, lambda: None)
    assert finish.verifier is not None and finish.verifier(_PASSWORD)
    assert "argon2" not in repr(pending)


def _needs_rehash() -> str:
    """An Argon2id verifier under weaker parameters than this build's."""
    return PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(_PASSWORD)


@pytest.mark.parametrize(
    ("verifier", "unavailable"),
    [
        (None, "no_password"),
        ("not-a-verifier", "password_unusable"),
        (
            "$argon2i$v=19$m=65536,t=3,p=4$c2FsdHNhbHQ$aGFzaGhhc2hoYXNo",
            "password_unusable",
        ),
        (_needs_rehash(), "password_unusable"),
    ],
    ids=["none", "unusable", "not_argon2id", "needs_rehash"],
)
def test_store_mode_without_a_usable_verifier_offers_no_form(
    verifier: str | None, unavailable: str
) -> None:
    """Only a database with no stored verifier has no owner password yet;
    one stored in a form this build cannot check says so instead."""
    pending = ResetPending((), _DIGEST, owner_verifier=verifier)
    finish = finish_update(pending, None, lambda: None)
    assert (finish.verifier, finish.unavailable) == (None, unavailable)
