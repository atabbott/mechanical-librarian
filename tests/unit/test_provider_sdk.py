from __future__ import annotations

from decimal import Decimal
from typing import Any, Callable

import httpx
import pytest

from mechanical_librarian.adapters.providers.retry_safety import (
    ProviderFailure,
    ProviderRequestPacer,
    _DiscoveryRequestLedger,
    retry_after_seconds,
)
from mechanical_librarian.adapters.providers.sdk import (
    BoundedProviderSession,
    ProviderClocks,
    ProviderResponseFacts,
    decode_json,
    provider_bounds,
)
from mechanical_librarian.domain.metadata_report import ProviderStatus

_URL = "https://provider.invalid/v1/records"
_HEADERS = {"Accept": "application/json", "Accept-Encoding": "identity"}


def _bounds(
    maximum_bytes: int = 65_536,
    timeout_seconds: float = 5.0,
    *,
    attempts_per_request: int = 3,
    attempts_per_observation: int = 9,
    aggregate_multiple: int = 9,
    aggregate_ceiling_bytes: int = 2_097_152,
):
    return provider_bounds(
        maximum_bytes,
        timeout_seconds,
        attempts_per_request=attempts_per_request,
        attempts_per_observation=attempts_per_observation,
        aggregate_multiple=aggregate_multiple,
        aggregate_ceiling_bytes=aggregate_ceiling_bytes,
    )


