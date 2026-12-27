from __future__ import annotations

import errno
import socket
import ssl
import struct
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Any

import httpcore
import httpx
import pytest

from mechanical_librarian.adapters.providers.retry_safety import (
    ProviderFailure,
    ProviderRequestPacer,
    _DiscoveryRequestLedger,
    bounded_attempt_elapsed,
    pacer_retry_after,
    retry_after_seconds,
    transient_transport_failure,
)
from mechanical_librarian.domain.metadata_report import (
    ProviderRequestAccounting,
    ProviderStatus,
)
from tests.support.loopback import answering
from tests.support.ports import ReservedPort
from tests.support.tls import synthetic_tls_identity


def test_shared_pacer_spaces_starts_and_refuses_a_deadline_boundary() -> None:
    now = [10.0]
    sleeps: list[float] = []

    def sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    pacer = ProviderRequestPacer(
        minimum_interval_seconds=1.0, clock=lambda: now[0], sleep=sleep
    )
    assert pacer.wait()
    assert pacer.wait()
    assert [1.0] == sleeps
    assert not pacer.wait(deadline=12.0)
    assert [1.0] == sleeps


def _clocked_pacer() -> tuple[ProviderRequestPacer, list[float], list[float]]:
    now = [10.0]
    sleeps: list[float] = []

    def sleep(delay: float) -> None:
        sleeps.append(delay)
        now[0] += delay

    return (
        ProviderRequestPacer(1.0, clock=lambda: now[0], sleep=sleep),
        now,
        sleeps,
    )


def test_a_costly_start_holds_the_next_one_for_its_cost() -> None:
    pacer, _now, sleeps = _clocked_pacer()
    assert pacer.wait(cost=3)
    assert pacer.wait()
    assert pacer.wait(cost=2)
    assert pacer.wait()
    # Starts at 10, 13, 14 and 16: never more than one unit a second.
    assert [3.0, 1.0, 2.0] == sleeps


def test_a_costly_start_still_refuses_a_deadline_it_would_pass() -> None:
    pacer, _now, sleeps = _clocked_pacer()
    assert pacer.wait(cost=3)
    assert not pacer.wait(deadline=12.5)
    assert [] == sleeps
    assert pacer.wait(deadline=13.5)
    assert [3.0] == sleeps


def test_the_costliest_start_holds_the_next_one_for_ten_intervals() -> None:
    pacer, _now, sleeps = _clocked_pacer()
    assert pacer.wait(cost=10)
    assert pacer.wait()
    assert [10.0] == sleeps


def test_a_wait_that_overruns_its_deadline_starts_nothing() -> None:
    now = [10.0]

    def oversleep(delay: float) -> None:
        now[0] += delay + 5.0

    pacer = ProviderRequestPacer(1.0, clock=lambda: now[0], sleep=oversleep)
    assert pacer.wait()
    # The wait itself would have fitted; the sleep returned after the deadline.
    assert not pacer.wait(deadline=12.0)


@pytest.mark.parametrize(
    "cost",
    (0, -1, 11, True, 1.0, "2"),
    ids=("zero", "negative", "over_burst", "bool", "float", "text"),
)
def test_a_pacing_cost_outside_one_to_ten_is_refused(cost: object) -> None:
    pacer, _now, _sleeps = _clocked_pacer()
    with pytest.raises(ValueError, match="pacing cost"):
        pacer.wait(cost=cost)  # type: ignore[arg-type]


@pytest.mark.parametrize("interval", (0, -1, True, float("inf")))
def test_shared_pacer_rejects_noncanonical_intervals(interval: object) -> None:
    with pytest.raises(ValueError, match="pacing"):
        ProviderRequestPacer(interval)  # type: ignore[arg-type]


def _caused(error: httpx.HTTPError, cause: BaseException) -> httpx.HTTPError:
    error.__cause__ = cause
    return error


def _chained(*causes: BaseException) -> httpx.HTTPError:
    """One connect error whose causes follow one another, nearest first."""
    for cause, deeper in zip(causes, causes[1:], strict=False):
        cause.__cause__ = deeper
    return _caused(httpx.ConnectError("redacted"), causes[0])


