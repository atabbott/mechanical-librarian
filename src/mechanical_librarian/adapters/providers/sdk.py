"""One bounded request session shared by report-only provider adapters.

Every metadata adapter carried its own copy of the same dispatch machinery:
the three-axis retry bound, the aggregate response budget, the deadline
arithmetic, the transport classification, and the attempt and incomplete-cause
evidence.  This module owns that machinery once, with the observation wrapper
that keeps session evidence when an observation fails and the schema-rejection
counter.  What a provider actually
means -- its URL, its query grammar, its payload schema, and its status
vocabulary -- stays in the adapter, which supplies the request and one
classifier for the statuses it recognises.  The small readers that several
adapters share word for word are at the end of the module.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Callable, TypeVar

import httpx

from mechanical_librarian.adapters.providers.response_reuse import (
    ProviderResponseReuse,
    epoch_microseconds,
    stored_access_time,
)
from mechanical_librarian.adapters.providers.retry_safety import (
    IN_REQUEST_RETRY_AFTER_SECONDS,
    ProviderFailure,
    ProviderRequestPacer,
    _DiscoveryRequestLedger,
    bounded_attempt_elapsed,
    retry_after_seconds,
    transient_transport_failure,
)
from mechanical_librarian.adapters.providers.visible_text import (
    StatedMembers,
    trimmed_text,
)
from mechanical_librarian.application.metadata_report import (
    MetadataDiscoveryLane,
    MetadataDiscoveryPlan,
    MetadataLookup,
    ProviderCoverDescriptor,
    ProviderFailureSnapshot,
    ProviderResult,
)
from mechanical_librarian.application.provider_evidence import (
    ProviderAttemptRecord,
    ProviderIncompleteCause,
    ProviderIncompleteCauseRecord,
    ProviderOperationalEvidence,
)
from mechanical_librarian.domain.evidence_bounds import (
    EvidenceValueError,
    validate_projection_text,
)
from mechanical_librarian.domain.failure_diagnostics import (
    MAX_DIAGNOSTIC_COUNT,
    FailureCategory,
    FailureComponent,
    FailureDiagnostic,
    FailureStage,
)
from mechanical_librarian.domain.metadata_report import (
    MAX_SCALAR_CHARACTERS,
    ClaimKind,
    LocalClaim,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    isbn_family,
    provider_access_time,
)
from mechanical_librarian.domain.owner_link import (
    OWNER_SEARCH_PAGE,
    OwnerSearchAnswer,
    OwnerSearchFailure,
    OwnerSearchRecord,
    owner_search_failure,
)

_MAX_BACKOFF_SECONDS = 16.0
# Contributors read from one response field by `contributor_names`.
_MAX_VALUES = 8
# One value the provider stated that an adapter will not project. It is not
# an absence: the claim keeps a `MALFORMED` state so the report still records
# that the provider said something here.
UNPROJECTABLE = object()
# The category a session that names its response failures attaches to the one
# response-shape outcome every session otherwise reports as a generic failure:
# a deadline reached while reading the body.  Malformed and oversized bodies
# are always named (#1308).
_RESPONSE_FAILURE_CATEGORIES = {ProviderStatus.UNAVAILABLE: "deadline"}
_Read = TypeVar("_Read")


@dataclass(frozen=True, slots=True)
class ProviderBounds:
    """One observation's closed dispatch, byte and timing ceilings."""

    maximum_bytes: int
    timeout_seconds: float
    attempts_per_request: int
    attempts_per_observation: int
    aggregate_response_bytes: int
    # A separate ceiling on retry dispatches across the observation, for a
    # provider whose retry budget is tighter than its dispatch budget.
    retries_per_observation: int | None = None


@dataclass(frozen=True, slots=True)
class ProviderClocks:
    """The four injectable clocks a bounded session reads, never wall time."""

    clock: Callable[[], float] = time.monotonic
    wall_clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    jitter: Callable[[], float] = random.random


@dataclass(frozen=True, slots=True)
class ProviderResponseFacts:
    """The bounded response facts an adapter may classify a status from.

    The payload is already charged against the observation's byte budget and
    the headers are the ones the provider returned, so a classifier never
    reads the stream or the clock itself.
    """

    status_code: int
    headers: httpx.Headers
    payload: bytes
    now: float


ProviderResponseClassifier = Callable[[ProviderResponseFacts], ProviderFailure | None]


