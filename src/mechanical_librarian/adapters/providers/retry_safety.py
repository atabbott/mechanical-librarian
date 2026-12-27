"""Small safety primitives shared by provider-local retry loops."""

from __future__ import annotations

import errno
import math
import socket
import ssl
import threading
import time
from dataclasses import fields
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Callable, TypeVar

import httpcore
import httpx

from mechanical_librarian.domain.metadata_report import (
    ProviderRequestAccounting,
    ProviderStatus,
)

_SAFE_OS_ERRNOS = frozenset(
    {
        errno.ECONNABORTED,
        errno.ECONNREFUSED,
        errno.ECONNRESET,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.EPIPE,
        errno.ETIMEDOUT,
    }
)


_Result = TypeVar("_Result")


_MAX_PACING_COST = 10

IN_REQUEST_RETRY_AFTER_SECONDS = 60
"""The longest `Retry-After` a request waits out before asking again."""

_MAX_RETRY_AFTER_SECONDS = 86_400
# The failures a source's `Retry-After` can be held for: a 429's and a 503's.
_RETRY_AFTER_KINDS = frozenset({"rate_limited", "transient"})
# A Pacific day is 25 hours long when daylight saving ends.
_MAX_QUOTA_HOLD_SECONDS = 90_000
# A lookup held just before the reset is judged just after it.
_QUOTA_HOLD_GRACE_SECONDS = 120


def _pacing_cost(cost: int) -> int:
    if type(cost) is not int or not 1 <= cost <= _MAX_PACING_COST:
        raise ValueError("provider pacing cost is invalid")
    return cost