def test_discovery_ledger_coalesces_only_identical_redacted_semantics() -> None:
    ledger = _DiscoveryRequestLedger("provider", "revision")
    calls: list[str] = []

    def execute() -> object:
        calls.append("sent")
        return object()

    first, replay = ledger.resolve(
        kind="work",
        matched_family=None,
        title="private title",
        authors=("Second", "First"),
        projection="fixed",
        execute=execute,
    )
    second, replayed = ledger.resolve(
        kind="work",
        matched_family=None,
        title="private title",
        authors=("First", "Second"),
        projection="fixed",
        execute=execute,
    )
    third, distinct = ledger.resolve(
        kind="isbn",
        matched_family="9780000000000",
        title="private title",
        authors=("First", "Second"),
        projection="fixed",
        execute=execute,
    )

    assert not replay
    assert replayed
    assert not distinct
    assert first is second
    assert first is not third
    assert ["sent", "sent"] == calls


@pytest.mark.parametrize(
    ("first", "second", "replayed"),
    (
        (
            ("isbn", "9780000000000", "One", ("Ada",)),
            ("isbn", "9780000000000", "Two", ("Bea",)),
            True,
        ),
        (
            ("work", None, "One", ("Ada",)),
            ("work", "9780000000000", "One", ("Ada",)),
            True,
        ),
        (("work", None, "One", ("Ada",)), ("work", None, "One", ("Bea",)), False),
    ),
    ids=("isbn_ignores_the_work", "work_ignores_the_isbn", "work_by_another_author"),
)
def test_discovery_ledger_replays_only_what_a_request_of_its_kind_asks(
    first: tuple[str, str | None, str, tuple[str, ...]],
    second: tuple[str, str | None, str, tuple[str, ...]],
    replayed: bool,
) -> None:
    ledger = _DiscoveryRequestLedger("provider", "revision")

    def ask(request: tuple[str, str | None, str, tuple[str, ...]]) -> bool:
        kind, family, title, authors = request
        _, replay = ledger.resolve(
            kind=kind,
            matched_family=family,
            title=title,
            authors=authors,
            projection="fixed",
            execute=object,
        )
        return replay

    assert ask(first) is False
    assert ask(second) is replayed


def test_a_request_registered_twice_is_sent_once_and_counted_twice() -> None:
    ledger = _DiscoveryRequestLedger("provider", "revision")

    def send() -> str:
        ledger.dispatch(retry=False)
        return "answer"

    ledger.register_detail("record")
    ledger.register_detail("record")
    assert ledger.resolve_detail("record", execute=send) == ("answer", False)
    assert ledger.resolve_detail("record", execute=send) == ("answer", True)
    assert ledger.accounting() == ProviderRequestAccounting(
        logical_requests=2, initial_dispatches=1, replays=1
    )
    # Asked once more than it was planned, it is one more logical request.
    assert ledger.resolve_detail("record", execute=send) == ("answer", True)
    assert ledger.accounting() == ProviderRequestAccounting(
        logical_requests=3, initial_dispatches=1, replays=2
    )


def test_a_suppressed_request_no_longer_holds_back_a_retry() -> None:
    ledger = _DiscoveryRequestLedger("provider", "revision")
    lookup: dict[str, Any] = {
        "kind": "isbn",
        "matched_family": "9780000000000",
        "title": None,
        "authors": (),
        "projection": "fixed",
    }
    ledger.register(**lookup)
    assert not ledger.allows_retry(48, 49)
    ledger.suppress(**lookup)
    assert ledger.allows_retry(48, 49)


def test_discovery_ledger_reserves_registered_initials_before_retry() -> None:
    ledger = _DiscoveryRequestLedger("provider", "revision")
    ledger.register(
        kind="isbn",
        matched_family="9780000000000",
        title=None,
        authors=(),
        projection="fixed",
    )
    ledger.register_detail("/books/OL1M")
    assert not ledger.allows_retry(47, 49)
    ledger.begin_detail("/books/OL1M")
    assert ledger.allows_retry(47, 49)


