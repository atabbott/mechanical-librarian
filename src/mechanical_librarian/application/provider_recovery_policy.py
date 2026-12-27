"""One recovery classification for initial reports and retry observations."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from mechanical_librarian.domain.failure_diagnostics import FailureCategory
from mechanical_librarian.domain.metadata_report import (
    ProviderObservation,
    ProviderStatus,
)
from mechanical_librarian.domain.provider_recovery import (
    MAX_RECOVERY_DELAY,
    MAX_TIMESTAMP,
)

_PACIFIC = ZoneInfo("America/Los_Angeles")
_BURST_DELAYS = {"google_books": 100, "hardcover": 60}
_DAILY_RESET_ZONES: dict[str, timezone | ZoneInfo] = {
    "google_books": _PACIFIC,
    "hardcover": timezone.utc,
}


def provider_recovery_decision(
    observation: ProviderObservation,
    *,
    now: int,
    google_burst_remaining: Callable[[], int | None] | None = None,
    retry_after_remaining: Callable[[str], int | None] | None = None,
) -> tuple[str, int | None] | None:
    """Return one closed failure and delay from durable provider evidence.

    A lane the adapter's own fault failed is no evidence about the provider and
    is never retried, since it fails the same way each time (#1498).
    A generic rate limit takes the wait the source itself asked for, read from
    the same process-local pacer that recorded its `Retry-After`; an
    unavailable source takes the wait its 503 asked for. `retry_after_remaining`
    reads the hold by kind, so a 429's hold never schedules a 503 and a 503's
    never schedules a rate limit. Its "quota_exhausted" kind is the hold a
    spent daily quota set on every request: a lookup that hold kept from
    sending anything waits for the same reset (#2652). So does the lookup that
    met the spent quota; once the hold is gone it waits for the reset after it
    asked the source, however late it is read (#2814).
    """
    if type(now) is not int or not 0 <= now <= MAX_TIMESTAMP:
        raise ValueError("provider recovery observation is invalid")
    lanes = tuple(lane for lane in observation.lanes if not adapter_faulted(lane))
    statuses = (
        *(
            ()
            if observation.lanes and adapter_faulted(observation)
            else (observation.status,)
        ),
        *(lane.status for lane in lanes),
    )
    if ProviderStatus.AUTHENTICATION in statuses:
        return "authentication", None
    if ProviderStatus.AUTHORIZATION in statuses:
        return "authorization", None
    if ProviderStatus.RATE_LIMITED in statuses:
        diagnostics = tuple(
            diagnostic
            for part in (observation, *observation.lanes)
            for diagnostic in getattr(part, "diagnostics", ())
        )
        categories = {diagnostic.category for diagnostic in diagnostics}
        specific = categories & {
            FailureCategory.BURST_THROTTLE,
            FailureCategory.DAILY_QUOTA_EXHAUSTED,
        }
        generic = FailureCategory.QUOTA_RATE_LIMIT in categories
        authority = getattr(observation, "authority", None)
        # A rate limit the source itself sent says whether it can be retried.
        # Without one, the lookup was held, and so waits for a held quota even
        # when a sibling lane was answered before the hold (#2652).
        answered = any(
            diagnostic.category is FailureCategory.QUOTA_RATE_LIMIT
            and diagnostic.retryable is not None
            for diagnostic in diagnostics
        )
        if not specific and not answered:
            quota = _held(retry_after_remaining, "quota_exhausted")
            if quota is not None:
                return "quota_exhausted", quota
        # The reader belongs to the same composed Google pacer. A generic
        # *physical* 429 must keep its precedence; an entirely undispatched
        # observation may inherit only that trusted process-local window.
        if authority == "google_books" and google_burst_remaining is not None:
            accounting = observation.request_accounting
            inherited = (
                not specific
                and accounting.logical_requests > 0
                and accounting.initial_dispatches == 0
                and accounting.retry_dispatches == 0
                and accounting.undispatched_incomplete > 0
                and all(status is ProviderStatus.RATE_LIMITED for status in statuses)
            )
            if (
                inherited
                or not generic
                and specific == {FailureCategory.BURST_THROTTLE}
            ):
                remaining = google_burst_remaining()
                if remaining is not None:
                    return "burst_throttled", max(1, remaining)
        if not generic and specific == {FailureCategory.BURST_THROTTLE}:
            delay = _BURST_DELAYS.get(authority or "")
            return (
                ("burst_throttled", delay)
                if delay is not None
                else _generic_rate_limit(retry_after_remaining)
            )
        if not generic and specific == {FailureCategory.DAILY_QUOTA_EXHAUSTED}:
            zone = _DAILY_RESET_ZONES.get(authority or "")
            if zone is None:
                return _generic_rate_limit(retry_after_remaining)
            return "quota_exhausted", _held(
                retry_after_remaining, "quota_exhausted"
            ) or _daily_reset(observation.accessed_at, now, zone)
        return _generic_rate_limit(retry_after_remaining)
    if ProviderStatus.UNAVAILABLE in statuses:
        return "transient", _held(retry_after_remaining, "transient")
    if ProviderStatus.INCOMPLETE in statuses:
        return "transient", None
    return None


def _generic_rate_limit(
    retry_after_remaining: Callable[[str], int | None] | None,
) -> tuple[str, int | None]:
    return "rate_limited", _held(retry_after_remaining, "rate_limited")


def _held(
    retry_after_remaining: Callable[[str], int | None] | None, kind: str
) -> int | None:
    remaining = None if retry_after_remaining is None else retry_after_remaining(kind)
    longest = MAX_RECOVERY_DELAY if kind == "quota_exhausted" else 86_400
    return remaining if type(remaining) is int and 1 <= remaining <= longest else None


def adapter_faulted(value: object) -> bool:
    """Whether an observation or lane carries the adapter-fault diagnostic."""
    return any(
        diagnostic.category is FailureCategory.ADAPTER_FAULT
        for diagnostic in getattr(value, "diagnostics", ())
    )


def _daily_reset(accessed_at: str | None, now: int, zone: timezone | ZoneInfo) -> int:
    asked = (
        now
        if accessed_at is None
        else min(now, int(datetime.fromisoformat(accessed_at).timestamp()))
    )
    return max(1, asked + _next_midnight(asked, zone) - now)


def _next_midnight(now: int, zone: timezone | ZoneInfo) -> int:
    local = datetime.fromtimestamp(now, tz=zone)
    reset = datetime.combine(local.date() + timedelta(days=1), time.min, tzinfo=zone)
    delay = int(reset.timestamp()) - now
    if not 1 <= delay <= 90_000:
        raise ValueError("provider recovery reset is invalid")
    return delay


__all__ = ["adapter_faulted", "provider_recovery_decision"]