def _json(payload: object, status_code: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(
        status_code,
        headers={"content-type": "application/json", **headers},
        json=payload,
    )


class _RawStream(httpx.SyncByteStream):
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __iter__(self):
        yield self._payload


def _unclassified(_: ProviderResponseFacts) -> ProviderFailure | None:
    return None


def _session(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    bounds: Any = None,
    clocks: ProviderClocks | None = None,
    pacer: ProviderRequestPacer | None = None,
    ledger: _DiscoveryRequestLedger | None = None,
    accept_content_types: tuple[str, ...] = ("application/json",),
    name_response_failures: bool = False,
) -> BoundedProviderSession:
    return BoundedProviderSession(
        "provider",
        httpx.Client(transport=httpx.MockTransport(handler)),
        _bounds() if bounds is None else bounds,
        _DiscoveryRequestLedger("provider", "v1") if ledger is None else ledger,
        pacer=pacer,
        clocks=clocks,
        accept_content_types=accept_content_types,
        name_response_failures=name_response_failures,
    )


def _request(
    session: BoundedProviderSession,
    *,
    deadline: float | None = None,
    query_retry: bool = False,
    classify: Callable[[ProviderResponseFacts], ProviderFailure | None] = _unclassified,
) -> dict[str, Any]:
    return session.request_json(
        _URL,
        params={"q": "value"},
        headers=_HEADERS,
        deadline=deadline,
        query_retry=query_retry,
        classify=classify,
    )


def _quiet_clocks(**overrides: Any) -> ProviderClocks:
    settings: dict[str, Any] = {
        "clock": lambda: 0.0,
        "wall_clock": lambda: 1_700_000_000.0,
        "sleep": lambda _: None,
        "jitter": lambda: 0.0,
    }
    settings.update(overrides)
    return ProviderClocks(**settings)


@pytest.mark.parametrize(
    ("maximum_bytes", "timeout_seconds"),
    ((0, 5.0), (True, 5.0), ("1024", 5.0), (1_024, 0), (1_024, 61), (1_024, True)),
    ids=(
        "zero_bytes",
        "boolean_bytes",
        "textual_bytes",
        "zero_timeout",
        "over_bound_timeout",
        "boolean_timeout",
    ),
)
def test_bounds_reject_noncanonical_values(
    maximum_bytes: object, timeout_seconds: object
) -> None:
    with pytest.raises(ValueError, match="bounds"):
        _bounds(maximum_bytes, timeout_seconds)  # type: ignore[arg-type]


def test_bounds_derive_one_aggregate_budget_under_its_ceiling() -> None:
    assert 9_216 == _bounds(1_024).aggregate_response_bytes
    assert 2_097_152 == _bounds(1_000_000).aggregate_response_bytes
    assert 5.0 == _bounds(1_024, 5).timeout_seconds


def test_attempts_per_request_bounds_one_retryable_status() -> None:
    dispatches = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        return _json({"error": True}, 503)

    pacer = ProviderRequestPacer(clock=lambda: 0.0, sleep=lambda _: None)
    session = _session(handler, clocks=_quiet_clocks(), pacer=pacer)
    with pytest.raises(ProviderFailure) as failure:
        _request(session)

    assert ProviderStatus.UNAVAILABLE == failure.value.status
    # The session's own backoff is no wait the source asked for: no hold.
    assert pacer.retry_after_remaining("transient") is None
    assert 3 == dispatches
    assert ["retry", "retry", "exhausted"] == [
        record.outcome for record in session.attempt_records
    ]
    assert ["http_503"] * 3 == [record.category for record in session.attempt_records]
    assert (1, 2, 3) == tuple(record.ordinal for record in session.attempt_records)


def test_observation_ceilings_refuse_dispatch_with_closed_causes() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        pytest.fail("a refused dispatch must not reach the transport")

    exhausted_bytes = _session(handler)
    exhausted_bytes.remaining_response_bytes = 0
    with pytest.raises(ProviderFailure) as byte_failure:
        _request(exhausted_bytes)
    assert ProviderStatus.INCOMPLETE == byte_failure.value.status
    assert ["aggregate_bytes"] == [
        record.cause.value for record in exhausted_bytes.incomplete_causes
    ]

    exhausted_dispatches = _session(handler)
    exhausted_dispatches.attempt_count = 9
    with pytest.raises(ProviderFailure):
        _request(exhausted_dispatches)
    assert ["dispatch_count"] == [
        record.cause.value for record in exhausted_dispatches.incomplete_causes
    ]

    expired = _session(handler, clocks=_quiet_clocks(clock=lambda: 1.0))
    with pytest.raises(ProviderFailure):
        _request(expired, deadline=0.0)
    assert ["deadline"] == [record.cause.value for record in expired.incomplete_causes]
    assert () == expired.attempt_records
    assert expired.accessed_at is None


def test_registered_lane_work_reserves_the_ceiling_against_a_retry() -> None:
    dispatches = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        return _json({"error": True}, 503)

    ledger = _DiscoveryRequestLedger("provider", "v1")
    for _ in range(8):
        ledger.register_detail(f"record-{dispatches}-{_}")
    session = _session(
        handler,
        clocks=_quiet_clocks(
            sleep=lambda _: pytest.fail("reserved work must not wait")
        ),
        ledger=ledger,
    )

    with pytest.raises(ProviderFailure):
        _request(session)

    assert 1 == dispatches
    assert ["exhausted"] == [record.outcome for record in session.attempt_records]


def test_503_carries_its_bounded_retry_after_and_recovers() -> None:
    responses = [
        _json({"error": True}, 503, **{"retry-after": "3"}),
        _json({"totalItems": 0}),
    ]
    delays: list[float] = []
    session = _session(
        lambda _: responses.pop(0),
        clocks=_quiet_clocks(sleep=delays.append, jitter=lambda: 0.5),
    )

    assert {"totalItems": 0} == _request(session)
    assert [3.0] == delays
    assert ["http_503", "none"] == [
        record.category for record in session.attempt_records
    ]


def _retryable_429(facts: ProviderResponseFacts) -> ProviderFailure | None:
    if facts.status_code != 429:
        return None
    return ProviderFailure(
        ProviderStatus.RATE_LIMITED,
        category="http_429",
        retryable=True,
        retry_after=retry_after_seconds(
            facts.headers.get("retry-after"), now=facts.now
        ),
    )


@pytest.mark.parametrize("deadline", (None, 1_000_000.0), ids=("none", "far"))
@pytest.mark.parametrize(
    ("status_code", "seconds", "delay", "held"),
    (
        (429, "3600", 3_600.0, ("rate_limited", 3_600)),
        (503, "61", 61.0, ("transient", 61)),
        (503, "120", 120.0, ("transient", 120)),
        (429, "100000", 86_400.0, ("rate_limited", 86_400)),
        (503, "100000", 86_400.0, ("transient", 86_400)),
    ),
    ids=(
        "http_429",
        "http_503_past_a_minute",
        "http_503",
        "http_429_past_a_day",
        "http_503_past_a_day",
    ),
)
def test_a_long_retry_after_stops_without_short_retries_and_is_recorded(
    deadline: float | None,
    status_code: int,
    seconds: str,
    delay: float,
    held: tuple[str, int],
) -> None:
    # A source that asks to be left alone for longer than a minute is not
    # asked again within seconds; the wait it named, up to a day, is recorded
    # and held on the pacer for recovery to read under its own kind: a 429's
    # for a rate limit, a 503's for a transient failure (#2432).
    dispatches = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        return _json({"error": True}, status_code, **{"retry-after": seconds})

    pacer = ProviderRequestPacer(
        clock=lambda: 0.0, sleep=lambda _: pytest.fail("the pacer must not wait")
    )
    session = _session(
        handler,
        clocks=_quiet_clocks(
            sleep=lambda _: pytest.fail("a long Retry-After must not be slept")
        ),
        pacer=pacer,
    )

    with pytest.raises(ProviderFailure):
        _request(session, deadline=deadline, classify=_retryable_429)

    assert 1 == dispatches
    record = session.attempt_records[-1]
    assert (f"http_{status_code}", delay, "exhausted") == (
        record.category,
        record.delay_seconds,
        record.outcome,
    )
    kind, seconds_held = held
    other = "transient" if kind == "rate_limited" else "rate_limited"
    assert seconds_held == pacer.retry_after_remaining(kind)
    assert pacer.retry_after_remaining(other) is None


@pytest.mark.parametrize("seconds", ("30", "60"))
def test_a_503_wait_retried_within_the_request_is_not_held(seconds: str) -> None:
    # A 503 whose wait fits within the request is retried there; when the
    # retries run out, recovery keeps its own two-hour schedule rather than
    # asking again within seconds (#2432).
    dispatches = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        return _json({"error": True}, 503, **{"retry-after": seconds})

    pacer = ProviderRequestPacer(clock=lambda: 0.0, sleep=lambda _: None)
    session = _session(handler, clocks=_quiet_clocks(), pacer=pacer)
    with pytest.raises(ProviderFailure):
        _request(session, classify=_retryable_429)

    assert 3 == dispatches
    assert ["retry", "retry", "exhausted"] == [
        record.outcome for record in session.attempt_records
    ]
    assert pacer.retry_after_remaining("transient") is None


def test_the_newest_answer_replaces_a_held_wait_and_success_clears_it() -> None:
    # A Retry-After belongs to the response it came with, so recovery honours
    # the source's newest answer, not a day-long one it has since withdrawn
    # (#2432).
    clock = [0.0]
    answers: list[str | None] = []

    def handler(_: httpx.Request) -> httpx.Response:
        value = answers.pop(0)
        if value == "ok":
            return _json({"ok": True}, 200)
        headers = {} if value is None else {"retry-after": value}
        return _json({"error": True}, 429, **headers)

    pacer = ProviderRequestPacer(1.0, clock=lambda: clock[0], sleep=lambda _: None)

    def ask(*values: str | None) -> None:
        answers[:] = list(values)
        session = _session(handler, clocks=_quiet_clocks(), pacer=pacer)
        if values[-1] == "ok":
            assert {"ok": True} == _request(session, classify=_retryable_429)
        else:
            with pytest.raises(ProviderFailure):
                _request(session, classify=_retryable_429)

    ask("86400")
    assert 86_400 == pacer.retry_after_remaining("rate_limited")
    clock[0] = 600.0
    ask("ok")
    # A source that answered has no wait left.
    assert pacer.retry_after_remaining("rate_limited") is None
    ask("86400")
    clock[0] = 3_600.0
    ask("5", "5", "5")
    # Its newest answer asked for five seconds.
    assert 5 == pacer.retry_after_remaining("rate_limited")
    ask("86400")
    ask(None, None, None)
    # A newest 429 that names no wait leaves recovery on its schedule.
    assert pacer.retry_after_remaining("rate_limited") is None


def test_an_answer_later_in_an_observation_clears_a_held_wait() -> None:
    responses = [
        _json({"error": True}, 429, **{"retry-after": "86400"}),
        _json({"ok": True}),
    ]
    pacer = ProviderRequestPacer(1.0, clock=lambda: 0.0, sleep=lambda _: None)
    session = _session(lambda _: responses.pop(0), clocks=_quiet_clocks(), pacer=pacer)
    with pytest.raises(ProviderFailure):
        _request(session, classify=_retryable_429)
    assert 86_400 == pacer.retry_after_remaining("rate_limited")
    assert {"ok": True} == _request(session, classify=_retryable_429)
    assert pacer.retry_after_remaining("rate_limited") is None


def test_classifier_owns_every_other_status_and_unknowns_are_terminal() -> None:
    def classify(facts: ProviderResponseFacts) -> ProviderFailure | None:
        assert 1_700_000_000.0 == facts.now
        if facts.status_code == 429:
            return ProviderFailure(
                ProviderStatus.RATE_LIMITED,
                category="burst_throttled",
                retryable=True,
                retry_after=2.0,
            )
        return None

    responses = [_json({"error": True}, 429), _json({"totalItems": 0})]
    delays: list[float] = []
    throttled = _session(
        lambda _: responses.pop(0),
        clocks=_quiet_clocks(sleep=delays.append),
    )
    assert {"totalItems": 0} == _request(throttled, classify=classify)
    assert [2.0] == delays
    assert "burst_throttled" == throttled.attempt_records[0].category

    unknown = _session(
        lambda _: _json({"error": True}, 418),
        clocks=_quiet_clocks(sleep=lambda _: pytest.fail("unknown must not retry")),
    )
    with pytest.raises(ProviderFailure) as failure:
        _request(unknown, classify=classify)
    assert ProviderStatus.UNAVAILABLE == failure.value.status
    assert ["terminal"] == [record.outcome for record in unknown.attempt_records]
    assert ["http_418"] == [record.category for record in unknown.attempt_records]


def test_response_bytes_are_charged_once_and_oversize_closes_the_budget() -> None:
    session = _session(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b'{"value":"' + b"x" * 512 + b'"}',
        ),
        bounds=_bounds(1_024),
    )
    assert 9_216 == session.remaining_response_bytes
    _request(session)
    assert 9_216 - 524 == session.remaining_response_bytes

    oversized = _session(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b"x" * 2_048,
        ),
        bounds=_bounds(1_024),
        clocks=_quiet_clocks(sleep=lambda _: pytest.fail("oversize must not retry")),
    )
    with pytest.raises(ProviderFailure) as failure:
        _request(oversized)
    assert ProviderStatus.OVERSIZED == failure.value.status
    assert 0 == oversized.remaining_response_bytes
    with pytest.raises(ProviderFailure):
        _request(oversized)
    assert ["aggregate_bytes"] == [
        record.cause.value for record in oversized.incomplete_causes
    ]


