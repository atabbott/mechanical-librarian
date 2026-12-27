"""The review listener's one Uvicorn configuration, and how its server runs."""

from __future__ import annotations

import socket
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any

import uvicorn

from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.infrastructure.security.review_protocol import (
    MAX_REVIEW_CONNECTIONS,
    REVIEW_TLS_CIPHERS,
    BoundedReviewH11Protocol,
)
from mechanical_librarian.infrastructure.security.review_tls import (
    REJECT_ENCRYPTED_PRIVATE_KEY_PASSWORD,
    ReviewTLSIdentity,
)
from mechanical_librarian.infrastructure.settings_authority import ReviewBootstrap
from mechanical_librarian.infrastructure.start_page import StartPage


def review_listener_config(
    application: Any,
    host: str,
    port: int,
    certificate_file: str | None,
    private_key_file: str | None,
    *,
    shutdown_seconds: int,
) -> uvicorn.Config:
    """The protocol, limits and TLS identity of everything that answers on
    the review listener: the server, the waiting page and the start's page.

    `shutdown_seconds` is the owner's shutdown budget, applied to draining
    connections as well as to the background lanes. A live-update stream is a
    long HTTP response, and the server waits for in-flight responses before it
    runs the lifespan shutdown that stops those lanes, so without a bound here
    one open browser tab would hold the process open past the point the owner
    asked it to stop (#641).
    """
    identity: dict[str, Any] = {}
    if certificate_file is not None:
        identity = {
            "ssl_certfile": certificate_file,
            "ssl_keyfile": private_key_file,
            "ssl_keyfile_password": REJECT_ENCRYPTED_PRIVATE_KEY_PASSWORD,
            "ssl_ciphers": REVIEW_TLS_CIPHERS,
        }
    return uvicorn.Config(
        application,
        host=host,
        port=port,
        proxy_headers=False,
        server_header=False,
        date_header=False,
        access_log=False,
        http=BoundedReviewH11Protocol,
        timeout_graceful_shutdown=shutdown_seconds,
        limit_concurrency=MAX_REVIEW_CONNECTIONS,
        backlog=MAX_REVIEW_CONNECTIONS,
        h11_max_incomplete_event_size=16_384,
        **identity,
    )


class ReviewServer(uvicorn.Server):
    """Uvicorn's server, on its own listener or on the one a start opened."""

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        # Uvicorn names its address only for a listener it bound itself.
        if sockets is not None:
            self._log_started_message(sockets)

    def serve_review(
        self, start_page: StartPage | None = None, *, command: bool = False
    ) -> None:
        """Serve until stopped, taking the listener over from `start_page`.
        `command` ends as `uvicorn.run` does: Ctrl-C returns, and a server
        that never started exits with status 3."""
        listener = None if start_page is None else start_page.hand_over()
        try:
            if listener is None:
                self.run()
            else:
                self.run(sockets=[listener])
        except KeyboardInterrupt:
            if not command:
                raise
        if command and not self.started:
            sys.exit(3)


@contextmanager
def open_start_page(
    listener: Callable[
        [Path],
        tuple[
            object,
            object,
            ReviewWebConfiguration | ReviewBootstrap,
            AbstractContextManager[ReviewTLSIdentity | None],
        ],
    ],
    application: Callable[..., Any],
    config_path: Path,
    host: str,
    port: int,
) -> Iterator[StartPage | None]:
    """Answer on the server's own listener while the body starts the server.

    `listener` reads the settings and TLS identity the server reads after
    this. The page is never the reason a start fails: without one, because a
    setting is wrong or the port is taken, the start goes on as it would and
    fails where it would, with its own line. The page closes before a failure
    leaves the body, so nothing answers once the start gave up.
    """
    page = None
    try:
        _, _, settings, identity = listener(config_path)
        origin = settings.canonical_origin
        direct = settings.tls_certificate_file is not None
        with identity as tls:
            page = StartPage(
                review_listener_config(
                    application(
                        canonical_origin=origin,
                        trusted_proxy_ips=tuple(sorted(settings.trusted_proxy_ips)),
                        require_forwarding=origin.startswith("https://") and not direct,
                    ),
                    host,
                    port,
                    None if tls is None else tls.certificate_file,
                    None if tls is None else tls.private_key_file,
                    shutdown_seconds=1,
                )
            )
    except Exception:
        pass
    try:
        yield page
    finally:
        if page is not None:
            page.close()


__all__ = ["ReviewServer", "open_start_page", "review_listener_config"]
