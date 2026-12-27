"""Seeded damage to one outside service's answer, for the short campaigns.

`FAILED_ANSWERS` are the ways a service does not answer at all, and
`mutated` changes one well-formed answer at a few random places. The invisible
characters of #2581 are left out until that issue is fixed.
"""

from __future__ import annotations

import copy
import json
import random
from collections.abc import Callable, Iterator
from typing import Any

import httpx

Handler = Callable[[httpx.Request], httpx.Response]

_VALUES: tuple[object, ...] = (
    None,
    True,
    0,
    -1,
    1.5,
    2**70,
    "",
    " ",
    "\x00",
    "a\x00b",
    "\ud800",
    "\u202e x",
    "a" * 5_000,
    "a" * 70_000,
    [],
    {},
    [[]],
    [None],
    [{"name": None}],
    {"value": None},
    "2020-13-45",
    "+10000-01-01",
    "\u0662\u0660\u0662\u0660",
    "<p>" * 50,
    "&#xD800;",
    "&#99999999999;",
    "978030640615X",
    "1e999999999",
    "NaN",
    "http://[::1",
    "//x",
    "e\u0301" * 50,
)


def _json(body: bytes, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"content-type": "application/json"}
        | {name.replace("_", "-"): value for name, value in headers.items()},
        content=body,
    )


class _CutShort(httpx.SyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __iter__(self) -> Iterator[bytes]:
        yield self._body[: len(self._body) // 2]
        raise httpx.ReadError("connection lost")


def _refused(_body: bytes) -> httpx.Response:
    raise httpx.ConnectError("refused")


def redirect(location: str) -> httpx.Response:
    return httpx.Response(302, headers={"location": location})


def _redirected(location: str) -> Callable[[bytes], httpx.Response]:
    return lambda _body: redirect(location)


# A redirect that names no address httpx can build (#2583).
UNUSABLE_REDIRECTS = {
    "data": "data:text/html,x",
    "script": "javascript:x",
    "label": "https://xn--/",
}

# Each takes the body the service would have sent.
FAILED_ANSWERS: dict[str, Callable[[bytes], httpx.Response]] = {
    "refused": _refused,
    "cut_short": lambda body: httpx.Response(
        200, headers={"content-type": "application/json"}, stream=_CutShort(body)
    ),
    "half": lambda body: _json(body[: len(body) // 2]),
    "empty": lambda _body: _json(b""),
    "page": lambda _body: httpx.Response(200, html="<html>Maintenance</html>"),
    "deep": lambda _body: _json(b"[" * 200_000),
    "busy": lambda _body: _json(b"{}", 429, retry_after="9" * 65),
    "down": lambda _body: _json(b'{"error":"down"}', 503, retry_after="soon"),
    "broken": lambda body: _json(body, 500),
    **{
        f"redirect_{name}": _redirected(location)
        for name, location in UNUSABLE_REDIRECTS.items()
    },
}


def mutated(rng: random.Random, answer: object) -> Any:
    """A copy of a decoded answer, changed at one to four random places."""
    changed: Any = copy.deepcopy(answer)
    for _ in range(rng.choice((1, 1, 2, 4))):
        node = changed
        while type(node) in (dict, list) and node:
            key = (
                rng.choice(list(node))
                if type(node) is dict
                else rng.randrange(len(node))
            )
            value = node[key]
            if type(value) in (dict, list) and value and rng.random() < 0.7:
                node = value
                continue
            change = rng.randrange(6)
            if change == 0 and type(node) is dict:
                del node[key]
            elif change == 1 and type(node) is list:
                node.extend(copy.deepcopy(value) for _ in range(rng.choice((1, 40))))
            elif change == 2:
                node[key] = [value]
            elif change == 3 and type(value) is str:
                half = len(value) // 2
                node[key] = value[:half] + rng.choice("\x00\ud83d\n\x85") + value[half:]
            else:
                node[key] = copy.deepcopy(rng.choice(_VALUES))
            break
    return changed


def json_answer(answer: object) -> httpx.Response:
    return _json(json.dumps(answer).encode())


def failing(clean: Callable[[httpx.Request], object], kind: str) -> Handler:
    """A service that fails every request in one way."""
    return lambda request: FAILED_ANSWERS[kind](json.dumps(clean(request)).encode())


def mutating(clean: Callable[[httpx.Request], object], rng: random.Random) -> Handler:
    """A service that damages about two of every three answers."""
    return lambda request: json_answer(
        mutated(rng, clean(request)) if rng.random() < 0.65 else clean(request)
    )