def test_detail_ledger_closes_a_predispatch_exception_without_caching_it() -> None:
    ledger = _DiscoveryRequestLedger("provider", "revision")
    failure = RuntimeError("synthetic pre-dispatch failure")

    with pytest.raises(RuntimeError) as raised:
        ledger.resolve_detail("record", execute=lambda: (_ for _ in ()).throw(failure))

    assert raised.value is failure
    assert ledger.accounting().logical_requests == 1
    assert ledger.accounting().initial_dispatches == 0
    assert ledger.accounting().replays == 0
    assert ledger.accounting().undispatched_incomplete == 1

    def succeed() -> str:
        ledger.dispatch(retry=False)
        return "fresh result"

    result, replay = ledger.resolve_detail("record", execute=succeed)

    assert result == "fresh result"
    assert replay is False
    assert ledger.accounting().logical_requests == 2
    assert ledger.accounting().initial_dispatches == 1
    assert ledger.accounting().replays == 0
    assert ledger.accounting().undispatched_incomplete == 1


def test_attempt_elapsed_is_finite_and_bounded() -> None:
    assert 0.0 == bounded_attempt_elapsed(2.0, 1.0)
    assert 0.0 == bounded_attempt_elapsed(0.0, float("inf"))
    assert 60.0 == bounded_attempt_elapsed(0.0, 600.0)
    assert 1.25 == bounded_attempt_elapsed(2.0, 3.25)


@pytest.mark.parametrize(
    ("error", "expected"),
    (
        (httpx.ConnectTimeout("redacted"), "transport_connect_timeout"),
        (httpx.ReadTimeout("redacted"), "transport_read_timeout"),
        (
            _caused(
                httpx.ConnectError("redacted"),
                ConnectionResetError(),
            ),
            "transport_connect_error",
        ),
        (
            _caused(httpx.ReadError("redacted"), TimeoutError()),
            "transport_read_error",
        ),
        (
            _caused(httpx.WriteError("redacted"), BrokenPipeError()),
            "transport_write_error",
        ),
        (
            _caused(
                httpx.RemoteProtocolError("redacted"),
                httpcore.RemoteProtocolError("redacted"),
            ),
            "transport_remote_protocol_error",
        ),
        (
            _caused(
                httpx.ConnectError("redacted"),
                socket.gaierror(socket.EAI_AGAIN, "redacted"),
            ),
            "transport_connect_error",
        ),
        (
            # As httpx raises a refused connection.
            _chained(
                httpcore.ConnectError("redacted"),
                ConnectionRefusedError(errno.ECONNREFUSED, "redacted"),
            ),
            "transport_connect_error",
        ),
        (
            _chained(*(ConnectionResetError() for _ in range(4))),
            "transport_connect_error",
        ),
    ),
    ids=(
        "connect_timeout",
        "read_timeout",
        "connect_error_reset",
        "read_error_timeout",
        "write_error_broken_pipe",
        "remote_protocol_error",
        "connect_error_dns_again",
        "connect_error_refused",
        "connect_error_longest_chain",
    ),
)
def test_accepts_only_narrow_typed_transient_transport_failures(
    error: httpx.HTTPError, expected: str
) -> None:
    assert expected == transient_transport_failure(error)


