"""An AudioSilo provider over a recorded answer."""

from __future__ import annotations

from typing import Callable

import httpx

from mechanical_librarian.adapters.providers.audiosilo_metadata import (
    AudioSiloMetadataProvider,
    AudioSiloPacer,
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
    delays: list[float] | None = None,
    pacer: AudioSiloPacer | None = None,
) -> AudioSiloMetadataProvider:
    return AudioSiloMetadataProvider(
        "audiosilo",
        httpx.Client(transport=httpx.MockTransport(handler)),
        262_144,
        5.0,
        pacer=pacer,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=(lambda value: None) if delays is None else delays.append,
        jitter=lambda: 0.0,
    )
