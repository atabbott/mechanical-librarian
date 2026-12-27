from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import cast
from zoneinfo import ZoneInfo

import pytest

from mechanical_librarian.application.provider_recovery_policy import (
    provider_recovery_decision,
)
from mechanical_librarian.domain.failure_diagnostics import (
    FailureCategory,
    FailureComponent,
    FailureDiagnostic,
    FailureStage,
)
from mechanical_librarian.domain.metadata_report import (
    ProviderObservation,
    ProviderStatus,
    provider_access_time,
)

_PACIFIC = ZoneInfo("America/Los_Angeles")


def _limited(
    authority: str | None, *categories: FailureCategory
) -> ProviderObservation:
    return ProviderObservation(
        "catalogue",
        ProviderStatus.RATE_LIMITED,
        authority=authority,
        diagnostics=tuple(
            FailureDiagnostic(
                category,
                FailureComponent.PROVIDER,
                FailureStage.RESPONSE,
            )
            for category in categories
        ),
    )


def test_burst_classification_uses_provider_specific_windows() -> None:
    assert ("burst_throttled", 100) == provider_recovery_decision(
        _limited("google_books", FailureCategory.BURST_THROTTLE), now=0
    )
    assert ("burst_throttled", 60) == provider_recovery_decision(
        _limited("hardcover", FailureCategory.BURST_THROTTLE), now=0
    )


def test_google_daily_reset_tracks_pacific_dst_days() -> None:
    pacific = ZoneInfo("America/Los_Angeles")
    spring = int(datetime(2026, 3, 8, tzinfo=pacific).timestamp())
    autumn = int(datetime(2026, 11, 1, tzinfo=pacific).timestamp())
    assert ("quota_exhausted", 82_800) == provider_recovery_decision(
        _limited("google_books", FailureCategory.DAILY_QUOTA_EXHAUSTED),
        now=spring,
    )
    assert ("quota_exhausted", 90_000) == provider_recovery_decision(
        _limited("google_books", FailureCategory.DAILY_QUOTA_EXHAUSTED),
        now=autumn,
    )


def test_hardcover_daily_reset_tracks_midnight_utc() -> None:
    noon = int(datetime(2026, 8, 27, 12, tzinfo=timezone.utc).timestamp())
    assert ("quota_exhausted", 43_200) == provider_recovery_decision(
        _limited("hardcover", FailureCategory.DAILY_QUOTA_EXHAUSTED), now=noon
    )


def test_a_daily_quota_met_a_second_before_the_reset_waits_that_second() -> None:
    last = int(datetime(2026, 8, 27, 23, 59, 59, tzinfo=timezone.utc).timestamp())
    assert ("quota_exhausted", 1) == provider_recovery_decision(
        _limited("hardcover", FailureCategory.DAILY_QUOTA_EXHAUSTED), now=last
    )


@pytest.mark.parametrize(
    ("authority", "zone", "day", "length"),
    (
        ("hardcover", timezone.utc, (2026, 8, 27), 86_400),
        ("google_books", _PACIFIC, (2026, 8, 27), 86_400),
        ("google_books", _PACIFIC, (2026, 3, 8), 82_800),
        ("google_books", _PACIFIC, (2026, 11, 1), 90_000),
    ),
    ids=("utc", "pacific", "spring", "autumn"),
)
def test_a_daily_quota_read_late_waits_for_the_reset_after_it_was_met(
    authority: str,
    zone: timezone | ZoneInfo,
    day: tuple[int, int, int],
    length: int,
) -> None:
    """Reading the answer after the reset adds no second day (#2814)."""
    midnight = int(datetime(*day, tzinfo=zone).timestamp())
    reset = midnight + length
    for met in (midnight, reset - 1):
        observation = replace(
            _limited(authority, FailureCategory.DAILY_QUOTA_EXHAUSTED),
            accessed_at=provider_access_time(met + 0.5),
        )
        for read in (met, reset - 1, reset, reset + 1, reset + 600):
            assert provider_recovery_decision(observation, now=read) == (
                "quota_exhausted",
                max(1, reset - read),
            )
        # A clock set back since never stretches the wait past one day.
        assert provider_recovery_decision(observation, now=midnight - 1) == (
            "quota_exhausted",
            1,
        )