@pytest.mark.parametrize(
    "error",
    (
        httpx.PoolTimeout("redacted"),
        httpx.WriteTimeout("redacted"),
        httpx.ProxyError("redacted"),
        httpx.LocalProtocolError("redacted"),
        httpx.DecodingError("redacted"),
        httpx.InvalidURL("redacted"),
        httpx.ConnectError("connection reset by peer"),
        _caused(httpx.ConnectError("redacted"), ssl.SSLError()),
        _caused(httpx.ConnectTimeout("redacted"), ssl.SSLError()),
        _caused(
            httpx.ConnectError("redacted"),
            socket.gaierror(socket.EAI_NONAME, "redacted"),
        ),
        _chained(
            httpcore.ConnectError("redacted"), PermissionError(errno.EACCES, "redacted")
        ),
        _chained(*(ConnectionResetError() for _ in range(5))),
    ),
    ids=(
        "pool_timeout",
        "write_timeout",
        "proxy_error",
        "local_protocol_error",
        "decoding_error",
        "invalid_url",
        "connect_error_uncaused",
        "connect_error_tls",
        "connect_timeout_tls",
        "connect_error_dns_noname",
        "connect_error_not_permitted",
        "connect_error_chain_too_long",
    ),
)
def test_rejects_unsafe_transport_types_causes_and_unknowns(
    error: httpx.HTTPError,
) -> None:
    assert transient_transport_failure(error) is None


# One TLS failure buried under a transport error the ledger would otherwise
# retry, and the same failure buried under a protocol error.
_TLS_UNDER_RESET = ConnectionResetError()
_TLS_UNDER_RESET.__cause__ = ssl.SSLError()
_TLS_UNDER_PROTOCOL = httpcore.RemoteProtocolError("redacted")
_TLS_UNDER_PROTOCOL.__cause__ = ssl.SSLError()


@pytest.mark.parametrize(
    "error",
    (
        _caused(httpx.ConnectError("redacted"), _TLS_UNDER_RESET),
        _caused(httpx.ConnectTimeout("redacted"), _TLS_UNDER_RESET),
        _caused(httpx.ReadTimeout("redacted"), _TLS_UNDER_RESET),
        _caused(
            httpx.RemoteProtocolError("redacted"),
            _TLS_UNDER_PROTOCOL,
        ),
    ),
    ids=(
        "connect_error",
        "connect_timeout",
        "read_timeout",
        "remote_protocol_error",
    ),
)
def test_tls_anywhere_in_bounded_cause_chain_vetoes_retry(
    error: httpx.HTTPError,
) -> None:
    assert transient_transport_failure(error) is None


def _failure(url: str) -> httpx.HTTPError:
    with httpx.Client(trust_env=False, timeout=5) as client:
        with pytest.raises(httpx.HTTPError) as raised:
            client.get(url)
    return raised.value


def test_real_socket_failures_are_read_through_the_http_client(
    tmp_path: Path,
) -> None:
    """The HTTP client re-raises a socket error without a cause, so a declared
    cause in a test hid that no real reset or refusal was retried (#2726)."""

    def reset(connection: socket.socket) -> None:
        connection.recv(1)
        connection.setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
        )

    def untrusted(connection: socket.socket) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(*synthetic_tls_identity(tmp_path))
        context.wrap_socket(connection, server_side=True).close()

    with answering(reset) as port:
        read = _failure(f"http://127.0.0.1:{port}/")
        connect = _failure(f"https://127.0.0.1:{port}/")
    with closing(ReservedPort()) as held:
        refused = _failure(f"http://127.0.0.1:{held.number}/")
    with answering(untrusted) as port:
        certificate = _failure(f"https://127.0.0.1:{port}/")

    assert transient_transport_failure(read) == "transport_read_error"
    assert transient_transport_failure(connect) == "transport_connect_error"
    assert transient_transport_failure(refused) == "transport_connect_error"
    assert transient_transport_failure(certificate) is None