def test_an_optional_body_over_its_bound_costs_only_the_bytes_read() -> None:
    """A dropped optional body leaves the budget for later lanes (#1308)."""
    declared = _session(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b"x" * 2_048,
        ),
        bounds=_bounds(1_024),
    )
    with pytest.raises(ProviderFailure) as failure:
        declared.request_json(
            _URL,
            headers=_HEADERS,
            deadline=None,
            classify=_unclassified,
            oversize_keeps_budget=True,
        )
    assert ProviderStatus.OVERSIZED == failure.value.status
    assert ["response_oversized"] == [
        record.category for record in declared.attempt_records
    ]
    # The declared length refused the body before any of it was read.
    assert 9_216 == declared.remaining_response_bytes

    def streamed(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=iter((b"x" * 1_000, b"x" * 1_000)),
        )

    chunked = _session(streamed, bounds=_bounds(1_024))
    with pytest.raises(ProviderFailure):
        chunked.request_json(
            _URL,
            headers=_HEADERS,
            deadline=None,
            classify=_unclassified,
            oversize_keeps_budget=True,
        )
    # Every chunk read is charged, and nothing more.
    assert 9_216 - 2_000 == chunked.remaining_response_bytes


def _undeclared(size: int) -> httpx.Response:
    """One JSON object of `size` bytes whose length no header states."""
    body = b'{"value":"' + b"x" * (size - 12) + b'"}'
    return httpx.Response(
        200, headers={"content-type": "application/json"}, stream=_RawStream(body)
    )


