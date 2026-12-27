"""The pages a container start shows when no server answers yet: one while it
checks the database (#2852, `create_checking_app`), and one when an upgrade
cannot go ahead, described here.

While the entry point waits (#2163), it serves this app on the review
listener's port and TLS identity instead of the server. Each reason has one
fixed page, built from no request data and no library data, with the sign-in
page's stylesheet and theme script; `/health/ready` answers `upgrade_waiting`,
so the container reads as not ready. It sets no cookie, reads no session and
accepts no unsafe method but a reset's one form. Outside the two health words a request must carry
the canonical origin, as on the review app.

A reset (#2156) is the one reason the owner can act on here. Its page lists
what the upgrade resets and asks for the owner password; `POST /finish-update`
checks, in order, the exact Origin, a body of at most 4 KiB, exactly one
password, page token and digest, that the token is this process's and the
digest the page's, the password's length, the attempt throttle and the
password, then serves the finishing page and stops the server, handing the
confirmed digest back
(`FinishUpdate`). It still sets no cookie and reads no session: the password
is the sign-in, for this one request.
"""

from __future__ import annotations

import hmac
import html
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path
from urllib.parse import parse_qsl

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from mechanical_librarian.application.metadata_report import LedgerFromNewerBuild
from mechanical_librarian.application.regenerate_derived import ResetPending, Waiting
from mechanical_librarian.application.review_web import ReviewWebError
from mechanical_librarian.interfaces.web import review_frontend
from mechanical_librarian.interfaces.web.app import (
    _request_matches_origin,
    _secured_error,
    _set_security_headers,
    client_identity,
    load_owner_password_verifier,
    owner_password_verifier,
)

