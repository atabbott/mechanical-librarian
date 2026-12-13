"""The one page a container start shows when an upgrade cannot go ahead.

While the entry point waits (#2163), it serves this app on the review
listener's port and TLS identity instead of the server. Each reason has one
fixed page, built from no request data and no library data, with the sign-in
page's stylesheet and theme script; `/health/ready` answers `upgrade_waiting`,
so the container reads as not ready. It sets no cookie, reads no session and
accepts no unsafe method. Outside the two health words a request must carry
the canonical origin, as on the review app.
"""

from __future__ import annotations

import html
from collections.abc import Awaitable, Callable

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from mechanical_librarian.application.metadata_report import (
    REGENERATE_DERIVED_COMMAND,
    DerivedRegenerationRequired,
    LedgerFromNewerBuild,
)
from mechanical_librarian.application.regenerate_derived import Waiting
from mechanical_librarian.interfaces.web import review_frontend
from mechanical_librarian.interfaces.web.app import (
    _request_matches_origin,
    _secured_error,
    _set_security_headers,
)

# Every word the page shows, in one table. The newer-build and command lines
# are the server's own refusals, so the page and `docker logs` history agree.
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
    Waiting.COMMAND: str(DerivedRegenerationRequired()),
    Waiting.STOPPED: (
        "Mechanical Librarian could not check or upgrade the database, so "
        "nothing was changed. Restart the container to try again. If this page "
        "comes back, restore your backup of /data."
    ),
    "guide": "Upgrades",
}
# The refusals end by naming the upgrades guide; on the page that name links
# to it, as the sign-in page links its guide.
_GUIDE = (
    "https://github.com/atabbott/mechanical-librarian/blob/main/docs/operations/"
    "upgrades.md#the-waiting-page"
)

_HEALTH = frozenset({"/health/live", "/health/ready"})
# The sign-in stylesheet, plus the reason's body text and its command. A
# path such as /data/regeneration-backup is wider than the card at 320 px and
# 200% text, so the reason may break inside a word; each word of the command
# moves whole to the next line, with the punctuation after it, and breaks only
# when it is wider than the card.
WAITING_CSS = review_frontend.LOGIN_CSS + (
    "main p{margin:0;line-height:1.55;overflow-wrap:anywhere}\n"
    "main code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}\n"
    "main .word{display:inline-block;max-width:100%}\n"
)


def _reason_markup(text: str) -> str:
    """One reason as escaped text, with each word of the command set as code
    and the guide's name linked; the words stay exactly the refusal's."""
    before, command, after = text.partition(REGENERATE_DERIVED_COMMAND)
    marked = html.escape(before)
    if command:
        tail = after[: len(after) - len(after.lstrip(",.;:"))]
        words = [f"<code>{html.escape(word)}</code>" for word in command.split()]
        words[-1] += html.escape(tail)
        marked += " ".join(f'<span class="word">{word}</span>' for word in words)
        marked += html.escape(after[len(tail) :])
    guide = html.escape(COPY["guide"])
    return marked.replace(
        f"{guide} has the steps.",
        f'<a href="{_GUIDE}" rel="noreferrer">{guide}</a> has the steps.',
    )


def waiting_html(reason: Waiting) -> str:
    """The fixed page for one reason: the sign-in page's header and card."""
    words = {key: html.escape(value) for key, value in COPY.items()}
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <script src="/assets/theme.js"></script>
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{words["title"]}</title>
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
      <h1 id="waiting-title">{words["heading"]}</h1>
      <p>{_reason_markup(COPY[reason])}</p>
    </section>
  </main>
</body>
</html>"""


def _answer(
    body: str, media_type: str, status_code: int = 200
) -> Callable[[Request], Awaitable[Response]]:
    async def answer(_request: Request) -> Response:
        return Response(body, status_code=status_code, media_type=media_type)

    return answer


def create_upgrade_waiting_app(
    reason: Waiting,
    *,
    canonical_origin: str,
    trusted_proxy_ips: tuple[str, ...],
    require_forwarding: bool,
) -> Starlette:
    """Serve the page for `reason` and nothing else: no store, client or
    worker is composed, and the page never changes while it runs."""
    hsts = canonical_origin.startswith("https://")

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
            # A route, not inline: the security headers allow `style-src 'self'`.
            Route("/assets/waiting.css", _answer(WAITING_CSS, "text/css")),
            Route(
                "/assets/theme.js", _answer(review_frontend.THEME_JS, "text/javascript")
            ),
            Route("/{path:path}", _answer(waiting_html(reason), "text/html", 503)),
        ],
        middleware=[Middleware(BaseHTTPMiddleware, dispatch=trust_boundary)],
    )


__all__ = [
    "COPY",
    "WAITING_CSS",
    "Waiting",
    "create_upgrade_waiting_app",
    "waiting_html",
]