def test_a_body_that_states_no_length_is_held_to_its_bound() -> None:
    session = _session(lambda _: _undeclared(1_025), bounds=_bounds(1_024))
    with pytest.raises(ProviderFailure) as failure:
        _request(session)
    assert ProviderStatus.OVERSIZED == failure.value.status


@pytest.mark.parametrize("size", (600, 601), ids=("fills_it", "overruns_it"))
def test_a_body_that_uses_up_the_aggregate_budget_ends_it(size: int) -> None:
    """A body that just fits is read; none is asked for after it. An optional
    body that overruns the budget itself ends it all the same (#1308)."""
    session = _session(
        lambda _: _undeclared(size),
        bounds=_bounds(1_024, aggregate_ceiling_bytes=600),
    )

    def ask() -> dict[str, Any]:
        return session.request_json(
            _URL,
            headers=_HEADERS,
            deadline=None,
            classify=_unclassified,
            oversize_keeps_budget=True,
        )

    if size == 600:
        assert {"value": "x" * 588} == ask()
    else:
        with pytest.raises(ProviderFailure) as failure:
            ask()
        assert ProviderStatus.OVERSIZED == failure.value.status
    assert 0 == session.remaining_response_bytes
    with pytest.raises(ProviderFailure):
        ask()
    assert ["aggregate_bytes"] == [
        record.cause.value for record in session.incomplete_causes
    ]
    assert 1 == session.attempt_count