def test_a_daily_quota_waits_for_the_hold_its_answer_set() -> None:
    """A newer answer's hold is the wait, though this one was met before (#2814)."""
    observation = replace(
        _limited("hardcover", FailureCategory.DAILY_QUOTA_EXHAUSTED),
        accessed_at=provider_access_time(86_399),
    )
    for held in (1, 70_000):
        assert provider_recovery_decision(
            observation,
            now=86_401,
            retry_after_remaining={"quota_exhausted": held}.get,
        ) == ("quota_exhausted", held)


def test_conflicting_or_unknown_specific_evidence_stays_ambiguous() -> None:
    assert ("rate_limited", None) == provider_recovery_decision(
        _limited(
            "google_books",
            FailureCategory.BURST_THROTTLE,
            FailureCategory.DAILY_QUOTA_EXHAUSTED,
        ),
        now=0,
    )
    assert ("rate_limited", None) == provider_recovery_decision(
        _limited(None, FailureCategory.BURST_THROTTLE), now=0
    )


def test_specific_and_generic_rate_limit_evidence_stays_ambiguous_across_scopes() -> (
    None
):
    specific = FailureDiagnostic(
        FailureCategory.BURST_THROTTLE,
        FailureComponent.PROVIDER,
        FailureStage.RESPONSE,
    )
    generic = FailureDiagnostic(
        FailureCategory.QUOTA_RATE_LIMIT,
        FailureComponent.PROVIDER,
        FailureStage.RESPONSE,
    )
    for provider_diagnostic, lane_diagnostic in (
        (specific, generic),
        (generic, specific),
    ):
        observation = cast(
            "ProviderObservation",
            SimpleNamespace(
                status=ProviderStatus.RATE_LIMITED,
                authority="google_books",
                diagnostics=(provider_diagnostic,),
                lanes=(
                    SimpleNamespace(
                        status=ProviderStatus.RATE_LIMITED,
                        diagnostics=(lane_diagnostic,),
                    ),
                ),
            ),
        )
        assert ("rate_limited", None) == provider_recovery_decision(observation, now=0)


def test_insufficient_input_is_terminal_without_a_recovery_decision() -> None:
    """The decision table names no failure for a lookup that could not be built."""
    for authority in ("audnexus", "itunes_search", "audible_catalog", "audiosilo"):
        assert (
            provider_recovery_decision(
                ProviderObservation(
                    "catalogue",
                    ProviderStatus.INSUFFICIENT_INPUT,
                    authority=authority,
                ),
                now=7,
            )
            is None
        )


def test_a_generic_rate_limit_takes_the_sources_retry_after() -> None:
    # The source's own `Retry-After`, held on its pacer, replaces the default
    # backoff for a generic rate limit only (#2432).
    def hold(value: int | None):
        return lambda kind="rate_limited": value if kind == "rate_limited" else None

    generic = _limited("inventaire", FailureCategory.QUOTA_RATE_LIMIT)
    assert ("rate_limited", 3_600) == provider_recovery_decision(
        generic, now=0, retry_after_remaining=hold(3_600)
    )
    assert ("rate_limited", None) == provider_recovery_decision(
        generic, now=0, retry_after_remaining=hold(None)
    )
    assert ("rate_limited", None) == provider_recovery_decision(
        generic, now=0, retry_after_remaining=hold(0)
    )
    assert ("rate_limited", None) == provider_recovery_decision(generic, now=0)
    # Specific burst and daily evidence keep their own schedules.
    assert ("burst_throttled", 60) == provider_recovery_decision(
        _limited("hardcover", FailureCategory.BURST_THROTTLE),
        now=0,
        retry_after_remaining=hold(3_600),
    )
    noon = int(datetime(2026, 8, 27, 12, tzinfo=timezone.utc).timestamp())
    assert ("quota_exhausted", 43_200) == provider_recovery_decision(
        _limited("hardcover", FailureCategory.DAILY_QUOTA_EXHAUSTED),
        now=noon,
        retry_after_remaining=hold(3_600),
    )
    # Google's own burst window still takes precedence.
    assert ("burst_throttled", 42) == provider_recovery_decision(
        _limited("google_books", FailureCategory.BURST_THROTTLE),
        now=0,
        google_burst_remaining=hold(42),
        retry_after_remaining=hold(3_600),
    )