class ProviderRequestPacer:
    """Serialize request starts behind one shared provider-authority clock.

    A request of cost n holds the next start for n intervals, so a source
    that counts some requests as several (Hardcover counts each top-level
    GraphQL field) is asked no faster than its per-minute limit allows.
    """

    def __init__(
        self,
        minimum_interval_seconds: float = 1.0,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if (
            type(minimum_interval_seconds) not in {int, float}
            or isinstance(minimum_interval_seconds, bool)
            or not 0 < minimum_interval_seconds <= 60
        ):
            raise ValueError("provider pacing interval is invalid")
        self._minimum_interval_seconds = float(minimum_interval_seconds)
        self._clock = clock
        self._sleep = sleep
        self._next_start: float | None = None
        self._burst_until: float | None = None
        self._quota_until: float | None = None
        self._retry_after_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def note_retry_after(self, seconds: float, *, kind: str) -> None:
        """Remember how long the source last asked to be left alone.

        `kind` names the failure the source answered with: "rate_limited" for
        a 429, "transient" for a 503, so recovery gives each hold only to a
        failure of its own kind. Only recovery reads this; it never holds a
        request start. The source's newest answer of a kind replaces the
        earlier one, as `Retry-After` belongs to the response it came with.
        """
        if (
            kind not in _RETRY_AFTER_KINDS
            or type(seconds) not in {int, float}
            or isinstance(seconds, bool)
            or not 0 < seconds <= _MAX_RETRY_AFTER_SECONDS
        ):
            raise ValueError("provider retry-after hold is invalid")
        with self._lock:
            self._retry_after_until[kind] = self._clock() + seconds

    def clear_retry_after(self, kind: str | None = None) -> None:
        """Forget the hold of `kind`, or every hold when `kind` is None.

        A later answer that names no long wait, or a response that succeeds,
        leaves recovery on its own schedule.
        """
        if kind is not None and kind not in _RETRY_AFTER_KINDS:
            raise ValueError("provider retry-after hold is invalid")
        with self._lock:
            if kind is None:
                self._retry_after_until.clear()
            else:
                self._retry_after_until.pop(kind, None)

    def retry_after_remaining(self, kind: str) -> int | None:
        """Return whole seconds left on the hold of `kind`, or None.

        "quota_exhausted" reads the daily hold `hold_quota` set. For two
        minutes after it ends it reads as one second, so a lookup it stopped is
        still known to have waited for the quota, unless a burst holds the
        source by then.
        """
        if kind not in _RETRY_AFTER_KINDS | {"quota_exhausted"}:
            raise ValueError("provider retry-after hold is invalid")
        with self._lock:
            until = (
                self._quota_until
                if kind == "quota_exhausted"
                else self._retry_after_until.get(kind)
            )
            if until is None:
                return None
            now = self._clock()
            left = until - now
            if kind == "quota_exhausted" and -_QUOTA_HOLD_GRACE_SECONDS < left <= 0:
                burst = self._burst_until is not None and now < self._burst_until
                return None if burst else 1
            remaining = math.ceil(left)
            return remaining if remaining >= 1 else None

    def hold_burst(self, seconds: float) -> None:
        """Extend an observed burst window; only an actual response may arm it."""
        if type(seconds) not in {int, float} or not 0 < seconds <= 100:
            raise ValueError("provider burst window is invalid")
        with self._lock:
            self._burst_until = max(self._burst_until or 0.0, self._clock() + seconds)

    def hold_quota(self, seconds: float) -> None:
        """Hold every request start until the source's daily quota renews.

        Only the source's own answer that its daily quota is spent may arm it
        (#2652). A request already admitted may finish, and its answer neither
        ends nor shortens the hold.
        """
        if (
            type(seconds) not in {int, float}
            or not 0 < seconds <= _MAX_QUOTA_HOLD_SECONDS
        ):
            raise ValueError("provider quota hold is invalid")
        with self._lock:
            self._quota_until = max(self._quota_until or 0.0, self._clock() + seconds)

    def remaining_burst(self) -> int | None:
        """Distinguish an unknown window from a known, possibly expired one."""
        with self._lock:
            return (
                None
                if self._burst_until is None
                else max(0, math.ceil(self._burst_until - self._clock()))
            )

    def wait(self, deadline: float | None = None, *, cost: int = 1) -> bool:
        cost = _pacing_cost(cost)
        with self._lock:
            now = self._clock()
            if self._quota_until is not None and now < self._quota_until:
                raise ProviderFailure(
                    ProviderStatus.RATE_LIMITED,
                    category="shared_quota_exhausted",
                    retry_after=math.ceil(self._quota_until - now),
                )
            if self._burst_until is not None and now < self._burst_until:
                raise ProviderFailure(
                    ProviderStatus.RATE_LIMITED,
                    category="shared_burst_throttled",
                    retry_after=math.ceil(self._burst_until - now),
                )
            delay = (
                0.0 if self._next_start is None else max(0.0, self._next_start - now)
            )
            if deadline is not None and now + delay >= deadline:
                return False
            if delay:
                self._sleep(delay)
            now = self._clock()
            if deadline is not None and now >= deadline:
                return False
            self._next_start = now + self._minimum_interval_seconds * cost
            return True


def pacer_retry_after(pacers: object) -> Callable[[str, str], int | None]:
    """Read, by adapter name and kind, the `Retry-After` hold on one set of pacers.

    `pacers` is a dataclass with one optional pacer field per adapter. An
    adapter with no such field, or no pacer, has no hold.
    """
    names = frozenset(field.name for field in fields(pacers))  # type: ignore[arg-type]

    def remaining(adapter: str, kind: str) -> int | None:
        pacer = getattr(pacers, adapter) if adapter in names else None
        return (
            pacer.retry_after_remaining(kind)
            if isinstance(pacer, ProviderRequestPacer)
            else None
        )

    return remaining


class _DiscoveryRequestLedger:
    """Keep one provider observation's semantically identical lane work private.

    The key deliberately contains only provider-controlled request semantics.  It
    never retains local references, credentials, raw response content, or the
    caller's lane identity.  Values are immutable provider observations, so a
    later lane can only replay the exact completed result.
    """

    def __init__(self, authority: str, revision: str) -> None:
        self._authority = authority
        self._revision = revision
        self._completed: dict[tuple[object, ...], object] = {}
        self._pending: set[tuple[object, ...]] = set()
        self._registered: dict[tuple[object, ...], int] = {}
        self._unresolved: dict[tuple[object, ...], int] = {}
        self.logical = 0
        self.initial = 0
        self.replays = 0
        self.undispatched_incomplete = 0
        self.retry_dispatches = 0

    def dispatch(self, *, retry: bool) -> None:
        if retry:
            self.retry_dispatches += 1
        else:
            self.initial += 1

    def _key(
        self,
        *,
        kind: str,
        matched_family: str | None,
        title: str | None,
        authors: tuple[str, ...],
        projection: str,
    ) -> tuple[object, ...]:
        # ISBN and work requests have different canonical arguments.  Sorting
        # author names matches the providers' set-like discovery contract while
        # retaining the explicit operation discriminator.
        return (
            self._authority,
            self._revision,
            kind,
            projection,
            matched_family if kind == "isbn" else None,
            title if kind == "work" else None,
            tuple(sorted(authors)) if kind == "work" else (),
        )

    def register(self, **arguments: object) -> None:
        self._register(self._key(**arguments))  # type: ignore[arg-type]

    def _register(self, key: tuple[object, ...]) -> None:
        self.logical += 1
        self._registered[key] = self._registered.get(key, 0) + 1
        self._unresolved[key] = self._unresolved.get(key, 0) + 1
        if key not in self._completed:
            self._pending.add(key)

    def allows_retry(self, attempts: int, ceiling: int) -> bool:
        return attempts + len(self._pending) < ceiling

    def _resolve_occurrence(self, key: tuple[object, ...]) -> None:
        pending = self._unresolved.get(key, 0)
        if pending < 1:
            raise RuntimeError("request occurrence is not registered")
        if pending == 1:
            del self._unresolved[key]
        else:
            self._unresolved[key] = pending - 1

    def register_detail(self, identity: str) -> None:
        self._register((self._authority, self._revision, "detail", identity))

    def suppress(
        self,
        *,
        kind: str,
        matched_family: str | None,
        title: str | None,
        authors: tuple[str, ...],
        projection: str,
    ) -> None:
        """Remove planned lookup work that an admitted sibling made unnecessary."""
        key = self._key(
            kind=kind,
            matched_family=matched_family,
            title=title,
            authors=authors,
            projection=projection,
        )
        unresolved = self._unresolved.pop(key, 0)
        if unresolved < 1 or key in self._completed:
            raise RuntimeError("provider request suppression is invalid")
        self.logical -= unresolved
        registered = self._registered[key] - unresolved
        if registered:
            self._registered[key] = registered
        else:
            del self._registered[key]
        self._pending.discard(key)

    def begin_detail(self, identity: str) -> None:
        """Reserve compatibility for the detail dispatch boundary."""
        self._pending.discard((self._authority, self._revision, "detail", identity))

    def resolve(
        self,
        *,
        kind: str,
        matched_family: str | None,
        title: str | None,
        authors: tuple[str, ...],
        projection: str,
        execute: Callable[[], _Result],
    ) -> tuple[_Result, bool]:
        key = self._key(
            kind=kind,
            matched_family=matched_family,
            title=title,
            authors=authors,
            projection=projection,
        )
        if self._unresolved.get(key, 0) == 0:
            self._register(key)
        self._resolve_occurrence(key)
        completed = self._completed.get(key)
        if completed is not None:
            self.replays += 1
            return completed, True  # type: ignore[return-value]
        self._pending.discard(key)
        initial_before = self.initial
        result = execute()
        self._completed[key] = result
        if self.initial == initial_before:
            self.undispatched_incomplete += 1
        return result, False

    def resolve_detail(
        self, identity: str, *, execute: Callable[[], _Result]
    ) -> tuple[_Result, bool]:
        key = (self._authority, self._revision, "detail", identity)
        if self._unresolved.get(key, 0) == 0:
            self._register(key)
        self._resolve_occurrence(key)
        completed = self._completed.get(key)
        if completed is not None:
            self.replays += 1
            return completed, True  # type: ignore[return-value]
        self._pending.discard(key)
        initial_before = self.initial
        try:
            result = execute()
        finally:
            if self.initial == initial_before:
                self.undispatched_incomplete += 1
        self._completed[key] = result
        return result, False

    def finalize_pending_details(self) -> None:
        """Close reserved detail work that a terminal sibling prevents sending."""
        details = tuple(sorted(key for key in self._unresolved if key[2] == "detail"))
        self._pending.difference_update(details)
        self.undispatched_incomplete += sum(
            self._unresolved.pop(key) for key in details
        )

    def accounting(self) -> ProviderRequestAccounting:
        """Return closed aggregate-safe request accounting, never request data."""
        return ProviderRequestAccounting(
            logical_requests=self.logical,
            initial_dispatches=self.initial,
            retry_dispatches=self.retry_dispatches,
            replays=self.replays,
            undispatched_incomplete=self.undispatched_incomplete,
        )


class ProviderFailure(Exception):
    """One provider dispatch's terminal outcome, carried out of its retry loop.

    Each metadata adapter raises and catches this locally.  The identity is
    shared so the three adapters cannot drift on what a provider failure
    carries; which statuses, categories and bounds an adapter attaches to it
    remain that adapter's own and are unchanged.
    """

    def __init__(
        self,
        status: ProviderStatus,
        *,
        category: str = "provider_failure",
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(status.value)
        self.status = status
        self.category = category
        self.retryable = retryable
        self.retry_after = retry_after


def hold_spent_quota(
    pacer: ProviderRequestPacer | None, failure: ProviderFailure
) -> None:
    """Hold the source's pacer when its answer says the daily quota is spent."""
    if (
        pacer is not None
        and failure.category == "quota_exhausted"
        and failure.retry_after is not None
    ):
        pacer.hold_quota(failure.retry_after)


def transient_transport_failure(error: BaseException) -> str | None:
    """Classify only transport failures whose types prove transientness."""

    causes = _bounded_cause_chain(error)
    if causes is None or any(isinstance(cause, ssl.SSLError) for cause in causes):
        return None
    if type(error) is httpx.ConnectTimeout:
        return "transport_connect_timeout"
    if type(error) is httpx.ReadTimeout:
        return "transport_read_timeout"
    typed: dict[type[BaseException], str] = {
        httpx.ConnectError: "transport_connect_error",
        httpx.ReadError: "transport_read_error",
        httpx.WriteError: "transport_write_error",
        httpx.RemoteProtocolError: "transport_remote_protocol_error",
    }
    category = typed.get(type(error))
    if category is None:
        return None
    if type(error) is httpx.RemoteProtocolError and any(
        type(cause) is httpcore.RemoteProtocolError for cause in causes
    ):
        return category
    return category if any(_is_safe_cause(cause) for cause in causes) else None


def retry_after_seconds(value: str | None, *, now: float) -> float | None:
    """Return a valid `Retry-After` delay, clamped to one day.

    The value is ASCII digits or a canonical HTTP-date; a date is rounded up
    to whole seconds so the source is never asked early. A wait longer than a
    day reads as a day, so the source is still left alone rather than asked
    again within seconds (#2432). A date earlier than now, or anything
    malformed, names no delay.
    """

    if value is None or type(value) is not str or len(value) > 64:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    if normalized.isascii() and normalized.isdigit():
        # A long run of digits is a wait past a day whatever its value; the
        # 64-character bound above keeps the conversion small.
        return float(min(int(normalized), _MAX_RETRY_AFTER_SECONDS))
    try:
        parsed = datetime.strptime(normalized, "%a, %d %b %Y %H:%M:%S GMT").replace(
            tzinfo=timezone.utc
        )
        if format_datetime(parsed, usegmt=True) != normalized:
            return None
        remaining = parsed.timestamp() - now
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(remaining) or remaining < 0.0:
        return None
    rounded = math.ceil(remaining)
    return float(min(rounded, _MAX_RETRY_AFTER_SECONDS))


def bounded_attempt_elapsed(started: float, finished: float) -> float:
    """Normalize attempt timing to the fixed provider horizon."""

    elapsed = finished - started
    if not math.isfinite(elapsed) or elapsed <= 0.0:
        return 0.0
    return min(elapsed, 60.0)


def _bounded_cause_chain(
    error: BaseException,
) -> tuple[BaseException, ...] | None:
    """Return a short, complete cause chain or reject ambiguous nesting.

    The HTTP client re-raises a socket or TLS error `from None`, so an error
    with no declared cause is followed through its context (#2726).
    """

    seen = {id(error)}
    current = error.__cause__ or error.__context__
    causes: list[BaseException] = []
    for _ in range(4):
        if current is None:
            return tuple(causes)
        if id(current) in seen:
            return None
        seen.add(id(current))
        causes.append(current)
        current = current.__cause__ or current.__context__
    return None if current is not None else tuple(causes)


def _is_safe_cause(cause: BaseException) -> bool:
    if type(cause) is socket.gaierror:
        return (
            cause.errno == socket.EAI_AGAIN if socket.EAI_AGAIN is not None else False
        )
    if isinstance(
        cause,
        (ConnectionAbortedError, ConnectionResetError, BrokenPipeError),
    ):
        return True
    if type(cause) is TimeoutError:
        return True
    return isinstance(cause, OSError) and cause.errno in _SAFE_OS_ERRNOS


__all__ = [
    "_DiscoveryRequestLedger",
    "ProviderFailure",
    "bounded_attempt_elapsed",
    "hold_spent_quota",
    "pacer_retry_after",
    "IN_REQUEST_RETRY_AFTER_SECONDS",
    "retry_after_seconds",
    "transient_transport_failure",
]