# Every word the page shows, in one table. The newer-build line is the
# server's own refusal, so the page and `docker logs` history agree.
COPY: dict[str, str] = {
    "title": "Not started · Mechanical Librarian",
    "brand": "Mechanical Librarian",
    "heading": "Not started",
    Waiting.NO_SPACE: (
        "The /data volume is too full to upgrade the database. Free some space, "
        "then restart the container."
    ),
    Waiting.INTEGRITY: (
        "The database failed SQLite's integrity check, so nothing was changed. "
        "Restore your backup of /data, then restart the container."
    ),
    Waiting.BACKUP_UNSAFE: (
        "/data/regeneration-backup is not a private folder Mechanical Librarian "
        "made. Move it out of /data, then restart the container."
    ),
    Waiting.IN_USE: (
        "Another container is using /data. When it stops, restart this one."
    ),
    Waiting.NEWER_BUILD: str(LedgerFromNewerBuild()),
    Waiting.STOPPED: (
        "Mechanical Librarian could not check or upgrade the database, so "
        "nothing was changed. Restart the container to try again. If this page "
        "comes back, restore your backup of /data."
    ),
    Waiting.SET_ASIDE_UNFINISHED: (
        "A database was partly moved to /data/set-aside/. Do not restore a "
        "backup. Free space on /data or fix its ownership, then restart the "
        "container to finish the move."
    ),
    "guide": "Upgrades",
    # A reset (#2156): the steps' own words are listed after the first line.
    Waiting.RESET: (
        "Nothing has been changed yet. This upgrade resets what it cannot keep:"
    ),
    "reset_kept": (
        "Your settings, write permissions, API keys and owner password are kept."
    ),
    # Without an owner password the kept line cannot name it.
    "reset_kept_no_password": (
        "Your settings, write permissions and API keys are kept."
    ),
    # The next regeneration replaces the copy, possibly at a newer build's own
    # start (`_remove_earlier`), so the line names that ending too.
    "reset_copy": (
        "Finish upgrade first copies the database as it is now: the restore "
        "point. It is deleted after 30 days, when you delete it in Settings, or "
        "when a later upgrade takes its own. To keep what is reset for longer, "
        "back up /data before you finish."
    ),
    "reset_previous": "To keep everything as it is, start the previous build again.",
    "password": "Owner password",
    "finish": "Finish upgrade",
    "enter_password": "Enter the owner password.",
    "wrong_password": "That password was not accepted. Check it and try again.",
    "throttled": (
        "Too many password attempts from this device. Wait five minutes, then "
        "try again."
    ),
    # The page's limit over every device refused it, and this device is under
    # its own (#2616).
    "throttled_all": (
        "Too many password attempts in the last five minutes. Wait five "
        "minutes, then try again."
    ),
    # A form from another process: its token is not this one's.
    "restarted": (
        "The container restarted after this page was shown, so nothing was "
        "reset. This page is now current: enter the owner password again to "
        "finish the upgrade."
    ),
    # The start's own second attempt found another ledger. The line sits by
    # the field, under the list.
    "out_of_date": (
        "The database changed after this page was shown, so nothing was reset. "
        "Check the list above, then finish the upgrade."
    ),
    "no_password": (
        "This database has no owner password yet, so the upgrade cannot finish. "
        "Start the previous build, finish setup, then start this build again."
    ),
    # Store mode: a stored verifier that is not one this build can check.
    "password_unusable": (
        "The owner password in this database is stored in a form this build "
        "cannot check, so the upgrade cannot finish. Start the previous build, "
        "set the owner password again in Settings, then start this build again."
    ),
    "hash_unreadable": (
        "The owner password hash file could not be read, or holds no usable "
        "Argon2id hash, so the upgrade cannot finish. Correct the file, then "
        "restart the container."
    ),
    "finishing_title": "Upgrading · Mechanical Librarian",
    "finishing_heading": "Upgrading",
    "finishing": (
        "Mechanical Librarian starts in a few minutes. The link below opens it then."
    ),
    "finishing_link": "Open Mechanical Librarian",
    # The page a start shows while it checks the database (#2852), and what it
    # says once answers stop: it cannot tell a refusal from an owner's stop,
    # so the words fit both.
    "checking_title": "Starting · Mechanical Librarian",
    "checking_heading": "Starting",
    "checking": (
        "Mechanical Librarian is checking its database. This takes a few "
        "minutes with a large library. It opens here when the check is done."
    ),
    "silent_title": "Not answering · Mechanical Librarian",
    "silent_heading": "Not answering",
    "silent": (
        "Mechanical Librarian has stopped answering. This page opens it if it "
        "starts again. If it does not, the container's log says why."
    ),
}
# The refusals end by naming the upgrades guide; on the page that name links
# to it, as the sign-in page links its guide.
_GUIDE = (
    "https://github.com/atabbott/mechanical-librarian/blob/main/docs/operations/"
    "upgrades.md#the-waiting-page"
)

_HEALTH = frozenset({"/health/live", "/health/ready", "/health/owner"})
# The sign-in stylesheet, plus the reason's body text. A path such as
# /data/regeneration-backup is wider than the card at 320 px and 200% text,
# so the reason may break inside a word.
WAITING_CSS = review_frontend.LOGIN_CSS + (
    "main p{margin:0;line-height:1.55;overflow-wrap:anywhere}\n"
    "main ul{margin:.5rem 0 1rem;padding-left:1.25rem;line-height:1.55;overflow-wrap:anywhere}\n"
    "main p+p{margin-top:.75rem}\n"
    "main [role=alert]{color:var(--danger);font-weight:700}\n"
    "#finish-status{min-height:1.3em}\n"
)
# The form's limits (#2156): its body, its three fields and the password's
# bytes, and the sign-in throttle's window and counts (#1384).
_BODY_BYTES = 4096
_FIELDS = ("digest", "password", "token")
_PASSWORD_BYTES = 1024
_WINDOW_SECONDS = 300
_CLIENT_ATTEMPTS = 5
_ALL_ATTEMPTS = 100