def provider_bounds(
    maximum_bytes: int,
    timeout_seconds: float,
    *,
    attempts_per_request: int,
    attempts_per_observation: int,
    aggregate_multiple: int,
    aggregate_ceiling_bytes: int,
    retries_per_observation: int | None = None,
) -> ProviderBounds:
    """Validate one adapter's caller-supplied bounds before any dispatch."""
    if (
        type(maximum_bytes) is not int
        or isinstance(maximum_bytes, bool)
        or maximum_bytes < 1
        or type(timeout_seconds) not in {int, float}
        or isinstance(timeout_seconds, bool)
        or not 0 < timeout_seconds <= 60
    ):
        raise ValueError("provider bounds are invalid")
    return ProviderBounds(
        maximum_bytes,
        float(timeout_seconds),
        attempts_per_request,
        attempts_per_observation,
        min(maximum_bytes * aggregate_multiple, aggregate_ceiling_bytes),
        retries_per_observation,
    )


class BoundedProviderSession:
    """Dispatch one observation's requests under its closed bounds.

    The session is single-observation state: its byte budget, dispatch count,
    attempt records and incomplete causes all belong to the observation the
    owning adapter is producing, and none of them reset.
    """

    def __init__(
        self,
        name: str,
        client: httpx.Client,
        bounds: ProviderBounds,
        ledger: _DiscoveryRequestLedger,
        *,
        pacer: ProviderRequestPacer | None = None,
        clocks: ProviderClocks | None = None,
        accept_content_types: tuple[str, ...] = ("application/json",),
        name_response_failures: bool = False,
        refuse_empty_success: bool = False,
        responses: ProviderResponseReuse | None = None,
    ) -> None:
        if (
            type(accept_content_types) is not tuple
            or not accept_content_types
            or any(
                type(value) is not str or value != value.strip().lower()
                for value in accept_content_types
            )
        ):
            raise ValueError("provider content types are invalid")
        self._name = name
        self._client = client
        self._bounds = bounds
        self._ledger = ledger
        self._pacer = pacer
        self._clocks = ProviderClocks() if clocks is None else clocks
        # The closed set of media types this provider is permitted to return.
        # Anything outside it is `MALFORMED`, exactly as before: widening is a
        # per-adapter admission and never a fallback.
        self._accept_content_types = frozenset(accept_content_types)
        # Whether a malformed, oversized or deadline-cut response is recorded
        # under its own attempt category rather than as a generic failure.
        # Only the providers that always recorded them that way opt in.
        self._name_response_failures = name_response_failures
        # Whether an empty success body is an unavailable response, refused
        # before its encoding or media type is judged.
        self._refuse_empty_success = refuse_empty_success
        # The held answers this observation may reuse instead of asking, and
        # the wall time of its first live dispatch, which dates every answer
        # it keeps (#1064).
        self._responses = responses
        self._live_at_us = -1
        self.attempt_count = 0
        self._live_dispatches = 0
        self.retry_count = 0
        self.remaining_response_bytes = bounds.aggregate_response_bytes
        self._attempt_records: list[ProviderAttemptRecord] = []
        self._incomplete_causes: list[ProviderIncompleteCauseRecord] = []
        self._accessed_at: str | None = None

    def owner_search(
        self, ledger: _DiscoveryRequestLedger, requests: int = 1
    ) -> BoundedProviderSession:
        """A fresh session for one owner search (#1477 S8, S12).

        The same client, clocks and response rules, with one attempt per
        request and at most `requests` requests: no retry, no pacer step (the
        caller waited once on the shared pacer) and no held answer read or
        kept. The adapter's own observation state is not touched.
        """
        return BoundedProviderSession(
            self._name,
            self._client,
            replace(
                self._bounds,
                attempts_per_request=1,
                attempts_per_observation=requests,
                retries_per_observation=0,
            ),
            ledger,
            pacer=None,
            clocks=self._clocks,
            accept_content_types=tuple(sorted(self._accept_content_types)),
            name_response_failures=self._name_response_failures,
            refuse_empty_success=self._refuse_empty_success,
            responses=None,
        )

    @property
    def ledger(self) -> _DiscoveryRequestLedger:
        return self._ledger

    @ledger.setter
    def ledger(self, value: _DiscoveryRequestLedger) -> None:
        self._ledger = value

    @property
    def attempt_records(self) -> tuple[ProviderAttemptRecord, ...]:
        return tuple(self._attempt_records)

    @property
    def incomplete_causes(self) -> tuple[ProviderIncompleteCauseRecord, ...]:
        return tuple(self._incomplete_causes)

    @property
    def accessed_at(self) -> str | None:
        return self._accessed_at

    def request_json(
        self,
        url: str,
        *,
        method: str = "GET",
        params: dict[str, str] | httpx.QueryParams | None = None,
        headers: dict[str, str],
        deadline: float | None,
        query_retry: bool = False,
        classify: ProviderResponseClassifier,
        maximum_bytes: int | None = None,
        oversize_keeps_budget: bool = False,
        pacing_cost: int = 1,
    ) -> dict[str, Any]:
        """Return one decoded JSON object within the observation's bounds.

        `maximum_bytes` replaces the configured per-response bound for this one
        request only. It never lifts the observation's aggregate budget, which
        still caps every body it reads.

        A body over its bound ends the observation's byte budget, unless
        `oversize_keeps_budget` says the body is optional: then it costs only
        the bytes actually read, so a later lane can still be answered (#1308).
        A body that overruns the aggregate budget itself always ends it.
        """
        return self.request(
            url,
            method=method,
            params=params,
            headers=headers,
            deadline=deadline,
            query_retry=query_retry,
            classify=classify,
            maximum_bytes=maximum_bytes,
            oversize_keeps_budget=oversize_keeps_budget,
            pacing_cost=pacing_cost,
            read=_json_object,
        )

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        params: dict[str, str] | httpx.QueryParams | None = None,
        content: bytes | None = None,
        headers: dict[str, str],
        deadline: float | None,
        query_retry: bool = False,
        classify: ProviderResponseClassifier,
        maximum_bytes: int | None = None,
        oversize_keeps_budget: bool = False,
        pacing_cost: int = 1,
        read: Callable[[bytes], _Read],
    ) -> _Read:
        """Return one bounded success body as `read` admits it.

        `read` runs inside the attempt, so a `ProviderFailure` it raises is
        recorded as that attempt's terminal outcome, exactly as a refused JSON
        body is for `request_json`. Every sent attempt, a retry included,
        costs `pacing_cost` on the shared pacer.
        """
        if maximum_bytes is not None and (
            type(maximum_bytes) is not int or maximum_bytes < 1
        ):
            raise ValueError("provider bounds are invalid")
        digest = (
            ""
            if self._responses is None
            else self._responses.digest(method, url, params, content)
        )
        for retry_index in range(self._bounds.attempts_per_request):
            started = self._clocks.clock()
            attempts_before_dispatch = self.attempt_count
            live_before_dispatch = self._live_dispatches
            try:
                value = self._request_once(
                    url,
                    method=method,
                    params=params,
                    content=content,
                    headers=headers,
                    digest=digest,
                    deadline=deadline,
                    is_retry=query_retry or retry_index > 0,
                    classify=classify,
                    maximum_bytes=maximum_bytes,
                    oversize_keeps_budget=oversize_keeps_budget,
                    pacing_cost=pacing_cost,
                    read=read,
                )
            except (asyncio.CancelledError, KeyboardInterrupt):
                if self.attempt_count != attempts_before_dispatch:
                    self._record_attempt(
                        started,
                        category="cancellation",
                        delay=None,
                        outcome="cancelled",
                    )
                raise
            except ProviderFailure as error:
                if self.attempt_count == attempts_before_dispatch:
                    raise
                # This dispatch is part of what the observation reports. An
                # answer kept for the same request would be served in its
                # place next time, so none is kept.
                if self._responses is not None:
                    gone = error.status is ProviderStatus.NO_MATCH
                    self._responses.failed(
                        digest,
                        epoch_microseconds(self._clocks.wall_clock()) if gone else None,
                    )
                retries = self._bounds.retries_per_observation
                can_retry = (
                    error.retryable
                    and retry_index + 1 < self._bounds.attempts_per_request
                    and (retries is None or self.retry_count < retries)
                    and self.attempt_count < self._bounds.attempts_per_observation
                    and self._ledger.allows_retry(
                        self.attempt_count, self._bounds.attempts_per_observation
                    )
                )
                delay = (
                    error.retry_after
                    if error.retry_after is not None
                    else self._retry_delay(retry_index)
                    if can_retry
                    else None
                )
                if (
                    can_retry
                    and delay is not None
                    and (
                        delay > IN_REQUEST_RETRY_AFTER_SECONDS
                        or not self._delay_fits(delay, deadline=deadline)
                    )
                ):
                    can_retry = False
                if not can_retry or delay is None:
                    self._record_attempt(
                        started,
                        category=error.category,
                        delay=delay,
                        outcome=("exhausted" if error.retryable else "terminal"),
                    )
                    # A source that asks to be left alone for a while is not
                    # asked again within this request; recovery reads the hold
                    # to schedule its next try. A 429's hold is for a rate
                    # limit and a 503's for an unavailable source, so neither
                    # sets the schedule of the other's failure. Only the
                    # source's own Retry-After is held, never the backoff. A
                    # 503's wait short enough to retry within the request is
                    # not held, so recovery keeps its own schedule for it.
                    kind = {"http_429": "rate_limited", "http_503": "transient"}.get(
                        error.category
                    )
                    # The newest answer of a kind replaces the earlier hold,
                    # so one that names no such wait clears it.
                    if self._pacer is not None and kind is not None:
                        if error.retry_after is not None and (
                            error.retry_after > IN_REQUEST_RETRY_AFTER_SECONDS
                            if kind == "transient"
                            else error.retry_after >= 1
                        ):
                            self._pacer.note_retry_after(error.retry_after, kind=kind)
                        else:
                            self._pacer.clear_retry_after(kind)
                    raise
                try:
                    self._clocks.sleep(delay)
                except (asyncio.CancelledError, KeyboardInterrupt):
                    self._record_attempt(
                        started,
                        category="cancellation",
                        delay=delay,
                        outcome="cancelled",
                    )
                    raise
                if deadline is not None and self._clocks.clock() >= deadline:
                    self._record_attempt(
                        started,
                        category=error.category,
                        delay=delay,
                        outcome="deadline_exhausted",
                    )
                    raise ProviderFailure(ProviderStatus.UNAVAILABLE) from None
                self._record_attempt(
                    started,
                    category=error.category,
                    delay=delay,
                    outcome="retry",
                )
                continue
            self._record_attempt(
                started,
                category="none",
                delay=None,
                outcome="response_received",
            )
            # A source that answered has no wait left for recovery to honour;
            # a kept answer served without asking it changes nothing.
            if (
                self._pacer is not None
                and self._live_dispatches != live_before_dispatch
            ):
                self._pacer.clear_retry_after()
            return value
        raise ProviderFailure(ProviderStatus.UNAVAILABLE)

    def _request_once(
        self,
        url: str,
        *,
        method: str,
        params: dict[str, str] | httpx.QueryParams | None,
        content: bytes | None,
        headers: dict[str, str],
        digest: str,
        deadline: float | None,
        is_retry: bool,
        classify: ProviderResponseClassifier,
        maximum_bytes: int | None,
        oversize_keeps_budget: bool,
        pacing_cost: int,
        read: Callable[[bytes], _Read],
    ) -> _Read:
        if self.remaining_response_bytes <= 0:
            raise self._incomplete(ProviderIncompleteCause.AGGREGATE_BYTES)
        if self.attempt_count >= self._bounds.attempts_per_observation:
            raise self._incomplete(ProviderIncompleteCause.DISPATCH_COUNT)
        retries = self._bounds.retries_per_observation
        if is_retry and retries is not None and self.retry_count >= retries:
            raise ProviderFailure(ProviderStatus.UNAVAILABLE)
        if self._responses is not None:
            held = self._responses.lookup(digest)
            if held is not None:
                return self._reuse_once(
                    held,
                    digest,
                    deadline=deadline,
                    is_retry=is_retry,
                    maximum_bytes=maximum_bytes,
                    oversize_keeps_budget=oversize_keeps_budget,
                    read=read,
                )
        if self._pacer is not None and not self._pacer.wait(deadline, cost=pacing_cost):
            raise self._incomplete(ProviderIncompleteCause.DEADLINE)
        remaining = self._bounds.timeout_seconds
        if deadline is not None:
            remaining = min(remaining, deadline - self._clocks.clock())
        if remaining <= 0:
            raise self._incomplete(ProviderIncompleteCause.DEADLINE)
        try:
            if deadline is not None and self._clocks.clock() >= deadline:
                raise self._incomplete(ProviderIncompleteCause.DEADLINE)
            # A session without a store reads the wall time once, as before.
            # One with a store reads it at its first live dispatch even after
            # a held answer has been served, to date the answers it may keep.
            # The access time is set once: every lane of the observation
            # states it, and they must agree.
            if self._accessed_at is None or (
                self._responses is not None and self._live_at_us < 0
            ):
                wall = self._clocks.wall_clock()
                if self._accessed_at is None:
                    self._accessed_at = provider_access_time(wall)
                if self._responses is not None:
                    self._live_at_us = epoch_microseconds(wall)
            self._ledger.dispatch(retry=is_retry)
            self.attempt_count += 1
            self._live_dispatches += 1
            if is_retry:
                self.retry_count += 1
            with self._client.stream(
                method,
                url,
                params=params,
                content=content,
                headers=headers,
                timeout=remaining,
            ) as response:
                identity_encoding = response.headers.get(
                    "content-encoding", "identity"
                ).strip().lower() in {"", "identity"}
                if response.is_stream_consumed and not identity_encoding:
                    raise ProviderFailure(
                        ProviderStatus.MALFORMED, category="response_malformed"
                    )
                payload = _body(
                    response,
                    min(
                        maximum_bytes or self._bounds.maximum_bytes,
                        self.remaining_response_bytes,
                    ),
                    deadline=deadline,
                    clock=self._clocks.clock,
                    consume=self._consume_response_bytes,
                )
                if (
                    self._refuse_empty_success
                    and response.status_code == 200
                    and not payload
                ):
                    raise ValueError("provider response empty")
                if not identity_encoding:
                    raise ProviderFailure(
                        ProviderStatus.MALFORMED, category="response_malformed"
                    )
                if response.status_code != 200:
                    raise self._failure(response, payload, classify=classify)
                if (
                    response.headers.get("content-type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                    not in self._accept_content_types
                ):
                    raise ProviderFailure(
                        ProviderStatus.MALFORMED, category="response_malformed"
                    )
        except ProviderFailure as error:
            if error.status is ProviderStatus.OVERSIZED and not oversize_keeps_budget:
                self.remaining_response_bytes = 0
            # The only generic failure raised inside this block is the deadline
            # reached while reading a body.  Classified statuses, named shape
            # refusals and incomplete causes already carry their own category.
            named = _RESPONSE_FAILURE_CATEGORIES.get(error.status)
            if (
                self._name_response_failures
                and error.category == "provider_failure"
                and named is not None
            ):
                raise ProviderFailure(error.status, category=named) from None
            raise
        except httpx.HTTPError as error:
            category = transient_transport_failure(error)
            if category is not None:
                raise ProviderFailure(
                    ProviderStatus.UNAVAILABLE,
                    category=category,
                    retryable=True,
                ) from None
            raise ProviderFailure(ProviderStatus.UNAVAILABLE) from None
        except (httpx.InvalidURL, OSError, ValueError):
            # `InvalidURL` is a redirect that names no address (#2583); httpx
            # keeps it outside `HTTPError`.
            raise ProviderFailure(ProviderStatus.UNAVAILABLE) from None
        value = read(payload)
        if self._responses is not None:
            self._responses.hold(self.attempt_count, digest, payload, self._live_at_us)
        return value

    def _reuse_once(
        self,
        held: tuple[bytes, int],
        digest: str,
        *,
        deadline: float | None,
        is_retry: bool,
        maximum_bytes: int | None,
        oversize_keeps_budget: bool,
        read: Callable[[bytes], _Read],
    ) -> _Read:
        """Serve one held answer as the live dispatch it replaces.

        Everything a received answer costs is charged -- the dispatch and
        retry counts, the ledger and the byte budget -- and the current bounds
        are applied again, so the observation reads exactly as it did live.
        Only the pacer wait and the network are skipped.
        """
        payload, fetched_at_us = held
        if deadline is not None and self._clocks.clock() >= deadline:
            raise self._incomplete(ProviderIncompleteCause.DEADLINE)
        if self._accessed_at is None:
            self._accessed_at = stored_access_time(fetched_at_us)
        self._ledger.dispatch(retry=is_retry)
        self.attempt_count += 1
        if is_retry:
            self.retry_count += 1
        assert self._responses is not None
        self._responses.served(self.attempt_count, digest)
        # A body over its bound is refused as a declared length is, before any
        # of it is charged.
        if len(payload) > min(
            maximum_bytes or self._bounds.maximum_bytes, self.remaining_response_bytes
        ):
            if not oversize_keeps_budget:
                self.remaining_response_bytes = 0
            raise ProviderFailure(
                ProviderStatus.OVERSIZED, category="response_oversized"
            )
        self._consume_response_bytes(len(payload))
        try:
            return read(payload)
        except Exception:
            # A held body today's reader refuses is removed, so it is asked
            # for live next time instead of failing the same way for ever.
            self._responses.drop(self.attempt_count)
            raise

    def _failure(
        self,
        response: httpx.Response,
        payload: bytes,
        *,
        classify: ProviderResponseClassifier,
    ) -> ProviderFailure:
        """Turn one non-success status into this adapter's terminal outcome.

        A 503 carries the one retry signal every provider states the same way,
        so the session bounds it here.  Every other status belongs to the
        provider's own vocabulary, and an unrecognised one is not retryable.
        """
        now = self._clocks.wall_clock()
        if response.status_code == 503:
            return ProviderFailure(
                ProviderStatus.UNAVAILABLE,
                category="http_503",
                retryable=True,
                retry_after=retry_after_seconds(
                    response.headers.get("retry-after"),
                    now=now,
                ),
            )
        classified = classify(
            ProviderResponseFacts(
                response.status_code,
                response.headers,
                payload,
                now,
            )
        )
        return (
            ProviderFailure(
                ProviderStatus.UNAVAILABLE,
                category=f"http_{response.status_code}",
            )
            if classified is None
            else classified
        )

    def mark_response_attempt(self, category: str) -> None:
        """Turn the last received response into a terminal attempt.

        An adapter that reads the body after the session returns it may refuse
        what it finds there; this records that refusal against the attempt that
        carried the body instead of leaving it reported as received.
        """
        if not self._attempt_records:
            return
        prior = self._attempt_records[-1]
        if prior.outcome != "response_received":
            return
        self._attempt_records[-1] = ProviderAttemptRecord(
            provider=prior.provider,
            ordinal=prior.ordinal,
            category=category,
            delay_seconds=None,
            elapsed_seconds=prior.elapsed_seconds,
            outcome="terminal",
        )
        # A refused answer is never kept, even when its lane still ends clean,
        # and a reused one that is refused is removed from the store. One whose
        # only fault is too many results stays: the next observation reads it
        # the same way and sends the same narrowing retry (#2879).
        if self._responses is not None and category != "candidate_limit_exceeded":
            self._responses.drop(prior.ordinal)

    def refuse_answers_after(self, attempts: int) -> None:
        """Keep none of the answers dispatched after attempt `attempts`.

        For an adapter that reads each answer clean and then refuses them
        together, as when two pages of one list disagree. No one attempt is at
        fault, so the attempt records stay as they are. The answers are not
        kept, and reused ones are removed, so the next observation asks again.
        """
        if self._responses is not None:
            for ordinal in range(attempts + 1, self.attempt_count + 1):
                self._responses.drop(ordinal)

    def _consume_response_bytes(self, amount: int) -> None:
        self.remaining_response_bytes -= amount
        if self.remaining_response_bytes < 0:
            self.remaining_response_bytes = 0
            raise ProviderFailure(
                ProviderStatus.OVERSIZED, category="response_oversized"
            )

    def _incomplete(self, cause: ProviderIncompleteCause) -> ProviderFailure:
        self._incomplete_causes.append(ProviderIncompleteCauseRecord(cause))
        return ProviderFailure(ProviderStatus.INCOMPLETE)

    def _retry_delay(self, retry_index: int) -> float:
        jitter = self._clocks.jitter()
        if (
            type(jitter) not in {int, float}
            or isinstance(jitter, bool)
            or not 0.0 <= float(jitter) < 1.0
        ):
            jitter = 0.0
        return min(float(2**retry_index) + float(jitter), _MAX_BACKOFF_SECONDS)

    def _delay_fits(self, delay: float, *, deadline: float | None) -> bool:
        if deadline is None:
            return True
        return self._clocks.clock() + delay < deadline

    def _record_attempt(
        self,
        started: float,
        *,
        category: str,
        delay: float | None,
        outcome: str,
    ) -> None:
        self._attempt_records.append(
            ProviderAttemptRecord(
                provider=self._name,
                ordinal=self.attempt_count,
                category=category,
                delay_seconds=delay,
                elapsed_seconds=bounded_attempt_elapsed(started, self._clocks.clock()),
                outcome=outcome,
            )
        )


def _json_object(payload: bytes) -> dict[str, Any]:
    try:
        value = decode_json(payload)
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ProviderFailure(
            ProviderStatus.MALFORMED, category="response_malformed"
        ) from None
    if type(value) is not dict:
        raise ProviderFailure(ProviderStatus.MALFORMED, category="response_malformed")
    return value


def decode_json(payload: bytes) -> object:
    """Decode strict JSON, rejecting duplicates, constants and float drift."""
    return json.loads(
        payload.decode("utf-8", "strict"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_number,
        parse_float=Decimal,
    )


def _body(
    response: httpx.Response,
    maximum: int,
    *,
    deadline: float | None,
    clock: Callable[[], float],
    consume: Callable[[int], None],
) -> bytes:
    length = response.headers.get("content-length")
    if length is not None:
        try:
            declared = int(length)
            if declared < 0:
                raise ProviderFailure(
                    ProviderStatus.MALFORMED, category="response_malformed"
                )
            if declared > maximum:
                raise ProviderFailure(
                    ProviderStatus.OVERSIZED, category="response_oversized"
                )
        except ValueError:
            raise ProviderFailure(
                ProviderStatus.MALFORMED, category="response_malformed"
            ) from None
    chunks: list[bytes] = []
    total = 0
    raw_chunks = (
        (response.content,) if response.is_stream_consumed else response.iter_raw()
    )
    for chunk in raw_chunks:
        consume(len(chunk))
        total += len(chunk)
        if total > maximum:
            raise ProviderFailure(
                ProviderStatus.OVERSIZED, category="response_oversized"
            )
        chunks.append(chunk)
        if deadline is not None and clock() >= deadline:
            # The only generic UNAVAILABLE raised while a response is open; a
            # session that names its response failures records it as
            # `deadline`, so any other one added here needs its own category.
            raise ProviderFailure(ProviderStatus.UNAVAILABLE)
    return b"".join(chunks)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("provider object contains a duplicate field")
        result[key] = value
    return result


def _reject_number(_: str) -> float:
    raise ValueError("provider number is invalid")


# What one owner search row's projection may raise: the row is dropped and
# counted, never the whole answer (#1477 S9).
_OWNER_ROW_FAILURES = (KeyError, TypeError, ValueError, UnicodeError, RecursionError)


def owner_search_page(
    rows: object,
    project: Callable[[Any], OwnerSearchRecord | None],
    *,
    page: int = OWNER_SEARCH_PAGE,
) -> OwnerSearchAnswer:
    """Project one owner search's rows: a page of cards and the sentinel.

    A row past `page` is the sentinel and is never projected; it only says
    there are more. A row that fails its projection, or that `project`
    declines with `None`, is dropped and counted.
    """
    if type(rows) is not list or len(rows) > page + 1:
        raise ValueError("owner search rows are malformed")
    records: list[OwnerSearchRecord] = []
    dropped = 0
    for row in rows[:page]:
        try:
            record = project(row)
        except _OWNER_ROW_FAILURES:
            record = None
        if record is None:
            dropped += 1
        else:
            records.append(record)
    return OwnerSearchAnswer(tuple(records), len(rows) > page, dropped)


def run_owner_search(
    session: BoundedProviderSession, search: Callable[[], OwnerSearchAnswer]
) -> OwnerSearchAnswer:
    """Run one owner search, naming any failure in the closed vocabulary.

    `requested` says whether a request left the host, which is all the
    hourly limit counts.
    """
    try:
        answer = search()
    except ProviderFailure as error:
        answer = owner_search_failure(
            error.status.value, error.category, error.retry_after
        )
    except _OWNER_ROW_FAILURES:
        answer = OwnerSearchAnswer(failure=OwnerSearchFailure.UNREADABLE)
    return replace(answer, requested=session.attempt_count > 0)


def observed_result(
    observe: Callable[[], ProviderObservation],
    session: BoundedProviderSession,
    covers: Callable[[], tuple[ProviderCoverDescriptor, ...]] = lambda: (),
) -> ProviderResult:
    """Run one observation, keeping its session evidence if it fails."""
    failure: BaseException | None = None
    try:
        observation = observe()
    except BaseException as error:
        failure = error
    try:
        snapshot = ProviderFailureSnapshot(
            covers(),
            ProviderOperationalEvidence(
                session.accessed_at,
                session.attempt_records,
                session.incomplete_causes,
            ),
        )
    except BaseException:
        if failure is not None:
            raise failure from None
        raise
    if failure is not None:
        snapshot.raise_from(failure)
    return ProviderResult(observation, snapshot.cover_descriptors, snapshot.evidence)


class SchemaRejections:
    """Count an observation's rejected schema members as one diagnostic."""

    _schema_rejections: int

    def _reject_schema_members(self, count: int = 1) -> None:
        if count <= 0:
            return
        self._schema_rejections = min(
            MAX_DIAGNOSTIC_COUNT,
            self._schema_rejections + count,
        )

    def _schema_diagnostics(self) -> tuple[FailureDiagnostic, ...]:
        if not self._schema_rejections:
            return ()
        return (
            FailureDiagnostic(
                FailureCategory.SCHEMA_CONSTRUCTION,
                FailureComponent.PROVIDER,
                FailureStage.SCHEMA,
                count=self._schema_rejections,
            ),
        )


__all__ = [
    "BoundedProviderSession",
    "ProviderBounds",
    "ProviderClocks",
    "ProviderResponseClassifier",
    "ProviderResponseFacts",
    "SchemaRejections",
    "decode_json",
    "observed_result",
    "owner_search_page",
    "provider_bounds",
    "run_owner_search",
]


@contextmanager
def provider_client_lifetime(client: httpx.Client) -> Iterator[None]:
    """Close at the existing boundary without replacing its dispatch failure."""
    try:
        yield
    except BaseException:
        try:
            client.close()
        except BaseException:
            pass
        raise
    else:
        client.close()


def projection_text(value: object, maximum: int = MAX_SCALAR_CHARACTERS) -> str:
    return validate_projection_text(
        trimmed_text(value), "provider evidence value", maximum
    )


def contributor_names(
    value: object, schema_rejections: Callable[[int], None]
) -> tuple[object, ...]:
    """Read a contributor list, keeping every member the projection admits."""
    if value is None:
        return ()
    if type(value) is not list or len(value) > _MAX_VALUES:
        schema_rejections(1)
        return (UNPROJECTABLE,)
    names = StatedMembers[object]()
    for item in value:
        if type(item) is not dict:
            schema_rejections(1)
            names.add(UNPROJECTABLE, UNPROJECTABLE)
            continue
        try:
            names.add(item.get("name"), projection_text(item.get("name")))
        except (ValueError, EvidenceValueError):
            schema_rejections(1)
            names.add(UNPROJECTABLE, UNPROJECTABLE)
    return names.values


def whole_minute_duration(
    value: object, schema_rejections: Callable[[int], None]
) -> object:
    """Turn a stated whole-minute runtime into canonical decimal seconds."""
    if value is None:
        return None
    if type(value) is not int or isinstance(value, bool) or not 1 <= value <= 10_080:
        schema_rejections(1)
        return UNPROJECTABLE
    return f"{value * 60}.000"


def lane_asin(lane: MetadataDiscoveryLane) -> str:
    """Return one ASIN lane's canonical identifier, which the lane guarantees."""
    if lane.canonical_asin is None:
        raise ValueError("provider lookup is invalid")
    return lane.canonical_asin


def lane_lookup(
    lane: MetadataDiscoveryLane, plan: MetadataDiscoveryPlan
) -> MetadataLookup:
    return MetadataLookup(
        lane.kind,
        plan.local_claims,
        lane.title if lane.kind is ProviderQueryKind.WORK else None,
        lane.authors if lane.kind is ProviderQueryKind.WORK else (),
        audio=plan.audio,
        companion=plan.companion,
        owner_link=plan.owner_link,
        owner_link_stands=plan.owner_link_stands,
        companion_linked_asins=plan.companion_linked_asins,
        work_title=plan.work_title,
        work_authors=plan.work_authors,
        recording_corroboration=plan.recording_corroboration,
        corroborated_rule=plan.corroborated_rule,
        library_languages=plan.library_languages,
        echoed_languages=plan.echoed_languages,
        echoed_narrators=plan.echoed_narrators,
        requested_asin=lane.canonical_asin,
    )


def retained_cover_descriptors(
    descriptors: tuple[ProviderCoverDescriptor, ...],
    observation: ProviderObservation,
) -> tuple[ProviderCoverDescriptor, ...]:
    """Keep only the covers of the candidates this lane's report retains.

    A work search states up to twenty-five products but the work-identity
    admission retains few of them, so acquiring the rest would spend the cover
    budget on candidates no reader will ever see.
    """
    if observation.status is not ProviderStatus.CANDIDATES:
        return ()
    identities = {candidate.identity for candidate in observation.candidates}
    return tuple(
        value
        for value in descriptors
        if value.provenance is not None
        and value.provenance.edition_identity in identities
    )


def usable_isbn_claims(lookup: MetadataLookup) -> tuple[LocalClaim, ...]:
    """The ISBN claims an ISBN lane asks with, in a stable order."""
    return tuple(
        sorted(
            (
                claim
                for claim in lookup.query_claims
                if claim.kind is ClaimKind.ISBN
                and claim.canonical is not None
                and (
                    (
                        lookup.matched_family is None
                        and claim.applicability in {"ebook", "unknown"}
                        and claim.basis == "opening_matter"
                        and claim.rear_provenance is None
                    )
                    or (
                        lookup.matched_family is not None
                        and isbn_family(claim.canonical) == lookup.matched_family
                    )
                )
            ),
            key=lambda claim: (claim.canonical or "", claim.reference),
        )
    )


def edition_applicability(values: tuple[str, ...]) -> str:
    """Reduce only the exact edition's ISBN lanes without strengthening doubt."""
    if not values or "unknown" in values:
        return "unknown"
    if "ambiguous" in values or len(set(values)) != 1:
        return "ambiguous"
    return values[0]