def test_the_session_names_its_own_malformed_and_oversized_attempts() -> None:
    malformed = _session(
        lambda _: httpx.Response(
            200, headers={"content-type": "application/json"}, content=b"{"
        )
    )
    with pytest.raises(ProviderFailure) as failure:
        _request(malformed)
    assert ProviderStatus.MALFORMED == failure.value.status
    assert ["response_malformed"] == [
        record.category for record in malformed.attempt_records
    ]


def _sized(size: int) -> Callable[[httpx.Request], httpx.Response]:
    body = b'{"value":"' + b"x" * (size - 12) + b'"}'
    assert size == len(body)
    return lambda _: httpx.Response(
        200, headers={"content-type": "application/json"}, content=body
    )


def test_a_per_request_bound_replaces_the_configured_one_for_that_request() -> None:
    """The #1256 override widens or narrows one body and nothing else."""
    wider = _session(_sized(2_048), bounds=_bounds(1_024))
    assert {"value": "x" * 2_036} == wider.request_json(
        _URL,
        headers=_HEADERS,
        deadline=None,
        classify=_unclassified,
        maximum_bytes=4_096,
    )
    assert 9_216 - 2_048 == wider.remaining_response_bytes
    # The configured bound still governs a request that names none.
    with pytest.raises(ProviderFailure) as configured:
        _request(wider)
    assert ProviderStatus.OVERSIZED == configured.value.status

    narrower = _session(_sized(600), bounds=_bounds(1_024))
    with pytest.raises(ProviderFailure) as failure:
        narrower.request_json(
            _URL,
            headers=_HEADERS,
            deadline=None,
            classify=_unclassified,
            maximum_bytes=512,
        )
    assert ProviderStatus.OVERSIZED == failure.value.status
    assert 0 == narrower.remaining_response_bytes


def test_a_per_request_bound_never_lifts_the_aggregate_budget() -> None:
    session = _session(_sized(10_000), bounds=_bounds(1_024))
    assert 9_216 == session.remaining_response_bytes
    with pytest.raises(ProviderFailure) as failure:
        session.request_json(
            _URL,
            headers=_HEADERS,
            deadline=None,
            classify=_unclassified,
            maximum_bytes=262_144,
        )
    assert ProviderStatus.OVERSIZED == failure.value.status
    assert 0 == session.remaining_response_bytes


@pytest.mark.parametrize(
    "maximum_bytes",
    (0, -1, True, "4096", 4_096.0),
    ids=("zero", "negative", "boolean", "textual", "float"),
)
def test_a_per_request_bound_outside_its_shape_is_refused_before_dispatch(
    maximum_bytes: object,
) -> None:
    session = _session(lambda _: pytest.fail("an invalid bound must not dispatch"))
    with pytest.raises(ValueError, match="bounds"):
        session.request_json(
            _URL,
            headers=_HEADERS,
            deadline=None,
            classify=_unclassified,
            maximum_bytes=maximum_bytes,  # type: ignore[arg-type]
        )
    assert 0 == session.attempt_count