def _reason_markup(text: str) -> str:
    """One reason as escaped text with the guide's name linked; the words
    stay exactly the refusal's."""
    marked = html.escape(text)
    guide = html.escape(COPY["guide"])
    return marked.replace(
        f"{guide} has the steps.",
        f'<a href="{_GUIDE}" rel="noreferrer">{guide}</a> has the steps.',
    )


def _page(title: str, heading: str, body: str, head: str = "") -> str:
    """The sign-in page's header and card around `body`, escaped markup."""
    words = {key: html.escape(value) for key, value in COPY.items()}
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <script src="/assets/theme.js"></script>
  <meta name="viewport" content="width=device-width,initial-scale=1">{head}
  <title>{words[title]}</title>
  <link rel="stylesheet" href="/assets/waiting.css">
</head>
<body>
  <header class="topbar">
    <span class="brand"><span class="brand-mark" aria-hidden="true">ML</span>
      <span><strong>{words["brand"]}</strong></span>
    </span>
  </header>
  <main class="login-page">
    <section class="login-card" aria-labelledby="waiting-title">
      <h1 id="waiting-title">{words[heading]}</h1>
      {body}
    </section>
  </main>
</body>
</html>"""


def waiting_html(reason: Waiting) -> str:
    """The fixed page for one reason: the sign-in page's header and card."""
    return _page("title", "heading", f"<p>{_reason_markup(COPY[reason])}</p>")