@pytest.mark.parametrize(
    "value",
    (
        "-1",
        "3, 4",
        "Mon, 20 Jul 2026 13:20:30 GMT, 4",
        "Mon, 20 Jul 2026 13:19:59 GMT",
        "Monday, 20-Jul-26 13:20:30 GMT",
        "redacted",
    ),
    ids=(
        "negative",
        "list_of_seconds",
        "list_of_dates",
        "date_in_the_past",
        "obsolete_date_format",
        "unparseable",
    ),
)
def test_retry_after_accepts_bounded_canonical_values_only(value: str) -> None:
    # A wait of up to a day is read whole, so recovery can honour it; only a
    # request's own retries are limited to a minute. A longer wait reads as a
    # day, never as no wait at all (#2432).
    now = 1_784_553_600.0
    assert 0.0 == retry_after_seconds("0", now=now)
    assert 60.0 == retry_after_seconds("60", now=now)
    assert 61.0 == retry_after_seconds("61", now=now)
    assert 86_400.0 == retry_after_seconds("86400", now=now)
    assert 30.0 == retry_after_seconds("Mon, 20 Jul 2026 13:20:30 GMT", now=now)
    assert 3_630.0 == retry_after_seconds("Mon, 20 Jul 2026 14:20:30 GMT", now=now)
    # A date names a fractional wait; it is rounded up, never down.
    assert 30.0 == retry_after_seconds("Mon, 20 Jul 2026 13:20:30 GMT", now=now + 0.5)
    assert retry_after_seconds(value, now=now) is None


@pytest.mark.parametrize(
    "value",
    (
        "86401",
        "100000",
        "999999999",
        "0" * 58 + "100000",
        "9" * 64,
        "Tue, 21 Jul 2026 13:20:01 GMT",
        "Fri, 31 Dec 9999 23:59:59 GMT",
    ),
    ids=(
        "over_a_day",
        "six_digits",
        "nine_digits",
        "padded_to_the_bound",
        "longest_digits",
        "date_over_a_day",
        "furthest_date",
    ),
)
def test_retry_after_longer_than_a_day_reads_as_a_day(value: str) -> None:
    assert 86_400.0 == retry_after_seconds(value, now=1_784_553_600.0)


def test_retry_after_past_its_length_bound_names_no_delay() -> None:
    assert retry_after_seconds("9" * 65, now=1_784_553_600.0) is None


def test_retry_after_hold_takes_the_newest_answer_and_never_blocks_a_start() -> None:
    now = [100.0]
    sleeps: list[float] = []
    pacer = ProviderRequestPacer(
        1.0, clock=lambda: now[0], sleep=lambda delay: sleeps.append(delay)
    )
    assert pacer.retry_after_remaining("rate_limited") is None
    assert pacer.retry_after_remaining("transient") is None
    # The source's newest answer replaces an earlier one, shorter or longer:
    # a Retry-After belongs to the response it came with (#2432).
    pacer.note_retry_after(86_400, kind="rate_limited")
    pacer.note_retry_after(3_600, kind="rate_limited")
    assert pacer.retry_after_remaining("rate_limited") == 3_600
    # Each kind keeps its own hold: a 429's never answers for a 503.
    assert pacer.retry_after_remaining("transient") is None
    pacer.note_retry_after(60, kind="transient")
    pacer.note_retry_after(7_200, kind="transient")
    assert pacer.retry_after_remaining("transient") == 7_200
    assert pacer.retry_after_remaining("rate_limited") == 3_600
    # A noted hold is read by recovery only: a request may still start.
    assert pacer.wait(None) is True
    assert sleeps == []
    assert pacer.remaining_burst() is None
    now[0] += 3_599.5
    assert pacer.retry_after_remaining("rate_limited") == 1
    now[0] += 0.5
    assert pacer.retry_after_remaining("rate_limited") is None
    assert pacer.retry_after_remaining("transient") == 3_600
    # Clearing one kind leaves the other; clearing all leaves none.
    pacer.note_retry_after(600, kind="rate_limited")
    pacer.clear_retry_after("transient")
    assert pacer.retry_after_remaining("transient") is None
    assert pacer.retry_after_remaining("rate_limited") == 600
    pacer.note_retry_after(600, kind="transient")
    pacer.clear_retry_after()
    assert pacer.retry_after_remaining("rate_limited") is None
    assert pacer.retry_after_remaining("transient") is None
    with pytest.raises(ValueError):
        pacer.clear_retry_after("burst_throttled")
    for invalid in (0, -1, 86_401, True, "60"):
        with pytest.raises(ValueError):
            pacer.note_retry_after(invalid, kind="transient")  # type: ignore[arg-type]
    for kind in ("burst_throttled", ""):
        with pytest.raises(ValueError):
            pacer.note_retry_after(60, kind=kind)
        with pytest.raises(ValueError):
            pacer.retry_after_remaining(kind)