def test_pacing_refusal_and_unfitting_backoff_stay_inside_the_deadline() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        pytest.fail("a paced-out dispatch must not reach the transport")

    pacer = ProviderRequestPacer(1.0, clock=lambda: 0.0, sleep=lambda _: None)
    assert pacer.wait()
    paced = _session(handler, clocks=_quiet_clocks(), pacer=pacer)
    with pytest.raises(ProviderFailure):
        _request(paced, deadline=0.5)
    assert ["deadline"] == [record.cause.value for record in paced.incomplete_causes]

    dispatches = 0

    def unavailable(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        return _json({"error": True}, 503)

    bounded = _session(
        unavailable,
        clocks=_quiet_clocks(sleep=lambda _: pytest.fail("backoff must not overrun")),
    )
    with pytest.raises(ProviderFailure):
        _request(bounded, deadline=0.5)
    assert 1 == dispatches
    assert ["exhausted"] == [record.outcome for record in bounded.attempt_records]


def test_a_backoff_that_outlasts_the_deadline_ends_the_request() -> None:
    now = [0.0]

    def oversleep(delay: float) -> None:
        now[0] += delay + 10.0

    dispatches = 0

    def unavailable(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        now[0] += 1.25
        return _json({"error": True}, 503, **{"retry-after": "3"})

    session = _session(
        unavailable, clocks=_quiet_clocks(clock=lambda: now[0], sleep=oversleep)
    )
    with pytest.raises(ProviderFailure) as failure:
        _request(session, deadline=10.0)
    assert ProviderStatus.UNAVAILABLE == failure.value.status
    assert 1 == dispatches
    assert [("http_503", 3.0, "deadline_exhausted")] == [
        (record.category, record.delay_seconds, record.outcome)
        for record in session.attempt_records
    ]


def test_an_attempt_records_how_long_its_answer_took() -> None:
    now = [10.0]

    def answer(_: httpx.Request) -> httpx.Response:
        now[0] += 1.25
        return _json({"totalItems": 0})

    session = _session(answer, clocks=_quiet_clocks(clock=lambda: now[0]))
    _request(session)
    assert [1.25] == [record.elapsed_seconds for record in session.attempt_records]


def test_access_time_is_stamped_once_at_the_first_real_dispatch() -> None:
    stamps = iter((1_700_000_000.125, 1_700_000_600.5))
    session = _session(
        lambda _: _json({"totalItems": 0}),
        clocks=_quiet_clocks(wall_clock=lambda: next(stamps)),
    )
    assert session.accessed_at is None
    _request(session)
    _request(session)
    assert "2023-11-14T22:13:20.125000Z" == session.accessed_at


def test_only_narrow_transport_failures_are_retried() -> None:
    dispatches = 0

    def transient(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        if dispatches == 1:
            raise httpx.ReadTimeout("synthetic timeout")
        return _json({"totalItems": 0})

    recovered = _session(transient, clocks=_quiet_clocks())
    assert {"totalItems": 0} == _request(recovered)
    assert 2 == dispatches
    assert "transport_read_timeout" == recovered.attempt_records[0].category

    def unknown(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection reset by peer")

    failed = _session(
        unknown,
        clocks=_quiet_clocks(sleep=lambda _: pytest.fail("unknown must not retry")),
    )
    with pytest.raises(ProviderFailure) as failure:
        _request(failed)
    assert ProviderStatus.UNAVAILABLE == failure.value.status
    assert ["terminal"] == [record.outcome for record in failed.attempt_records]


def test_cancellation_records_one_attempt_and_propagates() -> None:
    def interrupted(_: httpx.Request) -> httpx.Response:
        raise KeyboardInterrupt

    cancelled = _session(interrupted, clocks=_quiet_clocks())
    with pytest.raises(KeyboardInterrupt):
        _request(cancelled)
    assert ["cancelled"] == [record.outcome for record in cancelled.attempt_records]

    def interrupt(_: float) -> None:
        raise KeyboardInterrupt

    sleep_cancelled = _session(
        lambda _: _json({"error": True}, 503),
        clocks=_quiet_clocks(sleep=interrupt),
    )
    with pytest.raises(KeyboardInterrupt):
        _request(sleep_cancelled)
    assert ["cancelled"] == [
        record.outcome for record in sleep_cancelled.attempt_records
    ]


@pytest.mark.parametrize(
    "response",
    (
        httpx.Response(200, headers={"content-type": "text/html"}, content=b"{}"),
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b"[1, 2]",
        ),
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b'{"a": 1, "a": 2}',
        ),
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b'{"a": NaN}',
        ),
        httpx.Response(
            200,
            headers={"content-type": "application/json"},
            content=b'{"a": "\xff"}',
        ),
    ),
    ids=(
        "wrong_media_type",
        "not_an_object",
        "duplicate_field",
        "rejected_constant",
        "not_utf_8",
    ),
)
def test_only_strict_json_objects_are_returned(response: httpx.Response) -> None:
    session = _session(
        lambda _: response,
        clocks=_quiet_clocks(sleep=lambda _: pytest.fail("malformed must not retry")),
    )
    with pytest.raises(ProviderFailure) as failure:
        _request(session)
    assert ProviderStatus.MALFORMED == failure.value.status


def test_an_admitted_content_type_is_the_only_widening() -> None:
    """A widened set admits exactly its members and nothing adjacent to them."""
    widened = ("application/json", "text/javascript")
    accepted = _session(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "text/javascript; charset=utf-8"},
            content=b'{"resultCount": 0}',
        ),
        clocks=_quiet_clocks(),
        accept_content_types=widened,
    )
    assert {"resultCount": 0} == _request(accepted)
    refused = _session(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "text/html"},
            content=b"{}",
        ),
        clocks=_quiet_clocks(sleep=lambda _: pytest.fail("malformed must not retry")),
        accept_content_types=widened,
    )
    with pytest.raises(ProviderFailure) as failure:
        _request(refused)
    assert ProviderStatus.MALFORMED == failure.value.status


def test_a_widened_session_still_refuses_what_the_default_refuses() -> None:
    """The default set is unchanged, so an unwidened caller sees no new type."""
    session = _session(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "text/javascript"},
            content=b"{}",
        ),
        clocks=_quiet_clocks(sleep=lambda _: pytest.fail("malformed must not retry")),
    )
    with pytest.raises(ProviderFailure) as failure:
        _request(session)
    assert ProviderStatus.MALFORMED == failure.value.status