class FinishUpdate:
    """The owner's confirmation of one pending reset, for the one waiting
    server that offers it (#2156): the page's words and digest, the owner
    password verifier or why there is none, a token made for this process
    and the attempts counted in memory. `confirmed` is the digest once the
    owner finished the upgrade; `stop` then stops the server."""

    def __init__(
        self,
        pending: ResetPending,
        verifier: Callable[[str], bool] | None,
        unavailable: str | None,
        *,
        stop: Callable[[], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.pending = pending
        self.verifier = verifier
        self.unavailable = unavailable
        self.token = secrets.token_urlsafe(32)
        self.confirmed: str | None = None
        self._stop = stop
        self._clock = clock
        self._attempts: deque[tuple[float, str]] = deque()

    def admit(self, client: str) -> bool:
        """Count one attempt, as sign-in does: refused past five from one
        client or a hundred in all within five minutes, and then not
        counted."""
        return self.admission(client) is None

    def admission(self, client: str) -> str | None:
        """As `admit`, naming the refusal's line: `throttled` when this
        client spent its own five, including when both limits are reached,
        `throttled_all` when only the overall limit refused it (#2616)."""
        now = self._clock()
        while self._attempts and self._attempts[0][0] <= now - _WINDOW_SECONDS:
            self._attempts.popleft()
        if sum(seen == client for _, seen in self._attempts) >= _CLIENT_ATTEMPTS:
            return "throttled"
        if len(self._attempts) >= _ALL_ATTEMPTS:
            return "throttled_all"
        self._attempts.append((now, client))
        return None

    def confirm(self) -> None:
        self.confirmed = self.pending.digest
        self._stop()


def finish_update(
    pending: ResetPending, password_hash_file: Path | None, stop: Callable[[], None]
) -> FinishUpdate:
    """The confirmation for `pending`, checked against the owner password:
    the hash file's in file mode, otherwise the verifier admission read from
    the store. Without a usable one the page offers no form and says why:
    none stored yet, or one stored in a form this build cannot check."""
    try:
        if password_hash_file is not None:
            unavailable = "hash_unreadable"
            verifier = load_owner_password_verifier(password_hash_file)
        else:
            if pending.owner_verifier is None:
                return FinishUpdate(pending, None, "no_password", stop=stop)
            unavailable = "password_unusable"
            verifier = owner_password_verifier(pending.owner_verifier)
    except (OSError, ReviewWebError):
        return FinishUpdate(pending, None, unavailable, stop=stop)
    return FinishUpdate(pending, verifier, None, stop=stop)


def reset_html(finish: FinishUpdate, status: str | None = None) -> str:
    """The reset's page: what it resets, what is kept, and the form, or why
    there is none. `status` names the line above the button; an out-of-date
    confirmation shows its own, and focus starts in the field whenever a
    line is shown. Without a form the page leaves out the restore point and
    the previous build's line: the reason says what to do instead. The page
    sends its Origin with the form, which `no-referrer` would make `null`,
    and validates the field itself, so an empty one gets the page's own
    line."""
    words = {key: html.escape(value) for key, value in COPY.items()}
    items = "".join(f"<li>{html.escape(word)}</li>" for word in finish.pending.words)
    kept = (
        "reset_kept_no_password"
        if finish.unavailable == "no_password"
        else "reset_kept"
    )
    body = (
        f"<p>{words[Waiting.RESET]}</p>\n      <ul>{items}</ul>\n"
        f"      <p>{words[kept]}</p>"
    )
    if finish.verifier is None:
        assert finish.unavailable is not None
        form = f'<p role="alert">{words[finish.unavailable]}</p>'
    else:
        body += (
            f"\n      <p>{words['reset_copy']}</p>"
            f"\n      <p>{words['reset_previous']}</p>"
        )
        shown = status or ("out_of_date" if finish.pending.out_of_date else None)
        invalid = (
            ' aria-invalid="true"'
            if shown in {"enter_password", "wrong_password"}
            else ""
        )
        focus = "" if shown is None else " autofocus"
        form = f"""<form method="post" action="/finish-update" novalidate>
        <label for="password">{words["password"]}</label>
        <input id="password" name="password" type="password" autocomplete="current-password" required aria-describedby="finish-status"{invalid}{focus}>
        <input type="hidden" name="token" value="{html.escape(finish.token)}">
        <input type="hidden" name="digest" value="{html.escape(finish.pending.digest)}">
        <p id="finish-status" role="alert">{"" if shown is None else words[shown]}</p>
        <button class="primary-button" type="submit">{words["finish"]}</button>
      </form>"""
    return _page(
        "title",
        "heading",
        f"{body}\n      {form}",
        '\n  <meta name="referrer" content="same-origin">',
    )


def finishing_html() -> str:
    """The page a confirmed reset answers with, as the server stops. Its
    link is a plain `GET` of the start page: reloading this answer would
    send the form again."""
    return _page(
        "finishing_title",
        "finishing_heading",
        f"<p>{html.escape(COPY['finishing'])}</p>\n"
        f'      <p><a href="/">{html.escape(COPY["finishing_link"])}</a></p>',
    )


# The page's script. It asks readiness every three seconds and loads the page
# again only for a word of the server or the waiting page, whole and exact, so
# nothing a proxy answers in between is taken for either. `draining` is a
# server about to stop: it counts as no answer, as a page of the proxy does.
# After three of those it says that answers stopped, and keeps asking.
CHECKING_JS = """(() => {
  const states = document.querySelectorAll('[data-state]');
  const heading = document.getElementById('waiting-title');
  const show = (name) => states.forEach((state) => {
    state.hidden = state.dataset.state !== name;
    if (!state.hidden && heading.textContent !== state.dataset.heading) {
      heading.textContent = state.dataset.heading;
      document.title = state.dataset.title;
    }
  });
  let missed = 0;
  const ask = async () => {
    let word = '';
    try {
      const answer = await fetch('/health/ready', {cache: 'no-store', signal: AbortSignal.timeout(10000)});
      word = await answer.text();
    } catch (_) {
      word = '';
    }
    if (word === 'ready\\n' || word === 'upgrade_waiting\\n') {
      location.reload();
      return;
    }
    if (word === 'checking\\n') {
      missed = 0;
      show('checking');
    } else {
      missed += 1;
      if (missed === 3) {
        show('silent');
      }
    }
    setTimeout(ask, 3000);
  };
  setTimeout(ask, 3000);
})();
"""


def checking_html() -> str:
    """The fixed page a start shows while it checks the database: what is
    happening, with no count, step or time. The text sits in one polite live
    region, so a screen reader hears it change. Without scripts the page loads
    itself again."""
    words = {key: html.escape(value) for key, value in COPY.items()}
    states = "".join(
        f'<p data-state="{state}" data-heading="{words[f"{state}_heading"]}" '
        f'data-title="{words[f"{state}_title"]}"{hidden}>{words[state]}</p>'
        for state, hidden in (("checking", ""), ("silent", " hidden"))
    )
    return _page(
        "checking_title",
        "checking_heading",
        f'<div role="status">{states}</div>',
        '\n  <script src="/assets/checking.js" defer></script>'
        '\n  <noscript><meta http-equiv="refresh" content="15"></noscript>',
    )


def _finish_route(
    finish: FinishUpdate,
    canonical_origin: str,
    trusted_proxy_ips: tuple[str, ...],
    hsts: bool,
) -> Callable[[Request], Awaitable[Response]]:
    def page(status_code: int, status: str) -> Response:
        return Response(reset_html(finish, status), status_code, media_type="text/html")

    async def confirm(request: Request) -> Response:
        if request.headers.get("origin") != canonical_origin:
            return _secured_error(403, "origin", hsts=hsts)
        body = b""
        try:
            async for chunk in request.stream():
                body += chunk
                if len(body) > _BODY_BYTES:
                    return _secured_error(413, "body_too_large", hsts=hsts)
        except ClientDisconnect:
            # The client left mid-body: nothing was checked, and the answer
            # reaches no one.
            return _secured_error(400, "request", hsts=hsts)
        try:
            fields = parse_qsl(
                body.decode("ascii"),
                keep_blank_values=True,
                strict_parsing=True,
                errors="strict",
                max_num_fields=len(_FIELDS),
            )
        except (UnicodeError, ValueError):
            return _secured_error(400, "request", hsts=hsts)
        form = dict(fields)
        if tuple(sorted(name for name, _ in fields)) != _FIELDS:
            return _secured_error(400, "request", hsts=hsts)
        if not (
            hmac.compare_digest(form["token"].encode(), finish.token.encode())
            and hmac.compare_digest(
                form["digest"].encode(), finish.pending.digest.encode()
            )
        ):
            return page(409, "restarted")
        # A password outside its bounds is never verified, so it counts as
        # no attempt.
        password = form["password"]
        if not 1 <= len(password.encode()) <= _PASSWORD_BYTES:
            return page(400, "enter_password")
        refusal = finish.admission(client_identity(request, trusted_proxy_ips))
        if refusal is not None:
            return page(429, refusal)
        verifier = finish.verifier
        assert verifier is not None
        try:
            verified = await run_in_threadpool(verifier, password)
        except Exception:
            # As at sign-in: a wrong password is `False`, so a raise is a
            # fault in the hasher or the verifier no password can satisfy.
            # The fixed code says so, with no traceback in the log.
            return _secured_error(500, "runtime", hsts=hsts)
        if not verified:
            return page(401, "wrong_password")
        finish.confirm()
        return Response(finishing_html(), media_type="text/html")

    return confirm


def _answer(
    body: str, media_type: str, status_code: int = 200
) -> Callable[[Request], Awaitable[Response]]:
    async def answer(_request: Request) -> Response:
        return Response(body, status_code=status_code, media_type=media_type)

    return answer


def create_checking_app(
    *,
    canonical_origin: str,
    trusted_proxy_ips: tuple[str, ...],
    require_forwarding: bool,
) -> Callable[[Scope, Receive, Send], Awaitable[None]]:
    """What a start answers while it checks the database (#2852), whatever
    the method: the three health paths say `checking`, every API request is
    refused with that code, and any other address is the page. Nothing is
    live, ready or signed in yet, so nothing answers 200 but the page's own
    stylesheet and scripts, and no request asks for a sign-in."""
    hsts = canonical_origin.startswith("https://")
    page = checking_html()
    assets = {
        "/assets/waiting.css": (WAITING_CSS, "text/css"),
        "/assets/theme.js": (review_frontend.THEME_JS, "text/javascript"),
        "/assets/checking.js": (CHECKING_JS, "text/javascript"),
    }

    def answer(request: Request) -> Response:
        path = request.scope["path"]
        if path in _HEALTH:
            return Response("checking\n", 503, media_type="text/plain")
        if not _request_matches_origin(
            request,
            canonical_origin,
            trusted_proxy_ips,
            require_forwarding=require_forwarding,
        ):
            return _secured_error(400, "invalid_origin", hsts=hsts)
        if path in assets:
            body, media_type = assets[path]
            return Response(body, media_type=media_type)
        if path.startswith("/api/"):
            return _secured_error(503, "checking", hsts=hsts)
        return Response(page, 503, media_type="text/html")

    async def application(scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        response = answer(request)
        _set_security_headers(response, hsts=hsts)
        if response.status_code == 503:
            response.headers["Retry-After"] = "5"
        # The next request must reach the server that takes this port over.
        response.headers["Connection"] = "close"
        # A small body is read first: closing on one still arriving could lose
        # the client its answer.
        unread = _BODY_BYTES * 16
        try:
            async for chunk in request.stream():
                unread -= len(chunk)
                if unread < 0:
                    break
        except ClientDisconnect:
            return
        await response(scope, receive, send)

    return application


def create_upgrade_waiting_app(
    reason: Waiting | FinishUpdate,
    *,
    canonical_origin: str,
    trusted_proxy_ips: tuple[str, ...],
    require_forwarding: bool,
) -> Starlette:
    """Serve the page for `reason` and nothing else: no store, client or
    worker is composed. A reset's page takes the owner's confirmation when
    it has a verifier to check it; any other page never changes while it
    runs."""
    if reason is Waiting.RESET:
        raise ValueError("a reset's page needs its confirmation")
    hsts = canonical_origin.startswith("https://")
    finish = reason if isinstance(reason, FinishUpdate) else None
    page = waiting_html(reason) if isinstance(reason, Waiting) else reset_html(reason)
    confirmation = (
        []
        if finish is None or finish.verifier is None
        else [
            Route(
                "/finish-update",
                _finish_route(finish, canonical_origin, trusted_proxy_ips, hsts),
                methods=["POST"],
            )
        ]
    )

    async def trust_boundary(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # The scope path, never `request.url.path`, which the Host rebuilds.
        if request.scope["path"] not in _HEALTH and not _request_matches_origin(
            request,
            canonical_origin,
            trusted_proxy_ips,
            require_forwarding=require_forwarding,
        ):
            return _secured_error(400, "invalid_origin", hsts=hsts)
        response = await call_next(request)
        _set_security_headers(response, hsts=hsts)
        return response

    return Starlette(
        routes=[
            Route("/health/live", _answer("ok\n", "text/plain")),
            Route("/health/ready", _answer("upgrade_waiting\n", "text/plain", 503)),
            # Every reason waits on the owner: the page is never checked
            # again until they act and restart (#2208).
            Route("/health/owner", _answer("needs_owner\n", "text/plain", 503)),
            # A route, not inline: the security headers allow `style-src 'self'`.
            Route("/assets/waiting.css", _answer(WAITING_CSS, "text/css")),
            Route(
                "/assets/theme.js", _answer(review_frontend.THEME_JS, "text/javascript")
            ),
            *confirmation,
            Route("/{path:path}", _answer(page, "text/html", 503)),
        ],
        middleware=[Middleware(BaseHTTPMiddleware, dispatch=trust_boundary)],
    )


__all__ = [
    "CHECKING_JS",
    "COPY",
    "WAITING_CSS",
    "FinishUpdate",
    "ResetPending",
    "Waiting",
    "checking_html",
    "create_checking_app",
    "create_upgrade_waiting_app",
    "finish_update",
    "finishing_html",
    "reset_html",
    "waiting_html",
]
