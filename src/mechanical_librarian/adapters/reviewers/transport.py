"""The bounded HTTPS exchange every reviewer adapter makes (ADR-0062, ADR-0109 s4).

One fixed origin, the adapter's own headers, no redirects, no proxy or base
URL from the environment, one connection, bounded response reads and one
shared deadline per public call; one attempt, never a retry. A question is
sent only through `completion`, which opens its charge first (ADR-0120);
every other request is a lookup. Failures are the
closed, value-free `OpenRouterReviewerError` codes, which are engine-neutral
despite their name.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass

import httpx

from mechanical_librarian.application.cover_taste_contract import (
    TasteChargeUnknownError,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterFailure,
    OpenRouterReviewerError,
    QuestionCharge,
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
# httpcore's trace event once the request body is written (`_trace.py`
# prefixes the logger's last name, `http11`, to the step and its phase).
_BODY_SENT = "http11.send_request_body.complete"
# The reads that fail after a request was written, for a transport that
# reports no trace events (httpx.MockTransport, #2189).
_READ_AFTER_SEND = (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError)
# What a status means when no recogniser names the refusal; any other 4xx is
# the service's own refusal, and anything else is a transport fault (#2279).
_STATUS_FAILURES: dict[int, OpenRouterFailure] = {
    401: "invalid_key",
    403: "invalid_key",
    402: "quota_exhausted",
    404: "model_unavailable",
    429: "rate_limited",
}


@dataclass(slots=True)
class _Reached:
    """How far a completion got: handed to httpx, and the status it was
    answered with, which decide its settlement."""

    handed: bool = False
    status: int | None = None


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
        self, path: str, maximum: int, deadline: float
    ) -> dict[str, object]:
        """One lookup's GET and its body as a JSON object; it sends no
        question, so it is never charged."""
        body = bytearray()
        self.exchange("GET", path, maximum, deadline, body.extend)
        try:
            value = json.loads(bytes(body).decode("utf-8", "strict"))
            if type(value) is not dict:
                raise ValueError
            return value
        except (UnicodeError, ValueError, RecursionError) as error:
            raise OpenRouterReviewerError("malformed_response") from error

    def completion(
        self,
        path: str,
        maximum: int,
        deadline: float,
        json_body: dict[str, object],
        *,
        worst_case: int | None,
        charge: QuestionCharge,
        usage: Callable[[dict[str, object]], int | None],
        phase_seconds: float | None = None,
        sent: Callable[[], object] | None = None,
        taste: bool = False,
    ) -> dict[str, object]:
        """The one place a question is sent (ADR-0120): its charge is opened
        just before, and settled once from the 200 body's `usage`, read
        before the caller looks at the answer.

        A question refused before it reached httpx, unable to connect, or
        refused with a 4xx other than 408 is released; every other outcome
        is settled, at the reported cost or as unconfirmed. The time `open`
        takes is added to the deadline. A `taste` completion that may have
        been charged without a readable answer raises
        `TasteChargeUnknownError` instead of a provider failure.
        """
        reached = _Reached()
        cost: int | None = None
        released = False
        opened = False
        try:
            if deadline - self._monotonic() <= 0:
                raise OpenRouterReviewerError("timed_out")
            started = self._monotonic()
            charge.open(worst_case)
            opened = True
            deadline += max(0.0, self._monotonic() - started)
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
                    on_sent=sent,
                    reached=reached,
                )
            except OpenRouterReviewerError as error:
                status = reached.status
                released = (
                    not reached.handed
                    or isinstance(error.__cause__, _UNSENT)
                    or (status is not None and 400 <= status < 500 and status != 408)
                )
                raise
            try:
                response = json.loads(bytes(body).decode("utf-8", "strict"))
            except (UnicodeError, ValueError, RecursionError):
                response = None
            if type(response) is not dict:
                raise OpenRouterReviewerError("malformed_response")
            cost = usage(response)
            return response
        except OpenRouterReviewerError as error:
            # Only a failure to connect proves nothing was sent; any other
            # transport loss may follow a request the provider charges for,
            # and a 200 whose body cannot be read reports no usage.
            if taste and (
                reached.status == 200
                or error.code == "timed_out"
                or (
                    error.code == "unreachable"
                    and not isinstance(error.__cause__, _UNSENT)
                )
            ):
                raise TasteChargeUnknownError("taste outcome unknown") from None
            raise
        finally:
            if opened and released:
                charge.release()
            elif opened:
                charge.settle(cost)

    def exchange(
        self,
        method: str,
        path: str,
        maximum: int | None,
        deadline: float,
        consume: Callable[[bytes], object],
        json_body: dict[str, object] | None = None,
        phase_seconds: float | None = None,
        *,
        on_sent: Callable[[], object] | None = None,
        reached: _Reached | None = None,
    ) -> None:
        """One request and its bounded response.

        `reached` records that the request was handed to httpx and the
        status it was answered with. `on_sent` runs
        at most once, when the request has gone to the provider: once its
        body is written, or, for a transport that reports no trace events,
        when a response or a read failure shows it was. It never runs for a
        request that could not be sent: past the deadline, unable to
        connect, or failing while it was being written. The time it takes
        is added to the deadline, so a slow count cannot turn an answer into
        a timeout. It must not raise.
        """
        remaining = deadline - self._monotonic()
        if remaining <= 0:
            raise OpenRouterReviewerError("timed_out")
        traced: list[str] = []
        sent: list[bool] = []
        # The count is a database write that can wait on a busy store; that
        # wait is not the provider's, so it never spends the answer's
        # deadline (#2189). httpx bounds each network step on its own.
        until = [deadline]

        def mark_sent() -> None:
            if on_sent is not None and not sent:
                sent.append(True)
                started = self._monotonic()
                on_sent()
                until[0] += max(0.0, self._monotonic() - started)

        def trace(event: str, _info: object) -> None:
            traced.append(event)
            if event == _BODY_SENT:
                mark_sent()

        if reached is not None:
            reached.handed = True
        try:
            with self._client.stream(
                method,
                path,
                json=json_body,
                # Each phase keeps its own bound, never past the shared deadline.
                timeout=httpx.Timeout(
                    min(phase_seconds or self.timeout_seconds, remaining)
                ),
                extensions=None if on_sent is None else {"trace": trace},
            ) as response:
                # Without trace events, a response of any status answers a
                # sent request. With them, only the written body counts: the
                # provider can answer early a request whose body failed.
                if not traced:
                    mark_sent()
                if reached is not None:
                    reached.status = response.status_code
                if response.is_redirect:
                    raise OpenRouterReviewerError("transport")
                if response.status_code != 200:
                    raise OpenRouterReviewerError(self._refused(response, until[0]))
                for chunk in self._chunks(response, maximum, until[0]):
                    consume(chunk)
        except OpenRouterReviewerError:
            raise
        except httpx.HTTPError as error:
            if not traced and isinstance(error, _READ_AFTER_SEND):
                mark_sent()
            raise OpenRouterReviewerError(
                "timed_out" if self._monotonic() >= until[0] else "unreachable"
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