def test_the_last_second_a_source_asked_for_is_still_its_wait() -> None:
    assert ("rate_limited", 1) == provider_recovery_decision(
        _limited("inventaire", FailureCategory.QUOTA_RATE_LIMIT),
        now=0,
        retry_after_remaining={"rate_limited": 1}.get,
    )


def test_each_failure_takes_only_the_retry_after_of_its_own_kind() -> None:
    # A 503's `Retry-After` schedules an unavailable source and a 429's a
    # rate limit; neither hold leaks into the other's decision (#2432).
    def holds(**seconds: int):
        return lambda kind: seconds.get(kind)

    unavailable = ProviderObservation(
        "catalogue", ProviderStatus.UNAVAILABLE, authority="inventaire"
    )
    generic = _limited("inventaire", FailureCategory.QUOTA_RATE_LIMIT)
    assert ("transient", 86_400) == provider_recovery_decision(
        unavailable, now=0, retry_after_remaining=holds(transient=86_400)
    )
    assert ("transient", None) == provider_recovery_decision(
        unavailable, now=0, retry_after_remaining=holds(rate_limited=86_400)
    )
    assert ("transient", None) == provider_recovery_decision(
        unavailable, now=0, retry_after_remaining=holds(transient=0)
    )
    assert ("transient", None) == provider_recovery_decision(unavailable, now=0)
    assert ("rate_limited", None) == provider_recovery_decision(
        generic, now=0, retry_after_remaining=holds(transient=86_400)
    )
    assert ("rate_limited", 3_600) == provider_recovery_decision(
        generic,
        now=0,
        retry_after_remaining=holds(rate_limited=3_600, transient=86_400),
    )
    # An incomplete observation was never answered by the source: no hold.
    assert ("transient", None) == provider_recovery_decision(
        ProviderObservation(
            "catalogue", ProviderStatus.INCOMPLETE, authority="inventaire"
        ),
        now=0,
        retry_after_remaining=holds(transient=86_400),
    )


@pytest.mark.parametrize(
    ("category", "retryable", "held", "expected"),
    (
        (FailureCategory.QUOTA_RATE_LIMIT, None, 90_000, ("quota_exhausted", 90_000)),
        (FailureCategory.QUOTA_RATE_LIMIT, None, None, ("rate_limited", None)),
        (FailureCategory.QUOTA_RATE_LIMIT, None, 90_001, ("rate_limited", None)),
        # A source that answered keeps the wait its own answer earns.
        (FailureCategory.QUOTA_RATE_LIMIT, False, 600, ("rate_limited", None)),
        (FailureCategory.QUOTA_RATE_LIMIT, True, 600, ("rate_limited", None)),
        (FailureCategory.BURST_THROTTLE, False, 600, ("burst_throttled", 60)),
    ),
    ids=("held", "no-hold", "past-a-day", "429", "exhausted-429", "burst"),
)
def test_only_a_lookup_the_quota_hold_stopped_waits_for_the_daily_reset(
    category: FailureCategory,
    retryable: bool | None,
    held: int | None,
    expected: tuple[str, int | None],
) -> None:
    observation = _limited("hardcover", category)
    observation = replace(
        observation,
        diagnostics=(replace(observation.diagnostics[0], retryable=retryable),),
    )
    assert expected == provider_recovery_decision(
        observation,
        now=0,
        retry_after_remaining=lambda kind: held if kind == "quota_exhausted" else None,
    )
