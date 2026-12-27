"""Sign in to a served page over a certificate this machine trusts, and close it cleanly."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import BrowserContext, Page

_PASSWORD = "synthetic browser password"


def _certificate(root: Path) -> tuple[Path, Path]:
    certificate = root / "browser-test.crt"
    key = root / "browser-test.key"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(certificate),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    return certificate, key


def _opened(address: str) -> re.Pattern[str]:
    """`address`, with or without the search its page writes into it.

    The workspace adds its defaults to the address once it starts, so an exact
    address holds only until then. Any other search opens another view.
    """
    return re.compile(f"^{re.escape(address)}(\\?lens=all(&subview=evidence)?)?$")


def _login(page: Page, origin: str) -> None:
    page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
    page.goto(f"{origin}/login")
    page.get_by_label("Password").fill(_PASSWORD)
    page.get_by_role("button", name="Sign in").click()
    page.wait_for_url(_opened(f"{origin}/library"))
    # Library opens only once its consent read, and the settings read that
    # names libraries, have answered; it sends its own settings read as it
    # opens. Returning earlier lets those reads land in a route or a hold the
    # caller installs next.
    page.locator("main").get_by_role("heading", name="Library", exact=True).wait_for()


@contextmanager
def _closing_context(context: BrowserContext) -> Iterator[None]:
    try:
        yield
    finally:
        context.close()
