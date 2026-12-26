"""The bounded HTTPS exchange every reviewer adapter makes (ADR-0062, ADR-0109 s4).

One fixed origin, the adapter's own headers, no redirects, no proxy or base
URL from the environment, one connection, bounded response reads and one
shared deadline per public call; one attempt, never a retry. Failures are the
closed, value-free `OpenRouterReviewerError` codes, which are engine-neutral
despite their name.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping

import httpx

from mechanical_librarian.application.cover_taste_contract import (
    TasteChargeUnknownError,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterFailure,
    OpenRouterReviewerError,
)

# Transport failures raised before a request could reach the provider.
_UNSENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
)
# Recognise a provider's documented refusal from a non-200 status and its
# body, read up to the paired bound; the provider's words never leave the
# recogniser.
Refusal = tuple[int, Callable[[int, bytes], OpenRouterFailure | None]]
# What a status means when no recogniser names the refusal; any other 4xx is
# the service's own refusal, and anything else is a transport fault (#2279).
_STATUS_FAILURES: dict[int, OpenRouterFailure] = {
    401: "invalid_key",
    403: "invalid_key",
    402: "quota_exhausted",
    404: "model_unavailable",
    429: "rate_limited",
}


def error_object(body: bytes) -> dict[str, object] | None:
    """The `error` object of a refusal body, or None when it has none."""
    try:
        value = json.loads(body.decode("utf-8", "strict"))
    except (UnicodeError, ValueError, RecursionError):
        return None
    error = value.get("error") if type(value) is dict else None
    return error if type(error) is dict else None


class BoundedTransport:
    """One adapter's client: its origin and headers, and the exchange."""

    def __init__(
        self,
        origin: str,
        headers: Mapping[str, str],
        *,
        transport: httpx.BaseTransport | None,
        timeout_seconds: float,
        refusal: Refusal | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self._refusal = refusal
        self._monotonic = monotonic
        self._client = httpx.Client(
            base_url=origin,
            headers=dict(headers),
            follow_redirects=False,
            trust_env=False,
            timeout=timeout_seconds,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def deadline(self) -> float:
        # One budget per public call: every exchange it makes shares it.
        return self._monotonic() + self.timeout_seconds

    def json_request(
        self,
        method: str,
        path: str,
        maximum: int,
        deadline: float,
        *,
        json_body: dict[str, object] | None = None,
        phase_seconds: float | None = None,
    ) -> dict[str, object]:
        body = bytearray()
        self.exchange(
            method, path, maximum, deadline, body.extend, json_body, phase_seconds
        )
        try:
            value = json.loads(bytes(body).decode("utf-8", "strict"))
            if type(value) is not dict:
                raise ValueError
            return value
        except (UnicodeError, ValueError, RecursionError) as error:
            raise OpenRouterReviewerError("malformed_response") from error

    def charged_request(
        self,
        path: str,
        maximum: int,
        deadline: float,
        json_body: dict[str, object],
        phase_seconds: float,
    ) -> dict[str, object]:
        """One taste completion's exchange: its 200 body as a JSON object.

        A completion that times out after it was sent, or whose 200 body
        cannot be read, may still be charged, so it raises
        `TasteChargeUnknownError` instead of a provider failure.
        """
        accepted: list[bool] = []
        body = bytearray()
        try:
            self.exchange(
                "POST",
                path,
                maximum,
                deadline,
                body.extend,
                json_body,
                phase_seconds,
                on_accepted=lambda: accepted.append(True),
            )
        except OpenRouterReviewerError as error:
            # Only a failure to connect proves nothing was sent; any other
            # transport loss may follow a request the provider charges for,
            # and a 200 whose body cannot be read reports no usage.
            unsent = isinstance(error.__cause__, _UNSENT)
            if (
                accepted
                or error.code == "timed_out"
                or (error.code == "unreachable" and not unsent)
            ):
                raise TasteChargeUnknownError("taste outcome unknown") from None
            raise
        try:
            response = json.loads(bytes(body).decode("utf-8", "strict"))
        except (UnicodeError, ValueError, RecursionError):
            raise TasteChargeUnknownError("taste outcome unknown") from None
        if type(response) is not dict:
            raise TasteChargeUnknownError("taste outcome unknown")
        return response

    def exchange(
        self,
        method: str,
        path: str,
        maximum: int | None,
        deadline: float,
        consume: Callable[[bytes], object],
        json_body: dict[str, object] | None = None,
        phase_seconds: float | None = None,
        on_accepted: Callable[[], object] | None = None,
    ) -> None:
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            raise OpenRouterReviewerError("timed_out")
        try:
            with self._client.stream(
                method,
                path,
                json=json_body,
                # Each phase keeps its own bound, never past the shared deadline.
                timeout=httpx.Timeout(
                    min(phase_seconds or self.timeout_seconds, remaining)
                ),
            ) as response:
                if response.is_redirect:
                    raise OpenRouterReviewerError("transport")
                if response.status_code != 200:
                    raise OpenRouterReviewerError(self._refused(response, deadline))
                if on_accepted is not None:
                    on_accepted()
                for chunk in self._chunks(response, maximum, deadline):
                    consume(chunk)
        except OpenRouterReviewerError:
            raise
        except httpx.HTTPError as error:
            raise OpenRouterReviewerError(
                "timed_out" if self._monotonic() >= deadline else "unreachable"
            ) from error
        except (httpx.InvalidURL, UnicodeError) as error:
            # A redirect that names no address, or a cookie the next request
            # cannot carry (#2583): httpx keeps neither under `HTTPError`.
            raise OpenRouterReviewerError("transport") from error

    def _refused(self, response: httpx.Response, deadline: float) -> OpenRouterFailure:
        """A non-200 answer's one code: the recogniser's, read from a body of
        at most its bound (a body that cannot be read is empty), else the
        status's."""
        status = response.status_code
        if self._refusal is not None:
            limit, recognise = self._refusal
            try:
                body = b"".join(self._chunks(response, limit, deadline))
            except (OpenRouterReviewerError, httpx.HTTPError):
                body = b""
            refused = recognise(status, body)
            if refused is not None:
                return refused
        if status in _STATUS_FAILURES:
            return _STATUS_FAILURES[status]
        return "request_refused" if 400 <= status < 500 else "transport"

    def _chunks(
        self, response: httpx.Response, maximum: int | None, deadline: float
    ) -> Iterator[bytes]:
        declared = response.headers.get("content-length")
        if declared is not None and (
            not declared.isascii() or not declared.isdecimal()
        ):
            raise OpenRouterReviewerError("malformed_response")
        if declared is not None and maximum is not None and int(declared) > maximum:
            raise OpenRouterReviewerError("response_too_large")
        total = 0
        for chunk in response.iter_bytes():
            if self._monotonic() >= deadline:
                raise OpenRouterReviewerError("timed_out")
            total += len(chunk)
            if maximum is not None and total > maximum:
                raise OpenRouterReviewerError("response_too_large")
            yield chunk
        # The end of the stream can itself arrive late, after the last bytes.
        if self._monotonic() >= deadline:
            raise OpenRouterReviewerError("timed_out")


__all__ = ["BoundedTransport", "Refusal", "error_object"]
