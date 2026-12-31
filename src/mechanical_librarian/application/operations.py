"""Bounded operational evidence for the single-process product runtime.

Operational evidence is deliberately advisory.  It contains only codes,
scopes, counts and durations; durable workflow and audit records remain the
authority for every field effect.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Event, Lock, Thread
from typing import Callable, Final, Iterator, Protocol, Sequence, cast

STAGES = (
    "extraction",
    "provider_search",
    "policy_evaluation",
    "human_wait",
    "apply",
    "verification",
    "reconciliation",
    # #1258 splits cover acquisition, proposal and the durable report write out
    # of the stages that used to fold them in. Admission and projection stay
    # policy evaluation.
    "cover",
    "proposal",
    "persistence",
)
WAIT_CLASSES = ("none", "owner", "provider", "target", "recovery")
KINDS = (
    "healthy_activity",
    "owner_action_required",
    "automatic_recovery",
    "field_suspended",
    "category_suspended",
    "authentication_failure",
    "backup_failure",
)
SCOPES = ("runtime", "connection", "library", "category", "work", "field")
# v2: an incident's code admits the item codes of #2013. v3 (#2208): the
# summary says whether work waits on the owner, counted before the cut; a
# failed book that is tried again by itself is automatic recovery; refused
# connections, write suspensions and provider recovery reach status. v4
# (#2245): a stopped write is tried again (`write_retry`) and then waits on the
# owner (`write_stopped`); `service_incompatibility` has no producer left. v5
# (#2711): writes that have failed for 30 minutes are `write_failing`. v6
# (#2597): an incident's code admits `multi_file_time_exceeded`.
OPERATIONAL_STATUS_SCHEMA: Final = "operational-status-v6"
# #2208, ADR-0114: the (kind, cause) pairs of work that nothing tries again
# until the owner acts. The kind alone cannot say it: owner_action_required
# also carries currentness conflicts, which are ordinary review. The owner's
# own pause or suspension never counts.
NEEDS_OWNER: Final = frozenset(
    {
        # A preparation stage could not record its failure: restart.
        ("owner_action_required", "preparation_restart_required"),
        # Audiobookshelf refused the connection's certificate, key or access.
        ("authentication_failure", "target_connection"),
        # A failed book with a refused key or setting waits for Scan now.
        ("owner_action_required", "preparation_failure"),
        # A source's lookups wait for Retry now or, after a refused key, for the
        # source to answer another lookup (#2676).
        ("authentication_failure", "provider_recovery"),
        ("owner_action_required", "provider_recovery"),
        # A consented field Audiobookshelf will not let the key write. An
        # unavailable field is checked again when its next decision is planned.
        ("field_suspended", "write_permission"),
        # Automatic stopped, for every field or one category, because an
        # automatic decision could not be recorded: only Recover clears it.
        ("field_suspended", "automatic_suspension"),
        ("category_suspended", "automatic_suspension"),
        # A write tried every round, or a description whose formatting can't
        # be written, waits for Try again or a new choice (#2245).
        ("owner_action_required", "write_stopped"),
        # A library check that fails the same way until the owner acts: the
        # library would take the catalogue past its 10,000-book limit, so none
        # of its new books is prepared, it is gone from Audiobookshelf, or an
        # answer is over the response limit in Settings (#2688). A check that
        # fails for another reason can succeed the next time it runs.
        ("owner_action_required", "library_too_large"),
        ("owner_action_required", "library_unavailable"),
        ("owner_action_required", "response_too_large"),
        # The write worker's passes have failed for 30 minutes with an error
        # it does not expect, and none completed (#2711).
        ("owner_action_required", "write_failing"),
    }
)
# The anonymous owner word is refreshed this often, and a word older than
# the limit answers needs_owner: a refresh that keeps failing hides nothing.
OWNER_WORD_REFRESH_SECONDS: Final = 60
OWNER_WORD_STALE_SECONDS: Final = 300
MAX_TIMINGS = 256
MAX_INCIDENTS = 64
TARGET_REFUSALS: Final = ("authentication", "authorization", "tls")
MAX_SUPPORT_BYTES = 65_536
_PREPARATION_REFERENCE = re.compile(r"^prep-[0-9a-f]{16}$")
_PREPARATION_STAGES = frozenset(
    ("discovery", "extraction", "provider", "proposal", "admission", "projection")
)
_TERMINAL_PREPARATION_CODES = frozenset(
    (
        "provider",
        "configuration",
        "authentication",
        "stale",
        "transient",
        "projection",
        "failed",
        "currentness",
        "persistence",
        "unsupported_media",
        "unreadable_media",
        "parser_refused",
        "multi_file_budget_exceeded",
        "multi_file_time_exceeded",
        "missing_required_input",
        "malformed_retained_data",
        "internal_failure",
        "item_no_media",
        "item_unreadable",
        "item_oversized",
        "unknown",
    )
)


class OperationsError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ProviderRecoveryUnavailable(RuntimeError):
    """The provider recovery store could not be read. Its store error is
    one, so status can tell an unreadable store from a programming error."""


@dataclass(frozen=True, slots=True)
class StageTiming:
    stage: str
    duration_ms: int
    wait_class: str
    recorded_at: int

    def __post_init__(self) -> None:
        if (
            self.stage not in STAGES
            or self.wait_class not in WAIT_CLASSES
            or type(self.duration_ms) is not int
            or not 0 <= self.duration_ms <= 86_400_000
            or type(self.recorded_at) is not int
            or self.recorded_at < 0
        ):
            raise OperationsError("invalid_timing")

    def to_data(self) -> dict[str, object]:
        return {
            "duration_ms": self.duration_ms,
            "recorded_at": self.recorded_at,
            "stage": self.stage,
            "wait_class": self.wait_class,
        }

    @classmethod
    def from_data(cls, value: object) -> "StageTiming":
        if type(value) is not dict or set(value) != {
            "duration_ms",
            "recorded_at",
            "stage",
            "wait_class",
        }:
            raise OperationsError("invalid_timing")
        return cls(
            value["stage"],
            value["duration_ms"],
            value["wait_class"],
            value["recorded_at"],
        )


@dataclass(frozen=True, slots=True)
class Incident:
    incident_id: str
    kind: str
    cause: str
    scope: str
    connection: str | None = None
    library: str | None = None
    category: str | None = None
    work_id: str | None = None
    field: str | None = None
    diagnostic_reference: str | None = None
    stage: str | None = None
    code: str | None = None
    attempt: int | None = None
    count: int = 1
    settlement_code: str | None = None

    def __post_init__(self) -> None:
        identifiers = (
            self.connection,
            self.library,
            self.category,
            self.work_id,
            self.field,
            self.diagnostic_reference,
        )
        preparation = (self.diagnostic_reference, self.stage, self.code, self.attempt)
        if (
            self.kind not in KINDS
            or self.scope not in SCOPES
            or not 1 <= len(self.incident_id) <= 96
            or not 1 <= len(self.cause) <= 64
            or type(self.count) is not int
            or not 1 <= self.count <= 10_000
            or self.settlement_code not in {None, "persistence"}
            or any(
                value is not None and (not value or len(value) > 512)
                for value in identifiers
            )
            or (
                preparation != (None, None, None, None)
                and (
                    type(self.diagnostic_reference) is not str
                    or _PREPARATION_REFERENCE.fullmatch(self.diagnostic_reference)
                    is None
                    or self.stage not in _PREPARATION_STAGES
                    or self.code not in _TERMINAL_PREPARATION_CODES
                    or type(self.attempt) is not int
                    or not 0 <= self.attempt <= 3
                )
            )
        ):
            raise OperationsError("invalid_incident")

    def to_data(self) -> dict[str, object]:
        return {
            "settlement_code": self.settlement_code,
            "category": self.category,
            "code": self.code,
            "cause": self.cause,
            "connection": self.connection,
            "count": self.count,
            "field": self.field,
            "diagnostic_reference": self.diagnostic_reference,
            "incident_id": self.incident_id,
            "kind": self.kind,
            "library": self.library,
            "scope": self.scope,
            "stage": self.stage,
            "work_id": self.work_id,
            "attempt": self.attempt,
        }


class TimingRepository(Protocol):
    def append(self, timing: StageTiming) -> None: ...
    def list(self) -> tuple[StageTiming, ...]: ...


class StageTimer:
    """Best-effort diagnostic timing that can never become workflow authority."""

    def __init__(
        self,
        repository: TimingRepository | None,
        *,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
        clock: Callable[[], int] = lambda: int(time.time()),
    ) -> None:
        self._repository = repository
        self._monotonic_ns = monotonic_ns
        self._clock = clock

    @contextmanager
    def measure(self, stage: str, wait_class: str) -> Iterator[None]:
        started = self._monotonic_ns()
        try:
            yield
        finally:
            if self._repository is not None:
                try:
                    elapsed = self._monotonic_ns() - started
                except Exception:
                    # Diagnostics are deliberately unable to affect durable work.
                    pass
                else:
                    self.record(stage, wait_class, elapsed // 1_000_000)

    def record(
        self,
        stage: str,
        wait_class: str,
        duration_ms: int,
        *,
        recorded_at: int | None = None,
    ) -> None:
        """Append one already-observed duration without affecting its authority."""
        if self._repository is None:
            return
        try:
            bounded = min(max(duration_ms, 0), 86_400_000)
            self._repository.append(
                StageTiming(
                    stage,
                    bounded,
                    wait_class,
                    self._clock() if recorded_at is None else recorded_at,
                )
            )
        except Exception:
            # Diagnostics are deliberately unable to affect durable work.
            pass


class SupportExporter(Protocol):
    def preview(self) -> dict[str, object]: ...
    def export(self) -> bytes: ...


class OperationalStatus:
    """Compose one typed, value-free runtime snapshot.

    It also keeps the anonymous owner word (#2208, ADR-0114): `ok` or
    `needs_owner`, computed by one background refresh a minute from the
    owner-stop signals alone, so a request never reads the database.
    """

    def __init__(
        self,
        *,
        snapshot: Callable[[], dict[str, object]],
        timings: TimingRepository,
        support: SupportExporter | None = None,
        runtime_incidents: Callable[[], tuple[Incident, ...]] = lambda: (),
        provider_incidents: Callable[[], tuple[Incident, ...]] = lambda: (),
        owner_stops: Callable[[], dict[str, object]] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._snapshot = snapshot
        self._timings = timings
        self._support = support
        self._runtime_incidents = runtime_incidents
        self._provider_incidents = provider_incidents
        self._owner_stops = owner_stops
        self._monotonic = monotonic
        self._started = False
        self._draining = False
        self._word_lock = Lock()
        self._word: tuple[str, float] | None = None
        self._stopped = Event()
        self._thread: Thread | None = None

    def start(self) -> None:
        # Snapshot access proves exact-current repository reopen before ready.
        self._snapshot()
        self.refresh_owner_word()
        self._started = True

    def start_owner_refresh(self) -> None:
        """Refresh the owner word once a minute until the drain; a second
        start, or one after the drain began, does nothing."""
        with self._word_lock:
            if self._thread is not None or self._stopped.is_set():
                return
            self._thread = Thread(
                target=self._refresh_until_drain, name="owner-word", daemon=True
            )
            self._thread.start()

    def _refresh_until_drain(self) -> None:
        while not self._stopped.wait(OWNER_WORD_REFRESH_SECONDS):
            self.refresh_owner_word()

    def refresh_owner_word(self) -> None:
        """Compute the word once. A failed refresh keeps the last word; the
        word's age then turns it into needs_owner."""
        if self._owner_stops is None:
            return
        # The word is as old as the reads it comes from, so a slow read
        # never makes old evidence look fresh.
        read_at = self._monotonic()
        try:
            incidents = self._incidents(self._owner_stops())
            word = "needs_owner" if needs_owner(incidents) else "ok"
        except Exception:
            # Advisory evidence: a failed read must not end the refresh.
            return
        with self._word_lock:
            if self._word is None or read_at >= self._word[1]:
                self._word = (word, read_at)

    def owner_word(self) -> str:
        """`ok` or `needs_owner`, or the readiness word while not ready."""
        if not self.ready():
            return "draining"
        with self._word_lock:
            word = self._word
        if word is None or self._monotonic() - word[1] > OWNER_WORD_STALE_SECONDS:
            return "needs_owner"
        return word[0]

    def begin_drain(self) -> None:
        self._draining = True
        self._stopped.set()

    def join(self, timeout: float) -> bool:
        """Wait up to `timeout` seconds for a refresh under way to finish
        after the drain began; False while one is still under way."""
        with self._word_lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
            return not thread.is_alive()
        return True

    def ready(self) -> bool:
        return self._started and not self._draining

    def _incidents(self, snapshot: dict[str, object]) -> tuple[Incident, ...]:
        """Every incident, before any cut. Unreadable provider recovery
        fails the read rather than reading as no provider stops."""
        try:
            provider = self._provider_incidents()
        except ProviderRecoveryUnavailable as error:
            raise OperationsError("provider_recovery_unavailable") from error
        return (
            self._runtime_incidents()
            + provider
            + _aggregate(snapshot.get("signals", ()))
        )

    def status(self) -> dict[str, object]:
        everything = self._incidents(self._snapshot())
        incidents = everything[:MAX_INCIDENTS]
        return {
            "incidents": [value.to_data() for value in incidents],
            "readiness": "ready" if self.ready() else "draining",
            "schema_version": OPERATIONAL_STATUS_SCHEMA,
            # Counted before the cut, so no incident past it goes unsaid.
            "summary": {
                "automatic_recovery": sum(
                    value.kind == "automatic_recovery" for value in everything
                ),
                "healthy": not any(
                    value.kind not in {"healthy_activity", "automatic_recovery"}
                    for value in everything
                ),
                "needs_owner": needs_owner(everything),
                "owner_action_required": sum(
                    value.kind == "owner_action_required" for value in everything
                ),
            },
            "timings": [value.to_data() for value in self._timings.list()],
        }

    def support_preview(self) -> dict[str, object]:
        if self._support is None:
            raise OperationsError("support_unavailable")
        return self._support.preview()

    def support_export(self) -> bytes:
        if self._support is None:
            raise OperationsError("support_unavailable")
        return self._support.export()


def needs_owner(incidents: Iterable[Incident]) -> bool:
    """Whether any incident is work that waits on the owner (#2208)."""
    return any((value.kind, value.cause) in NEEDS_OWNER for value in incidents)


def aggregate_incidents(signals: object) -> tuple[Incident, ...]:
    return _aggregate(signals)[:MAX_INCIDENTS]


def _aggregate(signals: object) -> tuple[Incident, ...]:
    """Every aggregated incident, sorted, before any cut."""
    # ``len`` and the iteration below are only reached once the exact-type test
    # has proven ``signals`` is a list or a tuple.
    if (
        type(signals) not in (list, tuple)
        or len(cast("Sequence[object]", signals)) > 1_000
    ):
        raise OperationsError("invalid_status")
    aggregated: dict[tuple[object, ...], Incident] = {}
    for signal in cast("Sequence[object]", signals):
        if type(signal) is not dict:
            raise OperationsError("invalid_status")
        kind = signal.get("kind")
        cause = signal.get("cause")
        scope = signal.get("scope")
        connection = signal.get("connection")
        library = signal.get("library")
        category = signal.get("category")
        work_id = signal.get("work_id")
        field = signal.get("field")
        diagnostic_reference = signal.get("diagnostic_reference")
        stage = signal.get("stage")
        code = signal.get("code")
        attempt = signal.get("attempt")
        # Currentness conflicts are intentionally work/field-local. Shared
        # service causes aggregate at their narrow service scope.
        key = (
            (
                kind,
                cause,
                scope,
                connection,
                library,
                category,
                work_id,
                field,
                diagnostic_reference,
                stage,
                code,
                attempt,
            )
            if cause == "currentness_conflict"
            else (
                kind,
                cause,
                scope,
                connection,
                library,
                category,
                None,
                field,
                diagnostic_reference,
                stage,
                code,
                attempt,
            )
        )
        previous = aggregated.get(key)
        readable_key = ":".join("-" if value is None else str(value) for value in key)
        canonical_key = json.dumps(
            key, ensure_ascii=True, separators=(",", ":")
        ).encode("ascii")
        incident_id = (
            "incident:"
            + readable_key[:22]
            + ":"
            + hashlib.sha256(canonical_key).hexdigest()
        )
        # ``Incident.__post_init__`` rejects any non-string kind, cause, or
        # scope before the value escapes this call.
        candidate = Incident(
            incident_id,
            cast("str", kind),
            cast("str", cause),
            cast("str", scope),
            connection,
            library,
            category,
            work_id if cause == "currentness_conflict" else None,
            field,
            diagnostic_reference,
            stage,
            code,
            attempt,
            1 if previous is None else previous.count + 1,
        )
        aggregated[key] = candidate
    return tuple(sorted(aggregated.values(), key=lambda item: item.incident_id))


def provider_recovery_incidents(
    rows: Iterable[Mapping[str, object]],
    libraries: Iterable[str] | None = None,
) -> tuple[Incident, ...]:
    """A source whose lookups wait for the owner's Retry now (#2208).

    `rows` are the provider recovery store's rows, one per provider instance,
    library and source, read before the Activity view groups and cuts them,
    so a second instance still retrying cannot hide one that waits. An
    instance counts only while a lookup waits on it: a dormant one had its
    key, permission or setting refused; an exhausted one has used up its
    retries. A throttle, a missing key's remedy, a long wait and
    an instance still retrying by itself do not count. The incident names the
    source, never the instance.

    A row's scope is the library its lookups were for. `libraries` names the
    configured ones: the store keeps a removed library's rows, and their
    Retry now retries nothing the owner still has (#2208). None counts all.
    """
    configured = None if libraries is None else frozenset(libraries)
    signals: list[dict[str, object]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise OperationsError("invalid_status")
        state, deferred = row.get("state"), row.get("deferred")
        adapter, library = row.get("adapter"), row.get("scope")
        if (
            type(state) is not str
            or type(deferred) is not int
            or type(adapter) is not str
            or type(library) is not str
        ):
            raise OperationsError("invalid_status")
        if configured is not None and library not in configured:
            continue
        if state == "dormant" and deferred > 0:
            kind = "authentication_failure"
        elif state == "exhausted" and deferred > 0:
            kind = "owner_action_required"
        else:
            continue
        signals.append(
            {
                "kind": kind,
                "cause": "provider_recovery",
                "scope": "library",
                "connection": adapter,
                "library": library,
            }
        )
    # The store reads at most 4,096 rows; any one counted is the word.
    return _aggregate(signals[:1_000])


# Process-local, like a preparation restart: the write worker holds it (#2711).
WRITES_FAILING_INCIDENT: Final = Incident(
    "write-failing", "owner_action_required", "write_failing", "runtime"
)


def preparation_restart_incident(
    reference: str,
    stage: str,
    code: str,
    attempt: int,
    *,
    settlement_failed: bool,
) -> Incident:
    """Bound a process-local stop without claiming a durable terminal write."""
    return Incident(
        incident_id=reference,
        kind="owner_action_required",
        cause="preparation_restart_required",
        scope="runtime",
        diagnostic_reference=reference,
        stage=stage
        if type(stage) is str and stage in _PREPARATION_STAGES
        else "discovery",
        code=code
        if type(code) is str and code in _TERMINAL_PREPARATION_CODES
        else "unknown",
        attempt=attempt if type(attempt) is int and 1 <= attempt <= 3 else 1,
        settlement_code="persistence" if settlement_failed else None,
    )


def operational_incidents(snapshot: dict[str, object]) -> tuple[Incident, ...]:
    """Project the bounded incident contract from one repository snapshot."""
    return aggregate_incidents(snapshot.get("signals", ()))


def support_preparation_incidents(
    snapshot: dict[str, object], runtime_incidents: tuple[Incident, ...] = ()
) -> dict[str, object]:
    """Keep runtime restart incidents distinct from durable terminal evidence."""
    # Kept before the cut: other incidents, one per work for a conflict, would
    # otherwise fill the limit and leave the preparation evidence out (#2540).
    all_incidents = runtime_incidents + _aggregate(snapshot.get("signals", ()))
    # Keep only distinct closed conditions, never the connection names. They
    # do not consume the slots reserved for preparation references.
    refusals = sorted(
        {
            item.category
            for item in all_incidents
            if item.kind == "authentication_failure"
            and item.cause == "target_connection"
            and item.scope == "connection"
            and type(item.category) is str
            and item.category in TARGET_REFUSALS
        }
    )
    incidents = [
        incident
        for incident in all_incidents
        if incident.diagnostic_reference is not None
    ][:MAX_INCIDENTS]
    return {
        "incidents": [
            {
                "attempt": incident.attempt,
                "code": incident.code,
                "diagnostic_reference": incident.diagnostic_reference,
                "stage": incident.stage,
                **(
                    {
                        "cause": incident.cause,
                        "scope": incident.scope,
                        "settlement_code": incident.settlement_code,
                    }
                    if incident.cause == "preparation_restart_required"
                    else {}
                ),
            }
            for incident in incidents
        ],
        **({"target_refusals": refusals} if refusals else {}),
        "schema_version": "support-preparation-incidents-v1",
    }


def canonical_support(value: dict[str, object]) -> bytes:
    encoded = (
        json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        + b"\n"
    )
    if len(encoded) > MAX_SUPPORT_BYTES:
        raise OperationsError("support_too_large")
    return encoded