@pytest.mark.parametrize(
    "accept_content_types",
    ((), "application/json", ("Application/JSON",), (" application/json",), (None,)),
    ids=("empty", "bare_string", "cased", "padded", "not_text"),
)
def test_a_content_type_set_outside_its_shape_is_refused(
    accept_content_types: object,
) -> None:
    with pytest.raises(ValueError):
        _session(
            lambda _: _json({}),
            accept_content_types=accept_content_types,  # type: ignore[arg-type]  # reason: the refusal under test is exactly a caller supplying the wrong shape.
        )


def test_non_identity_encoding_is_malformed_however_it_is_delivered() -> None:
    preloaded = httpx.Response(
        200, headers={"content-type": "application/json"}, content=b"{}"
    )
    preloaded.headers["content-encoding"] = "gzip"
    consumed = _session(
        lambda _: preloaded,
        clocks=_quiet_clocks(sleep=lambda _: pytest.fail("malformed must not retry")),
    )
    with pytest.raises(ProviderFailure) as consumed_failure:
        _request(consumed)
    assert ProviderStatus.MALFORMED == consumed_failure.value.status
    assert 65_536 * 9 == consumed.remaining_response_bytes

    streamed = _session(
        lambda _: httpx.Response(
            200,
            headers={"content-type": "application/json", "content-encoding": "gzip"},
            stream=_RawStream(b'{"a": 1}'),
        ),
        clocks=_quiet_clocks(sleep=lambda _: pytest.fail("malformed must not retry")),
    )
    with pytest.raises(ProviderFailure) as streamed_failure:
        _request(streamed)
    assert ProviderStatus.MALFORMED == streamed_failure.value.status
    assert 65_536 * 9 - 8 == streamed.remaining_response_bytes


def test_decode_json_keeps_exact_numbers_and_rejects_ambiguity() -> None:
    assert {"a": Decimal("1.10")} == decode_json(b'{"a": 1.10}')
    with pytest.raises(ValueError, match="duplicate"):
        decode_json(b'{"a": 1, "a": 2}')
    with pytest.raises(ValueError, match="number"):
        decode_json(b'{"a": Infinity}')


def test_a_raw_request_sends_its_body_and_records_what_read_refuses() -> None:
    seen: list[tuple[str, bytes, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.content, request.url.query.decode()))
        return httpx.Response(
            200, headers={"content-type": "application/json"}, content=b"[1]"
        )

    def refuse(_: bytes) -> bytes:
        raise ProviderFailure(ProviderStatus.UNAVAILABLE)

    session = _session(handler, clocks=_quiet_clocks())

    def post(read: Callable[[bytes], bytes]) -> bytes:
        return session.request(
            _URL,
            method="POST",
            content=b'{"query":"{}"}',
            headers={**_HEADERS, "Content-Type": "application/json"},
            deadline=None,
            classify=_unclassified,
            read=read,
        )

    assert b"[1]" == post(lambda payload: payload)
    with pytest.raises(ProviderFailure) as failure:
        post(refuse)

    assert ProviderStatus.UNAVAILABLE == failure.value.status
    assert [("POST", b'{"query":"{}"}', "")] * 2 == seen
    assert [
        ("none", "response_received"),
        ("provider_failure", "terminal"),
    ] == [(record.category, record.outcome) for record in session.attempt_records]


def test_an_observation_retry_budget_caps_retries_across_requests() -> None:
    dispatches = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal dispatches
        dispatches += 1
        return _json({"error": True}, 503)

    session = _session(
        handler,
        bounds=provider_bounds(
            65_536,
            5.0,
            attempts_per_request=2,
            attempts_per_observation=9,
            aggregate_multiple=9,
            aggregate_ceiling_bytes=2_097_152,
            retries_per_observation=1,
        ),
        clocks=_quiet_clocks(),
    )
    for _ in range(2):
        with pytest.raises(ProviderFailure):
            _request(session)
    # A query retry the budget no longer covers is refused before dispatch.
    with pytest.raises(ProviderFailure) as refused:
        _request(session, query_retry=True)

    assert ProviderStatus.UNAVAILABLE == refused.value.status
    assert 3 == dispatches
    assert 1 == session.retry_count
    assert ["retry", "exhausted", "exhausted"] == [
        record.outcome for record in session.attempt_records
    ]


class _ClockedStream(httpx.SyncByteStream):
    """One body whose delivery takes the clock to the request's deadline."""

    now = 0.0

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __iter__(self):
        _ClockedStream.now = 1.0
        yield self._payload


