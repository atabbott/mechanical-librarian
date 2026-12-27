"""The built shell served over the fidelity cohort, for every browser test that
opens it."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Page, Route

from mechanical_librarian.interfaces.web.react_assets import (
    ReactAssetBundle,
    load_react_asset_bundle,
)
from tests.browser.fidelity_cohort import (
    BUILD_IDENTITY,
    rich_payload,
    synthetic_preview,
    synthetic_preview_key,
)


def asset_type(relative: str) -> str:
    """The review server's media type for one bundle asset."""
    return {"css": "text/css", "woff2": "font/woff2"}.get(
        relative.rpartition(".")[2], "text/javascript"
    )


# The review server's own policy, so nothing the shell needs is admitted here
# that production would refuse.
_PRODUCTION_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
    "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)

# Writes are off and one library may be enabled, so the Library handoff shows.
WRITES_OFF_CONSENT = {
    "backup_ready": None,
    "configured_libraries": [
        {"connection": "primary", "library": "Household ebooks", "prepared": None}
    ],
    "lapsed_consents": [],
    "paused": False,
    "capabilities": [
        {
            "connection": "primary",
            "library": "Household ebooks",
            "state": "allowed",
            "destinations": [
                {
                    "destination": "title",
                    "state": "allowed",
                    "consented": False,
                    "prepared": 2,
                }
            ],
        }
    ],
    "waiting": {
        "applying": 0,
        "awaiting_permission": 2,
        "awaiting_preparation": 0,
        "held_for_recovery": 0,
        "retrying": 0,
        "scheduled": 0,
    },
}


def serve_cohort(
    page: Page,
    *,
    stylesheet: Callable[[], str] = lambda: "",
    writes_off_handoff: bool = False,
    held_library: list[Route] | None = None,
    library_requests: list[str] | None = None,
    held_attention: list[Route] | None = None,
) -> None:
    """Serve the exact built shell over the mocked cohort, under the production CSP.

    `stylesheet` is appended to the served CSS, `writes_off_handoff` serves a
    consent state and connections that show the writes-off handoff, `held_library` keeps every
    `/api/v1/library` request until the test fulfils it, and `library_requests`
    records each one's query string. `held_attention` keeps every
    `/api/v1/attention` request the same way.
    """

    bundle = load_react_asset_bundle(Path(os.environ["ML_REACT_ASSET_DIR"]))
    assert isinstance(bundle, ReactAssetBundle)

    def fulfill(route: Route) -> None:
        parts = urlsplit(route.request.url)
        path = parts.path
        if path in ("/api/v1/updates", "/api/v1/library/visit"):
            route.fulfill(status=204, body="")
        elif path == "/api/v1/appearance":
            route.fulfill(
                content_type="application/json",
                body=json.dumps({"reduced_motion": "follow_system"}),
            )
        elif path == "/api/v1/activity/consent-state" and writes_off_handoff:
            route.fulfill(
                content_type="application/json", body=json.dumps(WRITES_OFF_CONSENT)
            )
        elif path == "/api/v1/attention" and held_attention is not None:
            held_attention.append(route)
        elif path == "/api/v1/library" and (
            library_requests is not None or held_library is not None
        ):
            if library_requests is not None:
                library_requests.append(parts.query)
            if held_library is not None:
                held_library.append(route)
            else:
                route.fulfill(
                    content_type="application/json",
                    body=json.dumps(rich_payload(route.request.url)),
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
            if writes_off_handoff and path == "/api/v1/review-preparation":
                # A paused connection withholds the handoff, so none is paused.
                assert isinstance(payload, dict)
                payload["connections"] = []
            route.fulfill(
                # The server answers a saved policy snapshot 201 Created, the
                # one status the browser decodes for it.
                status=201 if path == "/api/v1/metadata-policy/drafts" else 200,
                content_type="application/json",
                body=json.dumps(payload),
            )
        elif path.startswith("/assets/review-app/"):
            relative = path.removeprefix("/assets/review-app/")
            css = relative.endswith(".css")
            body = bundle.read(relative)
            route.fulfill(
                content_type=asset_type(relative),
                body=body + stylesheet().encode() if css else body,
            )
        elif route.request.resource_type == "document":
            route.fulfill(
                content_type="text/html",
                headers={"content-security-policy": _PRODUCTION_CSP},
                body=bundle.read(bundle.entry)
                .decode("utf-8")
                .replace(
                    "<body>",
                    f'<body data-build-identity="{BUILD_IDENTITY}" data-csrf-token="{"b" * 32}">',
                ),
            )
        else:
            route.fulfill(status=404, body="")

    page.route("**/*", fulfill)