def test_pacer_retry_after_reads_only_the_named_adapters_hold() -> None:
    @dataclass(frozen=True)
    class Pacers:
        inventaire: ProviderRequestPacer | None
        hardcover: ProviderRequestPacer | None

    held = ProviderRequestPacer(clock=lambda: 0.0)
    held.note_retry_after(3_600, kind="rate_limited")
    held.note_retry_after(86_400, kind="transient")
    remaining = pacer_retry_after(Pacers(held, None))
    assert 3_600 == remaining("inventaire", "rate_limited")
    assert 86_400 == remaining("inventaire", "transient")
    assert remaining("hardcover", "rate_limited") is None
    assert remaining("google_books", "transient") is None
    assert remaining("__class__", "rate_limited") is None


def test_burst_hold_uses_max_deadline_and_never_renews_on_refusal() -> None:

    now = [0.0]
    pacer = ProviderRequestPacer(
        clock=lambda: now[0], sleep=lambda _: pytest.fail("held")
    )
    assert pacer.remaining_burst() is None
    assert pacer.wait()
    pacer.hold_burst(100)
    now[0] = 18
    pacer.hold_burst(10)
    assert pacer.remaining_burst() == 82
    for _ in range(3):
        with pytest.raises(ProviderFailure) as raised:
            pacer.wait()
        assert raised.value.status is ProviderStatus.RATE_LIMITED
        assert raised.value.category == "shared_burst_throttled"
        assert raised.value.retry_after == 82
    now[0] = 99.1
    assert pacer.remaining_burst() == 1
    now[0] = 100
    assert pacer.remaining_burst() == 0
    assert pacer.wait()


def test_quota_hold_refuses_every_start_until_the_daily_reset() -> None:
    now = [0.0]
    pacer = ProviderRequestPacer(
        clock=lambda: now[0], sleep=lambda _: pytest.fail("held")
    )
    assert pacer.retry_after_remaining("quota_exhausted") is None
    assert pacer.wait()
    pacer.hold_quota(90_000)
    pacer.hold_burst(100)
    now[0] = 50
    # Neither a later, shorter answer nor a success ends the hold.
    pacer.hold_quota(10)
    pacer.clear_retry_after()
    for _ in range(3):
        with pytest.raises(ProviderFailure) as raised:
            pacer.wait()
        assert raised.value.status is ProviderStatus.RATE_LIMITED
        assert raised.value.category == "shared_quota_exhausted"
        assert raised.value.retry_after == 89_950
    assert pacer.retry_after_remaining("quota_exhausted") == 89_950
    assert pacer.retry_after_remaining("rate_limited") is None
    # A lookup the hold stopped at its end is judged just after it.
    now[0] = 90_000
    assert pacer.retry_after_remaining("quota_exhausted") == 1
    assert pacer.wait()
    # A burst met since then is the wait that counts.
    pacer.hold_burst(100)
    assert pacer.retry_after_remaining("quota_exhausted") is None
    now[0] = 90_100
    assert pacer.retry_after_remaining("quota_exhausted") == 1
    now[0] = 90_120
    assert pacer.retry_after_remaining("quota_exhausted") is None
    for invalid in (0, -1, 90_001, True, "60"):
        with pytest.raises(ValueError):
            pacer.hold_quota(invalid)  # type: ignore[arg-type]


def test_burst_update_serializes_with_admission_but_not_http() -> None:

    admitted = Event()
    release = Event()
    pacer = ProviderRequestPacer(clock=lambda: 0.0)

    def request() -> None:
        assert pacer.wait()
        admitted.set()
        assert release.wait(5)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(request)
        assert admitted.wait(5)
        try:
            pacer.hold_burst(100)
            with pytest.raises(ProviderFailure):
                pacer.wait()
        finally:
            release.set()
        future.result(timeout=5)
