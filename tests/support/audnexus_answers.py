"""An Audnexus provider over a recorded answer."""

from __future__ import annotations

from typing import Callable

import httpx

from mechanical_librarian.adapters.providers.audnexus_metadata import (
    AudnexusMetadataProvider,
)


def _json(value: object, status_code: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(
        status_code,
        headers={"content-type": "application/json; charset=utf-8", **headers},
        json=value,
    )


def _provider(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    marketplaces: tuple[str, ...] = ("us",),
    delays: list[float] | None = None,
) -> AudnexusMetadataProvider:
    return AudnexusMetadataProvider(
        "audnexus",
        httpx.Client(transport=httpx.MockTransport(handler)),
        262_144,
        5.0,
        marketplaces=marketplaces,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=(lambda value: None) if delays is None else delays.append,
        jitter=lambda: 0.0,
    )
