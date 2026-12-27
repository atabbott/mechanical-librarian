"""Every outbound client constructor builds its client in one posture.

No redirects, nothing from the environment, verified TLS, one connection and
no keep-alive: the constructors differ only in origin, authentication and
identifying header.
"""

from __future__ import annotations

from collections.abc import Callable
from unittest.mock import patch

import httpx
import pytest

from mechanical_librarian.infrastructure.security import credentials

_POSTURE = {
    "follow_redirects": False,
    "trust_env": False,
    "verify": True,
    "timeout": httpx.Timeout(7.0),
}

# What one constructor may add to the posture; anything else (a proxy, mounts,
# client certificates) would widen it.
_OWN_OPTIONS = {"base_url", "auth", "headers"}

_CONSTRUCTORS: dict[str, Callable[[], object]] = {
    "target": lambda: credentials.target_client_token(
        "https://library.example", "synthetic-token", 7
    ),
    "hardcover": lambda: credentials.hardcover_client_token("synthetic-token", 7),
    "open_library": lambda: credentials.open_library_client("owner@example.org", 7),
    "google_books": lambda: credentials.google_books_client(7),
    "inventaire": lambda: credentials.inventaire_client(7),
    "audible": lambda: credentials.audible_catalog_client(7),
    "audnexus": lambda: credentials.audnexus_client(7),
    "audiosilo": lambda: credentials.audiosilo_client(7),
    "itunes": lambda: credentials.itunes_search_client(7),
}


@pytest.mark.parametrize("name", sorted(_CONSTRUCTORS))
def test_each_outbound_client_shares_the_confined_posture(name: str) -> None:
    with patch.object(credentials.httpx, "Client") as client:
        _CONSTRUCTORS[name]()

    client.assert_called_once()
    options = client.call_args.kwargs
    assert {key: options[key] for key in _POSTURE} == _POSTURE
    limits = options["limits"]
    assert (limits.max_connections, limits.max_keepalive_connections) == (1, 0)
    assert options.get("transport") is None
    assert set(options) <= {*_POSTURE, "limits", "transport", *_OWN_OPTIONS}


def test_a_given_transport_reaches_the_client() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200))

    with credentials.itunes_search_client(7, transport=transport) as client:
        assert client.get("https://itunes.apple.com/search").status_code == 200
