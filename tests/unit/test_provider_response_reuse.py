"""A held provider answer is served in place of the network (#1064, ADR-0101).

The session serves a held answer exactly as the live dispatch it replaces,
minus the pacer wait and the request, and the retaining wrapper keeps an
observation's answers only when the observation and every lane of it ended
clean or found too many results. These drive real sessions and adapters over `httpx.MockTransport`
against a real store in a temporary directory.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from mechanical_librarian.adapters.persistence.provider_responses import (
    MAX_PAYLOAD_BYTES,
    SQLiteProviderResponseStore,
)
from mechanical_librarian.adapters.providers import response_reuse
from mechanical_librarian.adapters.providers.audible_catalog_metadata import (
    AudibleCatalogMetadataProvider,
)
from mechanical_librarian.adapters.providers.audnexus_metadata import (
    AudnexusMetadataProvider,
)
from mechanical_librarian.adapters.providers.google_books_metadata import (
    GoogleBooksMetadataProvider,
)
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
    HardcoverPacer,
)
from mechanical_librarian.adapters.providers.inventaire_metadata import (
    InventaireMetadataProvider,
    InventairePacer,
)
from mechanical_librarian.adapters.providers.itunes_search_metadata import (
    ITunesSearchMetadataProvider,
    ITunesSearchPacer,
)
from mechanical_librarian.adapters.providers.open_library_metadata import (
    OpenLibraryMetadataProvider,
    OpenLibraryPacer,
)
from mechanical_librarian.adapters.providers.response_reuse import (
    ProviderResponseReuse,
    RetainingProvider,
    epoch_microseconds,
    provider_response_reuse,
    retaining_provider,
    stored_access_time,
)
from mechanical_librarian.adapters.providers.retry_safety import (
    ProviderFailure,
    ProviderRequestPacer,
    _DiscoveryRequestLedger,
)
from mechanical_librarian.adapters.providers.sdk import (
    BoundedProviderSession,
    ProviderClocks,
    ProviderResponseFacts,
    provider_bounds,
)
from mechanical_librarian.application.failure_diagnostics import (
    provider_result_diagnostics,
)
from mechanical_librarian.application.metadata_report import (
    MetadataDiscoveryPlan,
    MetadataProvider,
    ProviderResult,
)
from mechanical_librarian.application.provider_evidence import (
    ProviderIncompleteCause,
    ProviderIncompleteCauseRecord,
)
from mechanical_librarian.domain.metadata_report import (
    ProviderObservation,
    ProviderStatus,
    provider_access_time,
)
from tests.support.audiobook_providers import asin_plan, payload, work_plan
from tests.support.google_books import (
    discovery_plan,
    identifier_first_plan,
    volume,
)
from tests.support.hardcover_evidence import (
    hardcover_answer,
    isbn_claim,
    isbn_lookup,
    work_lookup,
)

_URL = "https://provider.invalid/v1/records"
_HEADERS = {"Accept": "application/json", "Accept-Encoding": "identity"}
_WALL = 1_700_000_000.123456


class _Pacer:
    def __init__(self) -> None:
        self.waits = 0

    def wait(self, deadline: float | None, *, cost: int = 1) -> bool:
        self.waits += 1
        return True

    def clear_retry_after(self, kind: str | None = None) -> None:
        self.cleared = kind


def _store(tmp_path: Path) -> SQLiteProviderResponseStore:
    return SQLiteProviderResponseStore.open(tmp_path / "provider-responses.sqlite")


def _rows(store: SQLiteProviderResponseStore) -> int:
    (count,) = store._connection.execute(
        "SELECT count(*) FROM provider_responses"
    ).fetchone()
    return int(count)


def _clocks(wall: float = _WALL) -> ProviderClocks:
    return ProviderClocks(
        clock=lambda: 0.0,
        wall_clock=lambda: wall,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


def _session(
    handler: Callable[[httpx.Request], httpx.Response],
    reuse: ProviderResponseReuse | None,
    *,
    pacer: _Pacer | None = None,
    wall: float = _WALL,
) -> BoundedProviderSession:
    return BoundedProviderSession(
        "provider",
        httpx.Client(transport=httpx.MockTransport(handler)),
        provider_bounds(
            65_536,
            5.0,
            attempts_per_request=3,
            attempts_per_observation=9,
            aggregate_multiple=9,
            aggregate_ceiling_bytes=2_097_152,
        ),
        _DiscoveryRequestLedger("provider", "v1"),
        pacer=cast(ProviderRequestPacer, pacer),
        clocks=_clocks(wall),
        responses=reuse,
    )


def _unclassified(_: ProviderResponseFacts) -> ProviderFailure | None:
    return None


def _ask(
    session: BoundedProviderSession, query: str = "value", **arguments: Any
) -> dict[str, Any]:
    return session.request_json(
        _URL,
        params={"q": query},
        headers=_HEADERS,
        deadline=arguments.pop("deadline", None),
        classify=arguments.pop("classify", _unclassified),
        **arguments,
    )


def _json(payload: object) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _: httpx.Response(
        200, headers={"content-type": "application/json"}, json=payload
    )


def _never(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected request to {request.url.host}")


def _held(
    tmp_path: Path, payload: object = None
) -> tuple[SQLiteProviderResponseStore, ProviderResponseReuse]:
    store = _store(tmp_path)
    reuse = ProviderResponseReuse(store, "open_library", False)
    _ask(_session(_json({"value": 1} if payload is None else payload), reuse))
    reuse.settle(True)
    return store, ProviderResponseReuse(store, "open_library", False)


def test_a_held_answer_is_served_without_pacing_or_network(tmp_path: Path) -> None:
    store = _store(tmp_path)
    live_pacer, sent = _Pacer(), []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _json({"value": 1})(request)

    reuse = ProviderResponseReuse(store, "open_library", False)
    live = _session(answer, reuse, pacer=live_pacer)
    assert _ask(live) == {"value": 1}
    reuse.settle(True)
    assert (len(sent), live_pacer.waits, _rows(store)) == (1, 1, 1)

    reused_pacer = _Pacer()
    reused = _session(
        _never, ProviderResponseReuse(store, "open_library", False), pacer=reused_pacer
    )
    assert _ask(reused) == {"value": 1}
    assert reused_pacer.waits == 0
    assert (reused.attempt_count, reused.retry_count) == (1, 0)
    assert reused.remaining_response_bytes == live.remaining_response_bytes
    (record,) = reused.attempt_records
    # The attempt reads as the live one did.
    assert reused.attempt_records == live.attempt_records
    # The session reports when the held answer was fetched, not now.
    assert reused.accessed_at == live.accessed_at == "2023-11-14T22:13:20.123456Z"
    store.close()


def test_the_latest_time_the_store_admits_is_served_as_that_time(
    tmp_path: Path,
) -> None:
    """A float of seconds rounds this microsecond past the last date a report
    can name; the stored whole number is converted as it is."""
    store = _store(tmp_path)
    latest = 253_402_300_799_999_999
    reuse = ProviderResponseReuse(store, "open_library", False)
    digest = reuse.digest("GET", _URL, {"q": "value"}, None)
    store.commit("open_library", ((digest, latest, b'{"value": 1}'),))
    session = _session(_never, reuse)
    assert _ask(session) == {"value": 1}
    assert session.accessed_at == "9999-12-31T23:59:59.999999Z"
    store.close()


@pytest.mark.parametrize(
    "timestamp", (_WALL, 253_402_300_798.9999), ids=("now", "latest_year")
)
def test_an_answer_is_dated_to_the_microsecond_a_report_names(
    timestamp: float,
) -> None:
    assert stored_access_time(epoch_microseconds(timestamp)) == provider_access_time(
        timestamp
    )


def _google(
    handler: Callable[[httpx.Request], httpx.Response],
    store: SQLiteProviderResponseStore,
    *,
    wall: float = _WALL,
    refresh: bool = False,
    api_key: str | None = None,
) -> MetadataProvider:
    reuse = ProviderResponseReuse(store, "google_books", refresh)
    return RetainingProvider(
        GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            api_key=api_key,
            clock=lambda: 0.0,
            wall_clock=lambda: wall,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
            responses=reuse,
        ),
        reuse,
    )


def _volumes(_: httpx.Request) -> httpx.Response:
    return _json({"totalItems": 1, "items": [volume()]})(_)


def test_a_reused_observation_reads_exactly_as_the_live_one(tmp_path: Path) -> None:
    store = _store(tmp_path)
    live = _google(_volumes, store).observe(discovery_plan())
    assert live.observation.status is ProviderStatus.CANDIDATES
    stored = _rows(store)
    assert stored == live.observation.request_accounting.initial_dispatches > 1

    # A later clock: everything the report keeps still comes from the answers.
    reused = _google(_never, store, wall=_WALL + 86_400).observe(discovery_plan())
    assert reused.observation == live.observation
    assert reused.evidence.accessed_at == live.evidence.accessed_at
    assert provider_result_diagnostics(
        reused.observation, reused.evidence
    ) == provider_result_diagnostics(live.observation, live.evidence)
    live_records = live.evidence.attempt_records or ()
    reused_records = reused.evidence.attempt_records or ()
    assert [
        (value.ordinal, value.category, value.outcome) for value in reused_records
    ] == [(value.ordinal, value.category, value.outcome) for value in live_records]
    # A hit writes nothing.
    assert _rows(store) == stored
    store.close()


def test_an_adapter_built_with_the_store_reads_back_what_it_kept(
    tmp_path: Path,
) -> None:
    """The two factories an adapter is composed through join one store."""
    store = _store(tmp_path)

    def observe(handler: Callable[[httpx.Request], httpx.Response]) -> ProviderResult:
        reuse = provider_response_reuse(store, "google_books", False)
        provider = GoogleBooksMetadataProvider(
            "google_books",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            clock=lambda: 0.0,
            wall_clock=lambda: _WALL,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
            responses=reuse,
        )
        return retaining_provider(provider, reuse).observe(discovery_plan())

    live = observe(_volumes)
    assert live.observation.status is ProviderStatus.CANDIDATES
    assert observe(_never).observation == live.observation
    store.close()


def test_an_observation_kept_for_reuse_still_ends_at_its_deadline(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    result = _google(_never, store).observe(identifier_first_plan(), deadline=0.0)
    assert result.observation.status is ProviderStatus.INCOMPLETE
    assert result.observation.request_accounting.initial_dispatches == 0
    store.close()


def test_the_largest_body_an_adapter_may_accept_is_kept(tmp_path: Path) -> None:
    store = _store(tmp_path)
    body = b'{"value":"' + b"x" * (MAX_PAYLOAD_BYTES - 12) + b'"}'
    assert len(body) == MAX_PAYLOAD_BYTES

    def answer(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "application/json"}, content=body
        )

    reuse = ProviderResponseReuse(store, "open_library", False)
    live = _ask(_session(answer, reuse), maximum_bytes=MAX_PAYLOAD_BYTES)
    reuse.settle(True)

    # A held body exactly at the request's bound is served, as a live one is.
    again = _session(_never, ProviderResponseReuse(store, "open_library", False))
    assert _ask(again, maximum_bytes=MAX_PAYLOAD_BYTES) == live
    store.close()


def test_a_held_answer_to_a_query_retry_is_counted_as_one(tmp_path: Path) -> None:
    store = _store(tmp_path)

    def observe(handler: Callable[[httpx.Request], httpx.Response]) -> int:
        reuse = ProviderResponseReuse(store, "open_library", False)
        session = _session(handler, reuse)
        _ask(session, "first")
        _ask(session, "second", query_retry=True)
        _ask(session, "third", query_retry=True)
        reuse.settle(True)
        return session.retry_count

    assert observe(_json({"value": 1})) == 2
    assert observe(_never) == 2
    store.close()


@pytest.mark.parametrize("keeps_budget", (False, True), ids=("ends_budget", "keeps"))
def test_a_held_body_over_the_current_bound_is_oversized(
    tmp_path: Path, keeps_budget: bool
) -> None:
    store, reuse = _held(tmp_path, {"value": "x" * 200})
    session = _session(_never, reuse)
    before = session.remaining_response_bytes
    with pytest.raises(ProviderFailure) as raised:
        _ask(session, maximum_bytes=64, oversize_keeps_budget=keeps_budget)
    assert raised.value.status is ProviderStatus.OVERSIZED
    assert session.remaining_response_bytes == (before if keeps_budget else 0)
    (record,) = session.attempt_records
    assert (record.category, record.outcome) == ("response_oversized", "terminal")
    store.close()


def test_a_hit_past_the_deadline_stops_before_dispatch(tmp_path: Path) -> None:
    store, reuse = _held(tmp_path)
    session = _session(_never, reuse)
    with pytest.raises(ProviderFailure) as raised:
        _ask(session, deadline=0.0)
    assert raised.value.status is ProviderStatus.INCOMPLETE
    assert session.incomplete_causes == (
        ProviderIncompleteCauseRecord(ProviderIncompleteCause.DEADLINE),
    )
    assert (session.attempt_count, session.attempt_records) == (0, ())
    store.close()


def test_an_observation_with_a_failed_lane_keeps_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["q"].startswith("isbn:"):
            other = volume()
            other["volumeInfo"]["title"] = "Different Book"
            other["volumeInfo"]["authors"] = ["Other Author"]
            return _json({"totalItems": 1, "items": [other]})(request)
        return httpx.Response(503, headers={"content-type": "application/json"})

    result = _google(answer, store).observe(identifier_first_plan())
    assert result.observation.status is ProviderStatus.CANDIDATES
    assert ProviderStatus.UNAVAILABLE in {
        lane.status for lane in result.observation.lanes
    }
    assert _rows(store) == 0
    store.close()


def test_a_refused_answer_is_never_kept_even_when_its_lane_ends_clean(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    reuse = ProviderResponseReuse(store, "hardcover", False)
    session = _session(_json({"value": 1}), reuse)
    _ask(session, "kept")
    _ask(session, "refused")
    session.mark_response_attempt("response_malformed")
    reuse.settle(True)
    assert _rows(store) == 1
    assert session.attempt_records[-1].outcome == "terminal"

    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.params["q"])
        return _json({"value": 1})(request)

    replay = _session(answer, ProviderResponseReuse(store, "hardcover", False))
    _ask(replay, "kept")
    _ask(replay, "refused")
    assert asked == ["refused"]
    store.close()


def test_a_held_answer_its_adapter_now_refuses_is_removed(tmp_path: Path) -> None:
    store, reuse = _held(tmp_path)
    session = _session(_never, reuse)
    _ask(session)
    session.mark_response_attempt("response_malformed")
    assert session.attempt_records[-1].outcome == "terminal"
    assert _rows(store) == 0
    store.close()


def test_a_held_body_the_reader_now_refuses_is_removed(tmp_path: Path) -> None:
    store = _store(tmp_path)
    reuse = ProviderResponseReuse(store, "open_library", False)
    digest = reuse.digest("GET", _URL, {"q": "value"}, None)
    store.commit("open_library", ((digest, 1, b"not json"),))

    with pytest.raises(ProviderFailure) as refused:
        _ask(_session(_never, reuse))
    assert refused.value.status is ProviderStatus.MALFORMED
    assert _rows(store) == 0

    # The request is asked live the next time, and its answer is kept again.
    again = ProviderResponseReuse(store, "open_library", False)
    assert _ask(_session(_json({"value": 2}), again)) == {"value": 2}
    again.settle(True)
    assert _rows(store) == 1
    store.close()


def _hardcover(
    handler: Callable[[httpx.Request], httpx.Response],
    store: SQLiteProviderResponseStore,
    sent: list[dict[str, object]],
    *,
    wall: float = _WALL,
) -> MetadataProvider:
    def record(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return handler(request)

    reuse = ProviderResponseReuse(store, "hardcover", False)
    return RetainingProvider(
        HardcoverMetadataProvider(
            "catalogue",
            httpx.Client(transport=httpx.MockTransport(record)),
            262_144,
            clock=lambda: 0.0,
            wall_clock=lambda: wall,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
            responses=reuse,
        ),
        reuse,
    )


def _lookup(value: object) -> MetadataDiscoveryPlan:
    # Every adapter also answers a single lookup, which the protocol, written
    # for the report's plan, does not name.
    return cast(MetadataDiscoveryPlan, value)


def test_a_hardcover_declared_error_keeps_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    sent: list[dict[str, object]] = []
    observation = (
        _hardcover(_json({"errors": [{"message": "declared"}]}), store, sent)
        .observe(_lookup(isbn_lookup((isbn_claim(),))))
        .observation
    )
    assert observation.status is ProviderStatus.UNAVAILABLE
    assert (len(sent), _rows(store)) == (1, 0)
    store.close()


def _book(book_id: int) -> dict[str, object]:
    return {
        "id": book_id,
        "title": "Current title",
        "canonical_id": None,
        "release_date": "2001-02-03",
        "contributions": [
            {"id": book_id, "contribution": None, "author": {"id": 7, "name": "Ada"}}
        ],
    }


def _wide_books(request: httpx.Request) -> httpx.Response:
    """Six books, one too many, unless the first author alone is asked for."""
    wide = len(json.loads(request.content)["variables"]["authors"]) > 1
    books = [_book(index) for index in range(1, 7)] if wide else []
    return httpx.Response(200, json=hardcover_answer(request, [], books))


def test_a_hardcover_narrowing_retry_keeps_both_answers(tmp_path: Path) -> None:
    """The answer that found too many is kept too, so the replay takes the
    same path and the observation keeps its date (#2879)."""
    store = _store(tmp_path)
    lookup = _lookup(work_lookup(authors=("Ada Example", "Bea Example")))
    sent: list[dict[str, object]] = []
    live = _hardcover(_wide_books, store, sent).observe(lookup)
    assert live.observation.status is ProviderStatus.NO_MATCH
    assert (len(sent), _rows(store)) == (2, 2)

    reused = _hardcover(_never, store, [], wall=_WALL + 86_400).observe(lookup)
    _assert_reads_the_same(reused, live)
    assert _rows(store) == 2
    store.close()


def test_a_narrowing_retry_that_fails_keeps_neither_answer(tmp_path: Path) -> None:
    store = _store(tmp_path)

    def answer(request: httpx.Request) -> httpx.Response:
        if len(json.loads(request.content)["variables"]["authors"]) > 1:
            return _wide_books(request)
        return _json({"errors": [{"message": "declared"}]})(request)

    lookup = _lookup(work_lookup(authors=("Ada Example", "Bea Example")))
    result = _hardcover(answer, store, []).observe(lookup)
    assert result.observation.status is ProviderStatus.UNAVAILABLE
    assert _rows(store) == 0
    store.close()


def test_an_answer_reached_through_a_retry_is_not_kept(tmp_path: Path) -> None:
    """The failed dispatch is in the live accounting; a held answer would be
    served in its place and the reused report would lose it."""
    store = _store(tmp_path)
    reuse = ProviderResponseReuse(store, "open_library", False)
    statuses = iter((503, 200))

    def answer(request: httpx.Request) -> httpx.Response:
        if next(statuses) == 503:
            return httpx.Response(503, headers={"content-type": "application/json"})
        return _json({"value": 1})(request)

    session = _session(answer, reuse)
    assert _ask(session) == {"value": 1}
    assert [record.outcome for record in session.attempt_records] == [
        "retry",
        "response_received",
    ]
    reuse.settle(True)
    assert _rows(store) == 0

    # Asked again without a failure, the answer is kept.
    again = ProviderResponseReuse(store, "open_library", False)
    _ask(_session(_json({"value": 1}), again))
    again.settle(True)
    assert _rows(store) == 1
    store.close()


def test_a_refused_request_beside_a_kept_one_reads_the_same_when_reused(
    tmp_path: Path,
) -> None:
    """A 404 a source answers for one request does not stop the others being
    kept: it is asked again each time, so the accounting is the live one."""
    store = _store(tmp_path)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["q"] == "missing":
            return httpx.Response(404, headers={"content-type": "application/json"})
        return _json({"value": 1})(request)

    def observe(wall: float) -> tuple[list[str], str | None, list[str]]:
        reuse = ProviderResponseReuse(store, "open_library", False)
        sent: list[str] = []

        def counted(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.params["q"])
            return answer(request)

        session = _session(counted, reuse, wall=wall)
        with pytest.raises(ProviderFailure):
            _ask(session, "missing")
        assert _ask(session) == {"value": 1}
        reuse.settle(True)
        return (
            [record.outcome for record in session.attempt_records],
            session.accessed_at,
            sent,
        )

    outcomes, accessed_at, sent = observe(_WALL)
    assert (sent, _rows(store)) == (["missing", "value"], 1)
    assert accessed_at == "2023-11-14T22:13:20.123456Z"
    # A day later the refused request goes first and live, so the observation
    # is dated then; its counts and outcomes are the live ones.
    assert observe(_WALL + 86_400) == (
        outcomes,
        "2023-11-15T22:13:20.123456Z",
        ["missing"],
    )
    store.close()


def test_a_live_first_lane_beside_held_later_lanes_still_observes(
    tmp_path: Path,
) -> None:
    """Every lane states the observation's one access time, so it is set by
    the first dispatch and a held answer served later never moves it."""
    store = _store(tmp_path)
    first: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        first.append(request)
        return _volumes(request)

    live = _google(answer, store).observe(discovery_plan())
    stored = _rows(store)
    assert stored > 1
    store.discard(
        "google_books",
        ProviderResponseReuse(store, "google_books", False).digest(
            "GET", str(first[0].url), None, None
        ),
    )
    assert _rows(store) == stored - 1

    sent: list[httpx.Request] = []

    def counted(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _volumes(request)

    mixed = _google(counted, store, wall=_WALL + 86_400).observe(discovery_plan())
    assert (len(sent), mixed.observation.status) == (1, live.observation.status)
    assert mixed.evidence.accessed_at == "2023-11-15T22:13:20.123456Z"
    # The answer it kept is dated to its first live dispatch, so a third run
    # served wholly from the store reads as the second.
    assert _rows(store) == stored
    again = _google(_never, store, wall=_WALL + 2 * 86_400).observe(discovery_plan())
    assert again.observation == mixed.observation
    assert again.evidence.accessed_at == mixed.evidence.accessed_at
    store.close()


def test_a_google_books_key_never_reaches_the_digest_or_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The key is sent, but no key or digest input carries it (S4).

    The key travels in a header, and headers never enter the request key.
    """
    key = "synthetic-google-key-0123456789"
    store = _store(tmp_path)
    wire: list[httpx.Request] = []
    inputs: list[bytes] = []
    canonical = response_reuse._canonical_request

    def capture(*arguments: Any) -> bytes:
        inputs.append(canonical(*arguments))
        return inputs[-1]

    monkeypatch.setattr(response_reuse, "_canonical_request", capture)

    def answer(request: httpx.Request) -> httpx.Response:
        wire.append(request)
        return _volumes(request)

    _google(answer, store, api_key=key).observe(discovery_plan())
    store.close()
    assert wire and all(
        key in str(request.url) or request.headers.get("x-goog-api-key") == key
        for request in wire
    )
    assert inputs and not any(key.encode() in value for value in inputs)
    assert key.encode() not in (tmp_path / "provider-responses.sqlite").read_bytes()


def test_a_research_asks_live_and_replaces_the_held_answer(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _google(_volumes, store).observe(identifier_first_plan())
    (old,) = store._connection.execute(
        "SELECT fetched_at_us FROM provider_responses"
    ).fetchone()

    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return _volumes(request)

    later = _google(answer, store, wall=_WALL + 7 * 86_400, refresh=True)
    later.observe(identifier_first_plan())
    assert len(sent) == 1
    assert store._connection.execute(
        "SELECT count(*),max(fetched_at_us) FROM provider_responses"
    ).fetchone() == (1, old + 7 * 86_400 * 1_000_000)
    store.close()


def _gone(_: httpx.Request) -> httpx.Response:
    return httpx.Response(404, headers={"content-type": "application/json"})


def _missing(response: ProviderResponseFacts) -> ProviderFailure | None:
    """Read a 404 as each adapter does: the source has no such record."""
    if response.status_code == 404:
        return ProviderFailure(ProviderStatus.NO_MATCH)
    return None


def _too_large_to_hold(_: httpx.Request) -> httpx.Response:
    return _json({"value": "x" * 200})(_)


@pytest.mark.parametrize("outcome", ("gone", "refused", "retried", "too_large"))
def test_a_research_that_keeps_no_answer_removes_the_held_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """The next ordinary read asks again; it never reads what the re-search
    found to be no longer so (#2529)."""
    store, _ = _held(tmp_path)
    research = ProviderResponseReuse(store, "open_library", True)
    answers = {
        "gone": iter([_gone]),
        "refused": iter([_json({"value": 2})]),
        "retried": iter([lambda _: httpx.Response(503), _json({"value": 2})]),
        "too_large": iter([_too_large_to_hold]),
    }[outcome]
    session = _session(lambda request: next(answers)(request), research)
    if outcome == "too_large":
        monkeypatch.setattr(response_reuse, "MAX_PAYLOAD_BYTES", 64)
    if outcome == "gone":
        with pytest.raises(ProviderFailure):
            _ask(session, classify=_missing)
    else:
        _ask(session)
    if outcome == "refused":
        session.mark_response_attempt("response_malformed")
    assert _rows(store) == 1
    research.settle(True)
    assert _rows(store) == 0

    ordinary = _session(
        _json({"value": 3}), ProviderResponseReuse(store, "open_library", False)
    )
    assert _ask(ordinary) == {"value": 3}
    store.close()


@pytest.mark.parametrize(
    ("status", "clean"),
    ((404, False), (429, True), (503, True), (500, True), (200, True)),
    ids=("not_clean", "http_429", "http_503", "http_500", "unreadable"),
)
def test_a_failed_research_leaves_what_is_held(
    tmp_path: Path, status: int, clean: bool
) -> None:
    """An adapter may end clean without an optional read that failed. The
    failure says nothing about the record, so what is held still stands."""
    store, _ = _held(tmp_path)
    research = ProviderResponseReuse(store, "open_library", True)

    def answer(_: httpx.Request) -> httpx.Response:
        headers = {"content-type": "application/json"}
        return httpx.Response(status, headers=headers, content=b"{")

    with pytest.raises(ProviderFailure):
        _ask(_session(answer, research), classify=_missing)
    research.settle(clean)
    assert _ask(
        _session(_never, ProviderResponseReuse(store, "open_library", False))
    ) == {"value": 1}
    store.close()


@pytest.mark.parametrize("beside", ("nothing", "live", "failed"))
def test_a_held_answer_the_adapter_no_longer_reads_goes_live_next(
    tmp_path: Path, beside: str
) -> None:
    """An adapter may refuse a held body after the session read it. Kept, it
    would be refused at every reading. A live request that failed may be to
    blame instead, so what is held then stands."""
    store, reuse = _held(tmp_path)
    session = _session(_json({"value": 2}) if beside == "live" else _gone, reuse)
    assert _ask(session) == {"value": 1}
    if beside == "live":
        _ask(session, "other")
    elif beside == "failed":
        with pytest.raises(ProviderFailure):
            _ask(session, "other")
    reuse.settle(False, refused=True)
    assert _rows(store) == (1 if beside == "failed" else 0)
    store.close()


@pytest.mark.parametrize("lanes", ("work", "isbn_and_work"))
def test_a_held_answer_refused_by_its_adapter_heals(tmp_path: Path, lanes: str) -> None:
    """Also when the refusal sends the book's other lane out to ask live."""
    plan = discovery_plan() if lanes == "work" else identifier_first_plan()
    store = _store(tmp_path)

    def observed() -> set[ProviderStatus]:
        observation = _google(_volumes, store).observe(plan).observation
        return {observation.status, *(lane.status for lane in observation.lanes)}

    well = observed()
    assert ProviderStatus.CANDIDATES in well
    assert ProviderStatus.MALFORMED not in well
    held = store._connection.execute(
        "SELECT digest,fetched_at_us FROM provider_responses"
    ).fetchall()
    # As if an older build had kept what this one cannot read.
    unread = b'{"error":{"code":503}}'
    store.commit("google_books", tuple((digest, at, unread) for digest, at in held))
    assert ProviderStatus.MALFORMED in observed()
    assert observed() == well
    store.close()


def test_a_held_answer_over_a_lowered_bound_goes_live_next(tmp_path: Path) -> None:
    store, reuse = _held(tmp_path)
    with pytest.raises(ProviderFailure):
        _ask(_session(_never, reuse), maximum_bytes=4)
    reuse.settle(False, refused=True)
    assert _rows(store) == 0
    store.close()


def test_a_late_research_leaves_a_newer_answer(tmp_path: Path) -> None:
    store, _ = _held(tmp_path)
    late = ProviderResponseReuse(store, "open_library", True)
    with pytest.raises(ProviderFailure):
        _ask(_session(_gone, late, wall=_WALL + 1), classify=_missing)
    newer = ProviderResponseReuse(store, "open_library", True)
    _ask(_session(_json({"value": 2}), newer, wall=_WALL + 2))
    newer.settle(True)
    late.settle(True)
    ordinary = _session(_never, ProviderResponseReuse(store, "open_library", False))
    assert _ask(ordinary) == {"value": 2}
    store.close()


def test_a_research_outlasts_a_read_that_overlapped_it(tmp_path: Path) -> None:
    """What another book's reading kept while the re-search ran was asked for
    before the source said that the record is gone."""
    store, _ = _held(tmp_path)
    late = ProviderResponseReuse(store, "open_library", True)
    session = _session(_gone, late, wall=_WALL + 10)
    with pytest.raises(ProviderFailure):
        _ask(session, "other", classify=_missing)
    overlapping = ProviderResponseReuse(store, "open_library", True)
    _ask(_session(_json({"value": 1}), overlapping, wall=_WALL + 15))
    overlapping.settle(True)
    session._clocks = _clocks(_WALL + 20)
    with pytest.raises(ProviderFailure):
        _ask(session, classify=_missing)
    late.settle(True)
    assert _rows(store) == 0
    store.close()


def test_a_research_removes_only_what_it_asked_for(tmp_path: Path) -> None:
    store = _store(tmp_path)
    kept = ProviderResponseReuse(store, "open_library", False)
    session = _session(_json({"value": 1}), kept)
    for query in ("replaced", "gone", "not_asked"):
        _ask(session, query)
    kept.settle(True)

    def answer(request: httpx.Request) -> httpx.Response:
        found = request.url.params["q"] == "replaced"
        return (_json({"value": 2}) if found else _gone)(request)

    research = ProviderResponseReuse(store, "open_library", True)
    again = _session(answer, research, wall=_WALL + 7 * 86_400)
    _ask(again, "replaced")
    with pytest.raises(ProviderFailure):
        _ask(again, "gone", classify=_missing)
    research.settle(True)

    ordinary = _session(_never, ProviderResponseReuse(store, "open_library", False))
    assert _ask(ordinary, "replaced") == {"value": 2}
    assert _ask(ordinary, "not_asked") == {"value": 1}
    assert _rows(store) == 2
    store.close()


def test_a_research_that_finds_the_record_gone_is_not_undone(tmp_path: Path) -> None:
    """The same through one adapter: a removed audiobook stays unmatched."""
    store = _store(tmp_path)

    def observe(
        handler: Callable[[httpx.Request], httpx.Response], refresh: bool
    ) -> ProviderStatus:
        reuse = ProviderResponseReuse(store, "audnexus", refresh)
        provider = AudnexusMetadataProvider(
            "audnexus",
            httpx.Client(transport=httpx.MockTransport(handler)),
            262_144,
            5.0,
            marketplaces=("us",),
            clock=lambda: 0.0,
            wall_clock=lambda: _WALL,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
            responses=reuse,
        )
        result = RetainingProvider(provider, reuse).observe(asin_plan())
        return result.observation.status

    def present(request: httpx.Request) -> httpx.Response:
        chapters = request.url.path.endswith("/chapters")
        return _json(payload("audnexus_chapters" if chapters else "audnexus_book"))(
            request
        )

    assert observe(present, False) is ProviderStatus.CANDIDATES
    assert observe(_never, False) is ProviderStatus.CANDIDATES
    assert observe(_gone, True) is ProviderStatus.NO_MATCH
    assert observe(_gone, False) is ProviderStatus.NO_MATCH
    store.close()


class _Failing:
    def __init__(self, session: BoundedProviderSession) -> None:
        self.session = session

    def observe(self, plan: object, *, deadline: float | None = None) -> ProviderResult:
        _ask(self.session)
        raise RuntimeError("adapter fault")


def test_an_adapter_failure_discards_what_it_held(tmp_path: Path) -> None:
    store = _store(tmp_path)
    reuse = ProviderResponseReuse(store, "open_library", False)
    provider = RetainingProvider(
        cast(MetadataProvider, _Failing(_session(_json({"value": 1}), reuse))), reuse
    )
    with pytest.raises(RuntimeError):
        provider.observe(discovery_plan())
    assert _rows(store) == 0
    store.close()


def _digest(
    adapter: str,
    url: str,
    params: dict[str, str] | httpx.QueryParams | None = None,
    content: bytes | None = None,
    method: str = "GET",
) -> str:
    reuse = provider_response_reuse(
        cast(SQLiteProviderResponseStore, object()), adapter, False
    )
    assert reuse is not None
    return reuse.digest(method, url, params, content)


def test_a_held_answer_is_found_under_the_same_name_by_a_later_version() -> None:
    """ADR-0101, decision 10: the store outlives a rebuild. A request's name
    changes only with its adapter's revision, else every held answer is asked
    for again. Change this value only when `_REVISIONS` is raised."""
    assert (
        _digest("open_library", _URL, {"q": "value"})
        == "b7793c7e1d348eeefea1b38d4248d83ca2c356cf55d5a6cb05441029a7efbfca"
    )


@pytest.mark.parametrize(
    ("first", "second"),
    (
        (
            ("audible_catalog", "https://api.audible.com/1.0/catalog/products"),
            ("audible_catalog", "https://api.audible.co.uk/1.0/catalog/products"),
        ),
        (
            ("audnexus", "https://api.audnex.us/books/B0", {"region": "us"}),
            ("audnexus", "https://api.audnex.us/books/B0", {"region": "uk"}),
        ),
        (
            (
                "inventaire",
                "https://inventaire.io/api/entities",
                httpx.QueryParams([("uris", "isbn:1"), ("uris", "isbn:2")]),
            ),
            (
                "inventaire",
                "https://inventaire.io/api/entities",
                httpx.QueryParams([("uris", "isbn:1"), ("uris", "isbn:3")]),
            ),
        ),
        (
            (
                "hardcover",
                "https://api.hardcover.app/v1/graphql",
                None,
                b'{"a":1}',
                "POST",
            ),
            (
                "hardcover",
                "https://api.hardcover.app/v1/graphql",
                None,
                b'{"a":2}',
                "POST",
            ),
        ),
        (
            ("hardcover", "https://api.hardcover.app/v1/graphql", None, None, "GET"),
            ("hardcover", "https://api.hardcover.app/v1/graphql", None, None, "POST"),
        ),
    ),
    ids=(
        "audible_host",
        "audnexus_region",
        "inventaire_values",
        "hardcover_body",
        "method",
    ),
)
def test_each_request_fact_an_adapter_varies_is_in_the_key(
    first: tuple[Any, ...], second: tuple[Any, ...]
) -> None:
    assert _digest(*first) != _digest(*second)


def test_query_order_is_not_in_the_key() -> None:
    url = "https://openlibrary.org/search.json"
    assert _digest("open_library", url, {"q": "a", "fields": "b"}) == _digest(
        "open_library", url + "?fields=b", {"q": "a"}
    )
    assert _digest(
        "inventaire", url, httpx.QueryParams([("x", "1"), ("y", "2")])
    ) == _digest("inventaire", url, httpx.QueryParams([("y", "2"), ("x", "1")]))


def test_a_session_without_a_store_reads_the_wall_clock_as_before() -> None:
    reads: list[float] = []

    def wall() -> float:
        reads.append(_WALL)
        return _WALL

    session = BoundedProviderSession(
        "provider",
        httpx.Client(transport=httpx.MockTransport(_json({"value": 1}))),
        provider_bounds(
            65_536,
            5.0,
            attempts_per_request=3,
            attempts_per_observation=9,
            aggregate_multiple=9,
            aggregate_ceiling_bytes=2_097_152,
        ),
        _DiscoveryRequestLedger("provider", "v1"),
        clocks=ProviderClocks(
            clock=lambda: 0.0, wall_clock=wall, sleep=lambda _: None, jitter=lambda: 0.0
        ),
    )
    _ask(session, "one")
    _ask(session, "two")
    assert len(reads) == 1


def _assert_reads_the_same(reused: ProviderResult, live: ProviderResult) -> None:
    assert reused.observation == live.observation
    assert reused.evidence == live.evidence
    assert reused.cover_descriptors == live.cover_descriptors
    assert provider_result_diagnostics(
        reused.observation, reused.evidence
    ) == provider_result_diagnostics(live.observation, live.evidence)


def _wide_open_library(_: httpx.Request) -> httpx.Response:
    docs = [
        {
            "key": f"/works/OL{index}W",
            "author_name": ["Ada Example"],
            "author_key": ["OL7A"],
            "edition_key": [f"OL{index}M"],
            "editions": {"docs": [{"key": f"/books/OL{index}M"}]},
        }
        for index in range(1, 4)
    ]
    return _json({"docs": docs})(_)


def _wide_inventaire(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/api/search":
        rows = [
            {"id": f"Q{index}", "type": "works", "uri": f"wd:Q{index}"}
            for index in range(3)
        ]
        return _json({"results": rows})(request)
    entities = {
        uri: {
            "uri": uri,
            "labels": {"en": "Ada Example"},
            "claims": {}
            if uri == "wd:Q42"
            else {"wdt:P1476": ["Example Book"], "wdt:P50": ["wd:Q42"]},
        }
        for uri in request.url.params.get_list("uris")
    }
    return _json({"entities": entities, "redirects": {}})(request)


def _wide_page(name: str, rows: str, identity: str) -> Callable[..., httpx.Response]:
    page = payload(name)
    page[rows] = [
        {**page[rows][0], identity: value}
        for value in (
            [f"B0{index:08d}" for index in range(6)]
            if identity == "asin"
            else [page[rows][0][identity] + index for index in range(6)]
        )
    ]
    return _json(page)


def _ebook_work_plan() -> MetadataDiscoveryPlan:
    plan = identifier_first_plan()
    return MetadataDiscoveryPlan(plan.local_claims, plan.lanes[:1])


# Every source that can answer with more than its adapter reads, with an
# answer that is too wide however the search is narrowed.
_WIDE: dict[
    str,
    tuple[
        Callable[..., MetadataProvider],
        Callable[..., ProviderRequestPacer],
        Callable[[httpx.Request], httpx.Response],
        Callable[[], MetadataDiscoveryPlan],
    ],
] = {
    "audible_catalog": (
        AudibleCatalogMetadataProvider,
        ProviderRequestPacer,
        _wide_page("audible_search", "products", "asin"),
        work_plan,
    ),
    "google_books": (
        GoogleBooksMetadataProvider,
        ProviderRequestPacer,
        _json(
            {
                "totalItems": 6,
                "items": [volume(f"volume_{index}") for index in range(6)],
            }
        ),
        _ebook_work_plan,
    ),
    "hardcover": (
        HardcoverMetadataProvider,
        HardcoverPacer,
        lambda request: httpx.Response(
            200,
            json=hardcover_answer(request, [], [_book(index) for index in range(1, 7)]),
        ),
        _ebook_work_plan,
    ),
    "inventaire": (
        InventaireMetadataProvider,
        InventairePacer,
        _wide_inventaire,
        _ebook_work_plan,
    ),
    "itunes_search": (
        ITunesSearchMetadataProvider,
        ITunesSearchPacer,
        _wide_page("itunes_search", "results", "collectionId"),
        _ebook_work_plan,
    ),
    "open_library": (
        OpenLibraryMetadataProvider,
        OpenLibraryPacer,
        _wide_open_library,
        _ebook_work_plan,
    ),
}


def _observe_wide(
    adapter: str,
    handler: Callable[[httpx.Request], httpx.Response],
    store: SQLiteProviderResponseStore,
    *,
    wall: float = _WALL,
    refresh: bool = False,
) -> tuple[ProviderResult, int]:
    """One source's observation through a counting transport, and its requests."""
    construct, pacer, _, plan = _WIDE[adapter]
    sent: list[httpx.Request] = []

    def counted(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return handler(request)

    reuse = ProviderResponseReuse(store, adapter, refresh)
    provider = construct(
        adapter,
        httpx.Client(transport=httpx.MockTransport(counted)),
        262_144,
        pacer=pacer(1.0, clock=lambda: 0.0, sleep=lambda _: None),
        clock=lambda: 0.0,
        wall_clock=lambda: wall,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
        responses=reuse,
    )
    return RetainingProvider(provider, reuse).observe(plan()), len(sent)


@pytest.mark.parametrize("adapter", sorted(_WIDE))
def test_a_lookup_that_found_too_many_results_is_not_asked_again(
    tmp_path: Path, adapter: str
) -> None:
    """The next scan reaches the same outcome with no request (#2879)."""
    store = _store(tmp_path)
    live, asked = _observe_wide(adapter, _WIDE[adapter][2], store)
    assert live.observation.status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
    # A narrowing retry with nothing to narrow repeats its request's name.
    assert asked >= _rows(store) > 0

    reused, asked = _observe_wide(adapter, _never, store, wall=_WALL + 86_400)
    assert asked == 0
    _assert_reads_the_same(reused, live)
    store.close()


@pytest.mark.parametrize("adapter", ("google_books", "hardcover"))
def test_what_asks_live_asks_again_after_too_many_results(
    tmp_path: Path, adapter: str
) -> None:
    """A scheduled search and a recovery retry both bind the adapter to ask
    live. One that now finds a readable answer replaces the held one."""
    store = _store(tmp_path)
    _, first = _observe_wide(adapter, _WIDE[adapter][2], store)
    stored = _rows(store)
    later = _WALL + 90 * 86_400

    def few(request: httpx.Request) -> httpx.Response:
        if adapter == "google_books":
            return _volumes(request)
        return httpx.Response(200, json=hardcover_answer(request, [], [_book(1)]))

    again, asked = _observe_wide(
        adapter, _WIDE[adapter][2], store, wall=later, refresh=True
    )
    assert again.observation.status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
    assert again.evidence.accessed_at == provider_access_time(later)
    assert (asked, _rows(store)) == (first, stored)

    found, asked = _observe_wide(adapter, few, store, wall=later + 1, refresh=True)
    assert found.observation.status is not ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
    assert asked > 0
    reused, asked = _observe_wide(adapter, _never, store, wall=later + 2)
    assert asked == 0
    _assert_reads_the_same(reused, found)
    store.close()


@pytest.mark.parametrize("other", ("clean", "failed", "malformed", "oversized"))
def test_too_many_results_beside_another_lane(tmp_path: Path, other: str) -> None:
    """A lane that found too many keeps its answer beside a clean one, and
    nothing beside a lane that failed or could not be read."""
    store = _store(tmp_path)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["q"].startswith("isbn:"):
            return _WIDE["google_books"][2](request)
        return {
            "clean": _volumes,
            "failed": lambda _: httpx.Response(503),
            "malformed": _json({"totalItems": 1, "items": "none"}),
            "oversized": _json({"totalItems": 0, "x": "x" * 65_536}),
        }[other](request)

    lanes = _google(answer, store).observe(identifier_first_plan()).observation.lanes
    assert ProviderStatus.CANDIDATE_LIMIT_EXCEEDED in {lane.status for lane in lanes}
    assert (_rows(store) > 0) is (other == "clean")
    store.close()


@pytest.mark.parametrize(
    ("names", "ended"),
    (
        (_json({"entities": "none", "redirects": {}}), ProviderStatus.MALFORMED),
        (lambda _: httpx.Response(503), ProviderStatus.UNAVAILABLE),
    ),
    ids=("malformed", "http_503"),
)
def test_too_many_works_whose_names_could_not_be_read_keep_nothing(
    tmp_path: Path,
    names: Callable[[httpx.Request], httpx.Response],
    ended: ProviderStatus,
) -> None:
    """The narrower search decides, and it failed (#2585): with their names
    read, the works may not be this book's, so nothing is kept."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params.get_list("uris") == ["wd:Q42"]:
            return names(request)
        return _wide_inventaire(request)

    store = _store(tmp_path)
    result, _ = _observe_wide("inventaire", answer, store)
    assert [lane.status for lane in result.observation.lanes] == [ended]
    assert _rows(store) == 0
    store.close()


def test_a_narrowing_retry_our_own_deadline_stopped_keeps_nothing(
    tmp_path: Path,
) -> None:
    """Too many results is the source's answer; running out of time is ours,
    and may not happen next time."""
    store = _store(tmp_path)
    now = iter((0.0,) * 6)
    reuse = ProviderResponseReuse(store, "google_books", False)
    provider = GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(transport=httpx.MockTransport(_WIDE["google_books"][2])),
        65_536,
        clock=lambda: next(now, 10.0),
        wall_clock=lambda: _WALL,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
        responses=reuse,
    )
    result = RetainingProvider(provider, reuse).observe(
        _ebook_work_plan(), deadline=5.0
    )
    assert result.observation.status is ProviderStatus.INCOMPLETE
    assert result.observation.request_accounting.initial_dispatches == 1
    assert _rows(store) == 0
    store.close()


def test_a_plan_with_too_many_lookups_keeps_nothing(tmp_path: Path) -> None:
    """A lookup over our own request ceiling is not one the source answered."""
    store = _store(tmp_path)
    reuse = ProviderResponseReuse(store, "google_books", False)
    _ask(_session(_json({"value": 1}), reuse))
    limited = SimpleNamespace(
        observation=ProviderObservation(
            "google_books", ProviderStatus.QUERY_LIMIT_EXCEEDED
        )
    )
    RetainingProvider(
        cast(MetadataProvider, SimpleNamespace(observe=lambda *_, **__: limited)),
        reuse,
    ).observe(discovery_plan())
    assert _rows(store) == 0
    store.close()