@pytest.mark.parametrize(
    ("respond", "deadline", "status", "category", "unnamed"),
    (
        (
            lambda: httpx.Response(
                200, headers={"content-type": "text/html"}, content=b"{}"
            ),
            None,
            ProviderStatus.MALFORMED,
            "response_malformed",
            "response_malformed",
        ),
        (
            lambda: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                content=b"x" * 2_048,
            ),
            None,
            ProviderStatus.OVERSIZED,
            "response_oversized",
            "response_oversized",
        ),
        (
            lambda: httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=_ClockedStream(b"{}"),
            ),
            1.0,
            ProviderStatus.UNAVAILABLE,
            "deadline",
            "provider_failure",
        ),
    ),
    ids=("media_type", "oversized", "deadline_while_reading"),
)
def test_a_session_that_names_response_failures_records_their_category(
    respond: Callable[[], httpx.Response],
    deadline: float | None,
    status: ProviderStatus,
    category: str,
    unnamed: str,
) -> None:
    # Malformed and oversized bodies are always named (#1308); only a deadline
    # reached while reading needs the session to opt in.
    def outcomes(named: bool) -> tuple[ProviderStatus, list[str]]:
        _ClockedStream.now = 0.0
        session = _session(
            lambda _: respond(),
            bounds=_bounds(1_024),
            clocks=_quiet_clocks(clock=lambda: _ClockedStream.now),
            name_response_failures=named,
        )
        with pytest.raises(ProviderFailure) as failure:
            _request(session, deadline=deadline)
        return failure.value.status, [
            record.category for record in session.attempt_records
        ]

    assert (status, [category]) == outcomes(True)
    assert (status, [unnamed]) == outcomes(False)


def test_a_session_that_names_response_failures_keeps_classified_categories() -> None:
    session = _session(
        lambda _: _json({}, 404),
        clocks=_quiet_clocks(),
        name_response_failures=True,
    )
    with pytest.raises(ProviderFailure):
        _request(session)
    assert ["http_404"] == [record.category for record in session.attempt_records]


def test_marking_a_response_attempt_only_rewrites_a_received_response() -> None:
    responses = iter((_json({}, 404), _json({"value": 1})))
    session = _session(lambda _: next(responses), clocks=_quiet_clocks())
    session.mark_response_attempt("response_malformed")
    assert [] == list(session.attempt_records)

    with pytest.raises(ProviderFailure):
        _request(session)
    session.mark_response_attempt("response_malformed")
    assert [("http_404", "terminal")] == [
        (record.category, record.outcome) for record in session.attempt_records
    ]

    _request(session)
    session.mark_response_attempt("provider_declared_error")
    received = session.attempt_records[-1]
    assert ("provider_declared_error", "terminal", None, 2) == (
        received.category,
        received.outcome,
        received.delay_seconds,
        received.ordinal,
    )
    assert "provider" == received.provider


def test_a_session_that_refuses_empty_success_does_so_before_judging_its_shape() -> (
    None
):
    def outcome(refuse: bool) -> tuple[ProviderStatus, str]:
        session = BoundedProviderSession(
            "provider",
            httpx.Client(
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200, headers={"content-type": "text/html"}, content=b""
                    )
                )
            ),
            _bounds(),
            _DiscoveryRequestLedger("provider", "v1"),
            clocks=_quiet_clocks(),
            name_response_failures=True,
            refuse_empty_success=refuse,
        )
        with pytest.raises(ProviderFailure) as failure:
            _request(session)
        return failure.value.status, session.attempt_records[-1].category

    assert (ProviderStatus.UNAVAILABLE, "provider_failure") == outcome(True)
    assert (ProviderStatus.MALFORMED, "response_malformed") == outcome(False)


def test_an_owner_search_keeps_the_sessions_clocks_and_response_rules() -> None:
    session = BoundedProviderSession(
        "provider",
        httpx.Client(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200, headers={"content-type": "text/html"}, content=b""
                )
            )
        ),
        _bounds(),
        _DiscoveryRequestLedger("provider", "v1"),
        clocks=_quiet_clocks(),
        refuse_empty_success=True,
    ).owner_search(_DiscoveryRequestLedger("provider", "owner-search-v1"))
    with pytest.raises(ProviderFailure) as failure:
        _request(session, deadline=1.0)
    # The empty body is refused as this provider's are, before its media type.
    assert ProviderStatus.UNAVAILABLE == failure.value.status
    assert "2023-11-14T22:13:20.000000Z" == session.accessed_at
