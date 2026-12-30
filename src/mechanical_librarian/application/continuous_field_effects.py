"""Continuous, fair activation around the guarded field-effect kernel."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from typing import Callable, Final, Literal, Protocol, cast

from mechanical_librarian.application.failure_diagnostics import sqlite_error_code
from mechanical_librarian.application.field_effects import (
    AuthorityCurrentness,
    AuthoritySnapshot,
    CapabilityObserver,
    GuardedApplicationError,
    GuardedFieldApplication,
    TargetServiceUnavailable,
)
from mechanical_librarian.application.operation_admission import (
    AdmissionClosedError,
    OperationAdmission,
    WorkClass,
)
from mechanical_librarian.application.operations import StageTimer
from mechanical_librarian.application.write_plan import (
    CHUNK_SNAPSHOT_SECONDS,
    CLOSING_CHECK_ROWS,
    EXAMPLES_PER_GROUP,
    FILE_ROWS,
    INLINE_ALL,
    INLINE_ROWS,
    PlanFileEncoder,
    PlanFormat,
    PlanRow,
    ProducedStream,
    group_order,
    inline_row,
    plan_reason,
)
from mechanical_librarian.domain.activity_records import (
    ActivityProjectionError,
    ReadableActivityEvent,
    project_readable_activity_event,
    say_last_try,
)
from mechanical_librarian.domain.automatic_decision import (
    AutomaticDecision,
    AutomaticDecisionError,
    qualification_manifest_is_current,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    SCHEMA_VERSION as COVER_AUTOMATIC_DECISION_SCHEMA,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    CoverAutomaticDecision,
    parse_automatic_authority,
)
from mechanical_librarian.domain.description_advice import AuthoredDescriptionDecision
from mechanical_librarian.domain.field_effect import (
    FIELD_HOLD_FIRST_SECONDS,
    SUPPORTED_DESTINATIONS,
    EffectConsent,
    FieldEffectError,
    FieldEffectOperation,
    project_decision_value,
)
from mechanical_librarian.domain.human_decision import (
    HUMAN_DECISION_SCHEMA,
    HumanDecision,
)
from mechanical_librarian.domain.metadata_report import (
    MAX_REPORT_BYTES,
    MetadataReport,
    ReportValueError,
)
from mechanical_librarian.domain.provider_recovery import RECOVERY_FAILURES
from mechanical_librarian.domain.search_fold import search_fold
from mechanical_librarian.domain.validation import prefixed_hex_identity

# v4: a description fact's formatted copy (#2003).
# v5: an automatic choice an owner hold keeps unwritten reads `held` (ADR-0085).
# v6: the record's answer asked again says why in its note (#2039).
# v7: a lapsed consent's reason is never `destinations_changed` (#2184).
# v8: whether writes have failed for 30 minutes (#2711).
# v9: how many changes wait for their works to be prepared again (#2260).
ContinuousFieldActivitySchemaVersion = Literal["continuous-field-activity-v9"]
CONTINUOUS_FIELD_ACTIVITY_SCHEMA: Final[ContinuousFieldActivitySchemaVersion] = (
    "continuous-field-activity-v9"
)


# How often a write plan file waiting for its reader checks it is still wanted.
_READER_WAIT_SECONDS = 0.25
# The worker reads pending decisions this many at a time, trusts a page it has
# read for this long, and walks unprompted at most this often, and then only
# when the database has moved since its last walk began (#2115).
_PAGE = 100
_PAGE_SECONDS = 30
_UNSOLICITED_WALK_SECONDS = 600
_EVENT_INTEGER_CAP = 1_000_000
# Passes that fail with an error the worker does not expect, and none
# completing, for this long mean writes are failing (#2711, ADR-0114).
_WRITES_FAILING_SECONDS: Final = 1800
_REVIEW_CASE_ID = prefixed_hex_identity("review_case_")
_WalkCause = Literal[
    "start", "wake", "connection", "cleanup", "resume", "notice", "revision"
]


def _walk_event(cause: _WalkCause, pages: int, decisions: int) -> None:
    """Write one value-free line per completed walk; a failing sink is ignored."""
    try:
        sys.stderr.write(
            json.dumps(
                {
                    "cause": cause,
                    "decisions": min(decisions, _EVENT_INTEGER_CAP),
                    "event": "field_application_walk",
                    "level": "info",
                    "pages": min(pages, _EVENT_INTEGER_CAP),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        )
    except Exception:
        pass


def _pass_failed_event(error: str, cause: Exception) -> None:
    """Write one value-free line for a write pass that failed unexpectedly.

    It carries only the exception's type name and SQLite's error code, never
    its message, so it needs no redaction; a failing sink is ignored (#2623).
    """
    try:
        sys.stderr.write(
            json.dumps(
                {
                    "code": "unexpected",
                    "error": error
                    if error.isascii() and error.isidentifier() and len(error) <= 128
                    else None,
                    "event": "field_application_pass_failed",
                    "level": "warning",
                    "sqlite_error_code": sqlite_error_code(cause),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        )
    except Exception:
        pass


def _unexpected(error: BaseException | None) -> str | None:
    """Name the error a failed pass did not expect, or None when it expected it.

    Walks the error and its causes: the first type the worker does not
    classify is unexpected, such as the database error a store failure wraps.
    An Audiobookshelf outage never is, however it is wrapped (#2711).
    """
    while error is not None:
        if isinstance(error, TargetServiceUnavailable):
            return None
        if not isinstance(
            error, (FieldEffectError, GuardedApplicationError, ValueError)
        ):
            return type(error).__name__
        error = error.__cause__
    return None


@dataclass(frozen=True, slots=True)
class _CapabilityProbe:
    work_id: str
    destination: str


class _ScanProgress(Protocol):
    """The scan snapshot shape a caller has already checked with ``getattr``."""

    updated_at: int


@dataclass(frozen=True, slots=True)
class _PendingResume:
    item: tuple[str, str, str]
    destination: str
    request_id: str
    scan_id: str
    requested_at: int


class ContinuousFieldEffectRepository(Protocol):
    def get_review_case_decisions(self, review_case_id: str) -> tuple[str, ...]: ...

    """Complete application-owned persistence contract for guarded work."""

    def pending_field_effect_plan_ids(
        self,
        limit: int,
        *,
        served: frozenset[tuple[str, str]] | None = None,
        interrupted: bool = False,
    ) -> tuple[str, ...]: ...
    def pending_field_effect_action_plan_ids(
        self, limit: int, *, served: frozenset[tuple[str, str]] | None = None
    ) -> tuple[str, ...]: ...
    def field_effect_backup_ready(self, *, fresh: bool = False) -> bool: ...

    def field_effect_permission_readiness_snapshot(
        self, call: Callable[[bool | None], dict[str, object]]
    ) -> dict[str, object]: ...
    def field_effect_consent_snapshot(
        self, call: Callable[[], dict[str, object]]
    ) -> dict[str, object]: ...
    def pending_field_effect_decision_counts(self) -> tuple[dict[str, object], ...]: ...
    def grant_field_effect_consent_matrix(
        self,
        connection: str,
        grants: tuple[tuple[str, tuple[str, ...]], ...],
        granted_at: int,
    ) -> tuple[EffectConsent, ...]: ...
    def revoke_library_field_effect_consents(
        self, connection: str, library: str, changed_at: int
    ) -> int: ...
    def owner_field_resume_context(
        self, review_case_id: str, destination: str
    ) -> tuple[str, str, str] | None: ...
    def request_owner_field_resume(
        self,
        review_case_id: str,
        destination: str,
        answer_token: str,
        scan_id: str,
        requested_at: int,
        changed_at: int,
    ) -> bool: ...
    def get_field_effect(self, plan_id: str) -> FieldEffectOperation: ...
    def pending_field_effect_decision_documents(
        self, limit: int, after: tuple[int, str] | None = None
    ) -> tuple[str, ...]: ...
    def pending_field_effect_case_decision_documents(
        self, review_case_id: str
    ) -> tuple[str, ...]: ...
    def field_effect_revision(self) -> tuple[int, int]: ...
    def field_effect_waiting_stamp(self) -> str | None: ...
    def pending_field_effect_plan_entries(
        self,
        per_group: int | None,
        limit: int,
        library_order: tuple[str, ...],
        configured: tuple[tuple[str, str], ...] | None = None,
    ) -> tuple[tuple[str, str, str, str, str, str], ...]: ...
    def field_effect_plan_documents(
        self, decision_ids: tuple[str, ...]
    ) -> dict[str, str]: ...
    def prepared_field_effect_decisions(
        self, decision_ids: tuple[str, ...]
    ) -> frozenset[str]: ...
    def field_effect_plan_row(
        self,
        decision: HumanDecision
        | AutomaticDecision
        | CoverAutomaticDecision
        | AuthoredDescriptionDecision,
    ) -> dict[str, object]: ...
    def field_effect_write_plan_snapshot(
        self, call: Callable[[], dict[str, object]], cancelled: Callable[[], bool]
    ) -> dict[str, object]: ...
    def record_current_field_effect_no_change(
        self, decision: AutomaticDecision, occurred_at: int
    ) -> bool: ...
    def retire_stale_cover_decision(
        self, decision_id: str, changed_at: int
    ) -> bool: ...
    def current_field_effect_consent(
        self, connection: str, library: str, destination: str
    ) -> EffectConsent: ...
    def suspend_field_effect_capability(
        self,
        *,
        scope: str,
        connection: str,
        destination: str,
        reason: str,
        changed_at: int,
    ) -> tuple[str, ...]: ...
    def clear_field_effect_capability_suspension(
        self,
        *,
        scope: str,
        connection: str,
        destination: str,
        reason: str,
        observed_at: int,
    ) -> None: ...
    def field_effect_capability_suspension(
        self, connection: str, destination: str
    ) -> str | None: ...
    def lift_field_effect_holds(self, now: int) -> int: ...
    def revive_due_field_effect_retries(self, now: int, limit: int = 100) -> int: ...
    def next_refused_field_effect_writes(
        self,
        libraries: tuple[tuple[str, str], ...],
        after: Mapping[tuple[str, str], str],
    ) -> tuple[tuple[str, str, str, str, str], ...]: ...
    def field_effect_connection_replan(
        self, decision_id: str
    ) -> FieldEffectOperation | None: ...
    def field_effect_cleanup_pending(self, plan_id: str) -> bool: ...
    def next_field_effect_connection_replan(
        self,
        connection: str,
        library: str,
        after: str | None,
        now: int | None = None,
    ) -> tuple[str, str, str] | None: ...
    def field_effect_readback_pending(
        self, connection: str, library: str, work_id: str, destination: str
    ) -> bool: ...
    def field_effect_readbacks_waiting(self) -> frozenset[tuple[str, str]]: ...
    def field_effect_exhausted_waiting(
        self, now: int
    ) -> frozenset[tuple[str, str]]: ...
    def next_field_effect_plan_id(
        self, last_library: str | None
    ) -> tuple[str, str] | None: ...
    def field_effect_activity_data(self, limit: int) -> dict[str, object]: ...
    def field_effect_activity_summary(
        self, configured: tuple[tuple[str, str], ...] | None = None
    ) -> dict[str, object]: ...
    def field_effect_consent_summary(
        self, configured: tuple[tuple[str, str], ...] | None = None
    ) -> dict[str, object]: ...
    def field_effect_paused(self) -> bool: ...

    def field_effect_activity_page(
        self,
        *,
        search: str | None,
        stopped_in: tuple[tuple[str, str], ...] | None = None,
        event_type: str,
        occurred_after: int,
        page: int,
        page_size: int,
    ) -> dict[str, object]: ...
    def field_effect_activity_transitions(
        self, event_id: str, after_sequence: int | None = None, limit: int = 20
    ) -> tuple[dict[str, object], ...]: ...
    def pending_owner_field_resumes(
        self,
        limit: int,
        after: tuple[int, str] | None = None,
    ) -> tuple[tuple[str, str, str, str, str, str, int], ...]: ...
    def complete_owner_field_resume(
        self,
        connection_name: str,
        library_name: str,
        item_id: str,
        destination: str,
        request_id: str,
        changed_at: int,
    ) -> bool: ...


def _waiting_reasons(
    *,
    counts: dict[str, int],
    retry_waiting: int = 0,
    awaiting_preparation: int = 0,
    prepared_by_destination: dict[tuple[str, str, str], int],
    capabilities: list[dict[str, object]],
    suspensions: list[dict[str, object]],
    provider_recovery: list[dict[str, int | str | list[str] | None]],
) -> dict[str, int]:
    """Split "waiting to retry" into the reasons an owner can act on.

    One number for everything that is not moving cannot be acted on: an owner
    who reads `46 Waiting to retry` cannot tell consent they can give from a retry
    they must wait out from a recovery they must repair. Each of these four is a
    different next step, and naming them is the whole of #639's second
    acceptance.

    Nothing here is a new source of truth. Every number is read off state the
    projection already assembled, which is why a reason can never disagree with
    the queue it describes.
    """
    consented_destinations = {
        (
            str(capability["connection"]),
            str(capability["library"]),
            str(destination["destination"]),
        )
        for capability in capabilities
        for destination in cast("list[dict[str, object]]", capability["destinations"])
        if destination["consented"] is True
    }
    awaiting_permission = sum(
        count
        for key, count in prepared_by_destination.items()
        if key not in consented_destinations
    )
    return {
        # Prepared, and no consent covers the destination it would be written
        # to. The owner resolves this, and only the owner can. A decision an
        # earlier version qualified is not here: consent would not apply it
        # (#1261).
        "awaiting_permission": awaiting_permission,
        # Ready but for its work being prepared again. Preparation moves it,
        # unless the owner has paused preparation (#2260).
        "awaiting_preparation": awaiting_preparation,
        # Consented and planned: the queue owns these and needs nothing.
        "scheduled": int(counts.get("planned", 0)),
        # Refused once for a reason a retry can change, or stopped and tried
        # again on its own once its wait has passed (#2245); time resolves it.
        "retrying": int(counts.get("retryable", 0)) + retry_waiting,
        # Held behind a suspended capability or a dormant provider connection:
        # a repair resolves it, not a decision and not time.
        "held_for_recovery": len(suspensions)
        + sum(
            int(cast(int, item["affected_count"]))
            for item in provider_recovery
            if item["state"] in {"waiting", "checking", "dormant", "exhausted"}
        ),
        # Moving right now, which is the one bucket that is not waiting at all.
        "applying": sum(
            int(counts.get(state, 0))
            for state in ("claimed", "applying", "reconciling")
        ),
    }


class ContinuousGuardedApplication:
    """Compose persisted decisions into one instance-scoped mutation slot."""

    # A class attribute rather than an instance one so a lane that was never
    # attached to a channel -- a test double, a composition without a browser --
    # still announces into the same shape instead of failing on a missing name.
    _announce: Callable[[str, str | None], object] = staticmethod(lambda *_args: None)

    def __init__(
        self,
        repository: ContinuousFieldEffectRepository,
        applications: dict[tuple[str, str], GuardedFieldApplication],
        capabilities: dict[tuple[str, str], CapabilityObserver],
        authority: AuthorityCurrentness,
        configured_libraries: tuple[tuple[str, str], ...],
        clock: Callable[[], int],
        request_scan: Callable[[str, str], object],
        *,
        polling_seconds: float = 2.0,
        operation_admission: OperationAdmission | None = None,
        graceful_shutdown_seconds: int = 30,
        scan_progress: Callable[[str, str], object] | None = None,
        activity_only: bool = False,
        provider_recovery_snapshot: Callable[
            [], tuple[dict[str, int | str | list[str] | None], ...]
        ]
        | None = None,
        activity_snapshot: Callable[
            [Callable[[], dict[str, object]]], dict[str, object]
        ]
        | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            (activity_only and (applications or capabilities))
            or (
                not activity_only
                and (
                    set(applications) != set(configured_libraries)
                    or set(capabilities) != set(configured_libraries)
                )
            )
            or not 0.1 <= polling_seconds <= 60.0
            or type(graceful_shutdown_seconds) is not int
            or not 1 <= graceful_shutdown_seconds <= 300
            or type(activity_only) is not bool
        ):
            raise GuardedApplicationError("configuration")
        connections = {connection for connection, _ in configured_libraries}
        if len(connections) != 1:
            raise GuardedApplicationError("configuration")
        self._operation_admission = operation_admission
        self._repository = repository
        self._applications = dict(applications)
        self._capabilities = dict(capabilities)
        self._authority = authority
        self._libraries = configured_libraries
        self._clock = clock
        self._request_scan = request_scan
        self._polling_seconds = polling_seconds
        self._graceful_shutdown_seconds = graceful_shutdown_seconds
        self._scan_progress = scan_progress
        self._activity_only = activity_only
        self._provider_recovery_snapshot = provider_recovery_snapshot or (lambda: ())
        self._activity_snapshot = activity_snapshot or (lambda call: call())
        self._activity_reader_lock = threading.Lock()
        self._slot = threading.Lock()
        self._admission = threading.Event()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._dormant_start = False
        self._last_library: str | None = None
        self._last_failure: str | None = None
        # Only the worker thread writes these, or a start before it runs.
        # Readers on other threads read the one bool, which needs no lock
        # (#2711); when the unexpected failures began stays the worker's own.
        self._monotonic = monotonic
        self._failing_since: float | None = None
        self._writes_failing = False
        self._pass_progressed = False
        self._failed_decision: tuple[str, str] | None = None
        self._schedule_cursor: tuple[int, str] | None = None
        self._schedule_generation = 0
        self._schedule_lock = threading.Lock()
        # Libraries whose decisions wait for a lost connection, and the plan
        # each one last probed it through (#1402). A decision that met the
        # loss before it had a plan is probed through its own item instead;
        # its target lives only until the schedule next starts over (#1423).
        self._replans_waiting: set[tuple[str, str]] = set()
        self._replan_probe_after: dict[tuple[str, str], str] = {}
        self._unplanned_probes: dict[tuple[str, str], dict[str, _CapabilityProbe]] = {}
        self._unplanned_turn: set[tuple[str, str]] = set()
        # Superseded covers whose revive waits for their own cleanup; the
        # schedule starts over once one completes (#1415).
        self._revives_awaiting_cleanup: set[str] = set()
        # Cases whose change was announced after it committed, and a count of
        # those announcements, which a decision read before one of them must
        # not record withdrawal-sensitive state past (#2115).
        self._noticed_cases: set[str] = set()
        self._notice_epoch = 0
        self._walked_generation: int | None = None
        self._walk_cause: _WalkCause = "start"
        # The worker thread's own: the walk's buffered page and its stamp,
        # the changed cases' decisions, and the walk's counts.
        self._page: list[str] = []
        self._page_key = (0, 0)
        self._page_read_at = 0
        self._page_last = False
        self._case_queue: list[tuple[str, int, int, str]] = []
        self._walk_generation: int | None = None
        self._walk_pages = 0
        self._walk_decisions = 0
        self._walk_revision: tuple[int, int] | None = None
        # What the walk's evaluations read in the database, while no write
        # permission is given, and the cases of those that also depend on
        # something outside it, or failed, in the walk's order (#2653).
        self._walk_stamp: str | None = None
        self._recheck_cases: dict[str, None] = {}
        self._walk_ended_at: int | None = None
        self._resume_cursor: tuple[int, str] | None = None
        # When the refused fields were last asked about, and the stopped write
        # each was asked through (#2454).
        self._refusals_asked_at: int | None = None
        self._refusal_probe_after: dict[tuple[str, str], str] = {}
        self._capability_cache: dict[str, tuple[int, dict[str, object]]] = {}
        self._capability_lock = threading.Lock()
        self._serialize: Callable[[Callable[[], object]], object] = lambda call: call()

    def attach_serialization(
        self, serialize: Callable[[Callable[[], object]], object]
    ) -> None:
        self._serialize = serialize

    def attach_updates(self, announce: Callable[[str, str | None], object]) -> None:
        """Bind the invalidation channel this lane announces write state on.

        The lane advances a plan every couple of seconds on its own thread with
        no request in flight, so without this the only way an owner learned that
        a prepared change had started applying was the next poll. What is
        announced is the topic and nothing else: the queue's own state stays
        where it is durable, and the surface reads it back over HTTP (#639).
        """
        self._announce = announce

    def attach_timing(self, timing: StageTimer) -> None:
        for application in self._applications.values():
            application.attach_timing(timing)

    @property
    def writes_failing(self) -> bool:
        """Whether passes have failed unexpectedly for 30 minutes (#2711)."""
        return self._writes_failing

    def start(self) -> tuple[int, int, int]:
        self._stop.clear()
        self._failing_since = None
        self._writes_failing = False
        self._admission.set()
        for application in self._applications.values():
            application.resume_admission()
        recovered, actions, cleanups = self._recover_startup()
        self._thread = threading.Thread(
            target=self._run, name="guarded-field-application", daemon=True
        )
        self._thread.start()
        self._wake.set()
        return recovered, actions, cleanups

    def start_dormant(self) -> None:
        """Start the worker behind a closed latch without claiming work."""
        if self._thread is not None:
            raise GuardedApplicationError("configuration")
        self._stop.clear()
        self._failing_since = None
        self._writes_failing = False
        self._admission.clear()
        self._dormant_start = True
        for application in self._applications.values():
            application.begin_drain()
        self._thread = threading.Thread(
            target=self._run, name="guarded-field-application", daemon=True
        )
        self._thread.start()

    def admit(self) -> None:
        """Open the already-started worker and target admission latches."""
        for application in self._applications.values():
            application.resume_admission()
        self._admission.set()
        self._wake.set()

    def suspend_admission(self) -> None:
        """Reject new claims without stopping the existing worker."""
        for application in self._applications.values():
            application.begin_drain()

    def resume_admission(self) -> None:
        for application in self._applications.values():
            application.resume_admission()
        self._wake.set()

    def _recover_startup(self) -> tuple[int, int, int]:
        cleanups = 0
        failures: list[Exception] = []
        recovered = self._drain_recovery(
            self._served(self._repository.pending_field_effect_plan_ids),
            self.apply,
            failures,
        )
        actions = self._drain_recovery(
            self._served(self._repository.pending_field_effect_action_plan_ids),
            self.reconcile,
            failures,
        )
        first = next(iter(self._applications.values()))
        while True:
            try:
                completed = first.run_pending_cleanups(limit=100)
            except Exception as error:
                failures.append(error)
                break
            cleanups += completed
            if completed < 100:
                break
        if len(failures) == 1:
            raise failures[0]
        if failures:
            raise ExceptionGroup("startup recovery failures", failures)
        return recovered, actions, cleanups

    def _served(
        self,
        pending: Callable[..., tuple[str, ...]],
    ) -> Callable[[int], tuple[str, ...]]:
        """`pending` without the read-backs no worker here can perform.

        A write kept for its read-back across an upgrade in a library no
        longer configured waits, recording nothing, until the library is
        configured again; it is never an error that stops recovery (#2200).
        The store leaves such writes out before a page's limit, so they
        never hide the plans behind them.
        """
        served = frozenset(self._applications)
        return lambda limit: pending(limit, served=served)

    def _drain_recovery(
        self,
        pending: Callable[[int], tuple[str, ...]],
        recover: Callable[[str], object],
        failures: list[Exception],
    ) -> int:
        """Drain one paged restart obligation without one plan stopping it.

        Every plan on a page is attempted; a plan that fails is collected and
        withheld from later pages, because it stays pending and would otherwise
        return forever. That is why the non-progress guard reads the withheld
        set rather than the pending page: it has to mean "nothing advanced",
        not "a plan was seen twice", or a plan the batch has already given up
        on would abort recovery for the plans still moving. The returned count
        is exactly what advanced; nothing that failed becomes invisible.

        The paging seam takes no cursor, so a whole page of withheld plans
        still hides the plans behind it until one of them is repaired. Each of
        those plans has already reported its own failure by then, which is the
        bound this restart owes: loud for what failed, never silent about it.
        """
        recovered = 0
        attempted: set[str] = set()
        withheld: set[str] = set()
        while True:
            try:
                page = pending(100)
            except Exception as error:
                failures.append(error)
                return recovered
            remaining = tuple(plan_id for plan_id in page if plan_id not in withheld)
            if not remaining:
                return recovered
            if any(plan_id in attempted for plan_id in remaining):
                failures.append(GuardedApplicationError("recovery"))
                return recovered
            for plan_id in remaining:
                attempted.add(plan_id)
                try:
                    recover(plan_id)
                except Exception as error:
                    failures.append(error)
                    withheld.add(plan_id)
                    continue
                recovered += 1

    def close_admission(self) -> None:
        """Stop new claims without waiting for the active worker."""
        self._admission.set()
        self._stop.set()
        self._wake.set()
        for application in self._applications.values():
            application.begin_drain()

    def wait_for_drain(self, deadline: float | None = None) -> None:
        """Wait for the active worker within one caller-owned deadline."""
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            timeout = (
                self._graceful_shutdown_seconds
                if deadline is None
                else max(deadline - time.monotonic(), 0.0)
            )
            thread.join(timeout=timeout)
        if thread is not None and thread.is_alive():
            self._thread = thread
            raise GuardedApplicationError("shutdown_timeout")
        self._thread = None

    def begin_drain(self, deadline: float | None = None) -> None:
        self.close_admission()
        self.wait_for_drain(deadline)

    def wake(self) -> None:
        self._restart_schedule("wake")
        self._wake.set()

    def _wake_once_settled(self, plan_id: str) -> None:
        """Start the schedule over if a kept read-back's outcome committed."""
        try:
            settled = self._repository.get_field_effect(plan_id).state != "reconciling"
        except Exception:
            # A read that did not arrive proves nothing committed.
            return
        if settled:
            self.wake()

    def case_changed(self, review_case_id: str | None) -> None:
        """Look again at one case's pending decisions once its change commits.

        A notice costs one read of that case, not a walk of the library, and
        takes no admission here. While a lost connection or a revive's
        cleanup holds state a withdrawal must clear, it starts the walk over
        as `wake` does (#1402, #1415, #1423), whatever case it names. A
        change named for no case, such as a retirement, reads nothing: it
        drops the buffered page, which may hold a withdrawn decision, and
        the unsolicited walk finds anything else (#2115).
        """
        with self._schedule_lock:
            if (
                self._unplanned_probes
                or self._revives_awaiting_cleanup
                or self._replans_waiting
            ):
                self._reset_schedule("notice")
            else:
                if _REVIEW_CASE_ID(review_case_id):
                    self._noticed_cases.add(cast(str, review_case_id))
                self._notice_epoch += 1
        self._wake.set()

    def _restart_schedule(self, cause: _WalkCause) -> None:
        with self._schedule_lock:
            self._reset_schedule(cause)

    def _reset_schedule(self, cause: _WalkCause) -> None:
        # A restarted schedule reads every pending decision again and records
        # the targets of those still waiting, so none outlives a withdrawal.
        # The caller holds the schedule lock.
        self._schedule_generation += 1
        self._schedule_cursor = None
        self._unplanned_probes.clear()
        self._revives_awaiting_cleanup.clear()
        self._walk_cause = cause

    def _wait_for_connection(
        self,
        key: tuple[str, str],
        unplanned: tuple[str, _CapabilityProbe, int, int] | None = None,
    ) -> None:
        with self._schedule_lock:
            # A schedule restarted during the observation reads it again, and
            # a decision a notice may have withdrawn since it was read starts
            # the schedule over rather than leave its target behind.
            if unplanned is not None and unplanned[2] != self._schedule_generation:
                return
            if unplanned is not None and unplanned[3] != self._notice_epoch:
                self._reset_schedule("notice")
                return
            self._replans_waiting.add(key)
            if unplanned is not None:
                self._unplanned_probes.setdefault(key, {})[unplanned[0]] = unplanned[1]

    def _observe_waiting_connections(self) -> None:
        """Notice, once a pass, that a lost connection answers again (#1402).

        Nothing else revisits a decision a lost connection released: its plan
        is no longer ready, and the schedule cursor is already past it. Each
        library waiting on its connection is observed through one of its
        waiting plans or, on alternate passes, a decision that never had one
        (#1423), rotating within each so that one item that keeps failing
        cannot hide a recovery.
        Only an observation that did not reach the connection keeps the wait:
        any other, even a refused item, clears the lost connection and starts
        the schedule over, so the plan is prepared again and its preclaim
        decides, using one of its bounded attempts; a decision with no plan is
        planned for the first time and spends none.
        """
        # A read-back waiting for its connection is observed the same way,
        # through its own work (#2200), and so is a write that stopped after
        # its third re-plan once its wait has passed: nothing else may be
        # waiting on that connection to clear it (#2245).
        now = self._clock()
        readbacks = self._repository.field_effect_readbacks_waiting()
        exhausted = self._repository.field_effect_exhausted_waiting(now)
        with self._schedule_lock:
            waiting = sorted(self._replans_waiting | readbacks | exhausted)
        affected_review_case_ids: set[str] = set()
        try:
            for key in waiting:
                connection, library = key
                suspension = self._repository.field_effect_capability_suspension(
                    connection, ""
                )
                if suspension == "connection_unavailable":
                    replan = self._repository.next_field_effect_connection_replan(
                        connection, library, self._replan_probe_after.get(key), now
                    )
                    probe: _CapabilityProbe | None = None
                    with self._schedule_lock:
                        unplanned = self._unplanned_probes.get(key)
                        if unplanned and (
                            replan is None or key in self._unplanned_turn
                        ):
                            decision_id, probe = next(iter(unplanned.items()))
                            unplanned[decision_id] = unplanned.pop(decision_id)
                            self._unplanned_turn.discard(key)
                        elif unplanned:
                            self._unplanned_turn.add(key)
                    if probe is None and replan is not None:
                        self._replan_probe_after[key] = replan[0]
                        probe = _CapabilityProbe(replan[1], replan[2])
                    capability = self._capabilities.get(key)
                    if probe is None or capability is None:
                        suspension = "nothing_waiting"
                    else:
                        destination = probe.destination
                        observed_at = self._clock()
                        observed = capability.observe(
                            probe  # type: ignore[arg-type]  # reason: observers read only work_id and destination, which the probe supplies.
                        )
                        reached = (
                            observed.category != "connection_unavailable"
                            or observed.connection_reached
                        )
                        if not reached or observed.category != "connection_unavailable":
                            # Records a refusal or re-asserts the lost
                            # connection; `allowed` clears them.
                            self._schedule_capability_ready(
                                observed.category,
                                connection,
                                destination,
                                observed_at,
                                affected_review_case_ids,
                            )
                        if not reached:
                            continue
                        self._repository.clear_field_effect_capability_suspension(
                            scope="connection",
                            connection=connection,
                            destination="",
                            reason="connection_unavailable",
                            observed_at=observed_at,
                        )
                        # A loss recorded in this clock second survives the
                        # clear; the next pass observes again.
                        if (
                            self._repository.field_effect_capability_suspension(
                                connection, ""
                            )
                            is not None
                        ):
                            continue
                        suspension = None
                with self._schedule_lock:
                    self._replans_waiting.discard(key)
                    self._unplanned_probes.pop(key, None)
                    self._unplanned_turn.discard(key)
                if suspension is None:
                    self._restart_schedule("connection")
        finally:
            self._flush_affected_review_case_ids(affected_review_case_ids)

    def _lift_expired_holds(self) -> None:
        """Lift each field hold whose time has passed (#2188).

        An answer the adapter does not recognise holds that field on its
        connection, and no read-only observation can disprove it; time alone
        lifts it, an hour after the first such answer and twice as long after
        each further one, up to a day. The field's waiting plans then meet every guard again, and
        starting the schedule over plans the decisions it held back.
        """
        now = self._clock()
        # No hold can have passed within its first step of the epoch.
        if now > FIELD_HOLD_FIRST_SECONDS and self._repository.lift_field_effect_holds(
            now
        ):
            self.wake()
            # The field returns to Library and Attention, which a hold took it
            # out of, as well as to Activity's write holds.
            self._announce("activity", None)
            self._announce("library", None)

    def _ask_refused_fields(self) -> None:
        """Ask again about each refused field a stopped write waits on (#2454).

        A field refused for its permission or its shape is otherwise asked
        about only on the way to planning a decision, so with none pending the
        write would wait for good. Each such field is asked about through one
        of its stopped writes, as often as an idle walk starts, rotating so
        that one item that keeps failing cannot hide the rest.
        """
        now = self._clock()
        asked = self._refusals_asked_at
        if asked is not None and 0 <= now - asked < _UNSOLICITED_WALK_SECONDS:
            return
        self._refusals_asked_at = now
        for (
            connection,
            library,
            work_id,
            destination,
            plan_id,
        ) in self._repository.next_refused_field_effect_writes(
            self._libraries, self._refusal_probe_after
        ):
            if self._stop.is_set():
                return
            self._refusal_probe_after[connection, destination] = plan_id
            self._ask_refused_field(connection, library, work_id, destination)

    def _ask_refused_field(
        self, connection: str, library: str, work_id: str, destination: str
    ) -> None:
        """Observe one field on one work, and lift its refusal if disproved."""
        capability = self._capabilities.get((connection, library))
        if capability is None:
            return
        observed_at = self._clock()
        observed = capability.observe(
            _CapabilityProbe(work_id, destination)  # type: ignore[arg-type]  # reason: observers read only work_id and destination, which the probe supplies.
        )
        if observed.category == "connection_unavailable":
            # An outage, or a book the service refused, says nothing of the
            # field. Recorded here it would hold every stopped write on the
            # connection with nothing watching for its return.
            return
        affected_review_case_ids: set[str] = set()
        try:
            lifted = self._schedule_capability_ready(
                observed.category,
                connection,
                destination,
                observed_at,
                affected_review_case_ids,
            )
        finally:
            self._flush_affected_review_case_ids(affected_review_case_ids)
        if lifted:
            self.wake()
            # As for a hold's end: the field returns to Library and Attention.
            self._announce("activity", None)
            self._announce("library", None)

    def _revive_due_retries(self) -> None:
        """Try each stopped write again once its wait has passed (#2245).

        A write stopped on a retried failure waits as a field hold does, an
        hour after its first stop and twice as long after each further one,
        at most a day, and is then tried once more; after its last round it
        waits for the owner. Activity shows the write waiting again.
        """
        now = self._clock()
        # No stopped write can be due within its first wait of the epoch.
        if now > FIELD_HOLD_FIRST_SECONDS and (
            self._repository.revive_due_field_effect_retries(now)
        ):
            self.wake()
            self._announce("activity", None)

    def retry_stopped(self, plan_id: str) -> FieldEffectOperation:
        """Try a write that stopped trying once more, at the owner's word.

        A field last refused for its permission or its shape is asked about
        first: the write would otherwise stop on the old answer (#2454).
        """
        operation = self._repository.get_field_effect(plan_id)
        for member in (operation.plan, operation.plan.subtitle_plan()):
            if member is not None and (
                self._repository.field_effect_capability_suspension(
                    member.connection, member.destination
                )
                in {"insufficient_permission", "field_unavailable"}
            ):
                self._ask_refused_field(
                    member.connection,
                    member.library,
                    member.work_id,
                    member.destination,
                )
        retried = self._application(operation).retry_stopped(plan_id)
        self.wake()
        return retried

    def _advance_schedule_cursor(
        self,
        decision: AutomaticDecision
        | CoverAutomaticDecision
        | HumanDecision
        | AuthoredDescriptionDecision
        | tuple[int, str],
        generation: int,
    ) -> None:
        with self._schedule_lock:
            if generation == self._schedule_generation:
                self._schedule_cursor = (
                    decision
                    if isinstance(decision, tuple)
                    else (decision.occurred_at, decision.decision_id)
                )

    def enable(
        self, grants: tuple[tuple[str, tuple[str, ...]], ...]
    ) -> dict[str, object]:
        configured = tuple(library for _, library in self._libraries)
        if (
            type(grants) is not tuple
            or not grants
            or any(type(grant) is not tuple or len(grant) != 2 for grant in grants)
        ):
            raise GuardedApplicationError("consent")
        libraries = tuple(grant[0] for grant in grants)
        submitted = {library: destinations for library, destinations in grants}
        if len(set(libraries)) != len(libraries) or any(
            type(library) is not str
            or library not in configured
            or type(destinations) is not tuple
            or not destinations
            or len(set(destinations)) != len(destinations)
            or any(
                type(destination) is not str
                or destination not in SUPPORTED_DESTINATIONS
                for destination in destinations
            )
            for library, destinations in grants
        ):
            raise GuardedApplicationError("consent")
        if not self._repository.field_effect_backup_ready(fresh=True):
            raise GuardedApplicationError("backup")
        prepared = self._repository.pending_field_effect_decision_counts()
        prepared_libraries = {
            str(item["library"])
            for item in prepared
            if int(cast(int, item["count"])) > 0
        }
        if any(library not in prepared_libraries for library in libraries):
            raise GuardedApplicationError("not_ready")
        readiness = self._capability_readiness(libraries, force=True)
        eligible = {
            str(item["library"]): tuple(
                str(destination["destination"])
                for destination in cast("list[dict[str, object]]", item["destinations"])
                if destination["state"] == "allowed"
            )
            for item in readiness
        }
        if any(item["state"] == "connection_unavailable" for item in readiness) or any(
            not eligible[str(item["library"])] for item in readiness
        ):
            raise GuardedApplicationError("capability")
        if any(
            set(submitted[library]) != set(eligible[library]) for library in libraries
        ):
            raise GuardedApplicationError("capability")
        connection = self._libraries[0][0]
        self._repository.grant_field_effect_consent_matrix(
            connection,
            tuple((library, tuple(sorted(eligible[library]))) for library in libraries),
            self._clock(),
        )
        self.wake()
        return self.activity()

    def destinations_consented(
        self, connection: str, library: str, destinations: tuple[str, ...]
    ) -> bool:
        """Answer whether a decision on any of these destinations would apply.

        This reads the same consent the applier reads at
        `current_field_effect_consent`; it grants nothing and changes nothing.
        A review surface needs it so its reassurance copy can say what is
        actually true of a recorded decision instead of assuming one branch.
        While writes are paused nothing starts applying, so none would (#2609).
        """
        return not self._repository.field_effect_paused() and (
            self.destinations_permitted(connection, library, destinations)
        )

    def destinations_permitted(
        self, connection: str, library: str, destinations: tuple[str, ...]
    ) -> bool:
        """Answer whether any of these destinations has consent, paused or not:
        a decision recorded now is written at the latest once writes resume."""
        if (connection, library) not in self._applications:
            return False
        for destination in destinations:
            try:
                self._repository.current_field_effect_consent(
                    connection, library, destination
                )
            except FieldEffectError as error:
                if error.code == "consent":
                    continue
                return False
            return True
        return False

    def revoke(self, connection: str, library: str) -> dict[str, object]:
        if (connection, library) not in self._applications:
            raise GuardedApplicationError("consent")
        self._repository.revoke_library_field_effect_consents(
            connection, library, self._clock()
        )
        self.wake()
        return self.activity()

    def set_paused(self, paused: bool) -> None:
        next(iter(self._applications.values())).set_paused(paused)
        if paused:
            # Dropped until the next schedule; resuming wakes one, which
            # records again whatever still waits. Waiting plans keep theirs.
            with self._schedule_lock:
                self._unplanned_probes.clear()
        self._announce("activity", None)
        if not paused:
            self.wake()

    def return_to_automatic(
        self,
        review_case_id: str,
        destination: str,
    ) -> None:
        context = self._repository.owner_field_resume_context(
            review_case_id, destination
        )
        if context is None:
            raise GuardedApplicationError("manual_hold")
        connection, library, answer_token = context
        try:
            progress = self._request_scan(connection, library)
        except Exception as error:
            # ``_request_scan`` is an injected callable reaching the target
            # through the preparation pipeline, so its raisable set belongs to
            # whatever the composition root bound. A scan that was not
            # requested cannot release the hold, and breadth is what keeps this
            # fail-closed: the hold stays until a scan is demonstrably running.
            raise GuardedApplicationError("scan") from error
        scan_id = getattr(progress, "scan_id", None)
        requested_at = getattr(progress, "updated_at", None)
        if type(scan_id) is not str or type(requested_at) is not int:
            raise GuardedApplicationError("scan")
        persisted = self._repository.request_owner_field_resume(
            review_case_id,
            destination,
            answer_token,
            scan_id,
            requested_at,
            self._clock(),
        )
        if not persisted:
            raise GuardedApplicationError("manual_hold")
        self._wake.set()

    @contextmanager
    def write_turn(self) -> Iterator[None]:
        """Send an owner's request apart from every other runtime's writes.

        The worker's start-up recovery, here or in the next runtime, would take
        a write a request is sending for one nobody is (#2633).
        """
        with (
            nullcontext(True)
            if self._operation_admission is None
            else self._operation_admission.workers("writes", self, self._stop.is_set)
        ) as taken:
            if not taken:
                raise GuardedApplicationError("draining")
            yield

    def status(self, plan_id: str) -> FieldEffectOperation:
        return self._repository.get_field_effect(plan_id)

    def apply(self, plan_id: str) -> FieldEffectOperation:
        operation = self._repository.get_field_effect(plan_id)
        application = self._application(operation)
        affected_review_case_ids: set[str] = set()
        completed = False
        delegated_error: BaseException | None = None
        try:
            with self._slot:
                applied = application.apply(plan_id, affected_review_case_ids)
            completed = True
            if (applied.state, applied.failure) == ("stale", "connection"):
                self._wait_for_connection(
                    (applied.plan.connection, applied.plan.library)
                )
            return applied
        except BaseException as error:
            delegated_error = error
            raise
        finally:
            try:
                self._flush_application_updates(affected_review_case_ids, completed)
            except BaseException:
                if delegated_error is None:
                    raise

    def reconcile(self, plan_id: str) -> FieldEffectOperation:
        operation = self._repository.get_field_effect(plan_id)
        application = self._application(operation)
        plan = operation.plan
        # A field whose kept read-back settles has decisions the schedule
        # passed over while it waited, so it starts over (#2200).
        kept = operation.state == "reconciling" and (
            self._repository.field_effect_readback_pending(
                plan.connection, plan.library, plan.work_id, plan.destination
            )
        )
        affected_review_case_ids: set[str] = set()
        completed = False
        delegated_error: BaseException | None = None
        try:
            with self._slot:
                reconciled = application.reconcile(plan_id, affected_review_case_ids)
            completed = True
            return reconciled
        except BaseException as error:
            delegated_error = error
            raise
        finally:
            # Once its outcome commits, even when its cleanup then fails.
            if kept:
                self._wake_once_settled(plan_id)
            try:
                self._flush_application_updates(affected_review_case_ids, completed)
            except BaseException:
                if delegated_error is None:
                    raise

    def _flush_application_updates(
        self, affected_review_case_ids: set[str], completed: bool
    ) -> None:
        if not completed and not affected_review_case_ids:
            return
        self._announce("activity", None)
        for review_case_id in sorted(affected_review_case_ids):
            self._announce("library", review_case_id)

    def _flush_affected_review_case_ids(
        self, affected_review_case_ids: set[str]
    ) -> None:
        if not affected_review_case_ids:
            return
        self._announce("activity", None)
        for review_case_id in sorted(affected_review_case_ids):
            self._announce("library", review_case_id)

    def schedule(self, limit: int = 100) -> int:
        affected_review_case_ids: set[str] = set()
        try:
            return self._schedule(limit, affected_review_case_ids)
        finally:
            self._flush_affected_review_case_ids(affected_review_case_ids)

    def _set_last_failure(self, code: str | None) -> None:
        if code != self._last_failure:
            self._last_failure = code
            self._announce("activity", None)

    def _count_pass(self, unexpected: bool, *, completed: bool = False) -> None:
        """Time a run of passes that fail unexpectedly. An expected failure
        ends a run not yet reported. A completed pass clears a report, and so
        does a failed pass that applied or settled a write first: the store
        worked, so a failure after it starts a new run."""
        if self._pass_progressed:
            self._pass_progressed = False
            self._failing_since = None
            if self._writes_failing:
                self._writes_failing = False
                self._announce("activity", None)
        if completed:
            self._failing_since = None
            if self._writes_failing:
                self._writes_failing = False
                self._announce("activity", None)
            return
        if not unexpected:
            if not self._writes_failing:
                self._failing_since = None
            return
        now = self._monotonic()
        if self._failing_since is None:
            self._failing_since = now
        elif (
            not self._writes_failing
            and now - self._failing_since >= _WRITES_FAILING_SECONDS
        ):
            self._writes_failing = True
            self._announce("activity", None)

    def _name_decision_failure(
        self,
        decision: AutomaticDecision
        | CoverAutomaticDecision
        | HumanDecision
        | AuthoredDescriptionDecision,
        code: str,
    ) -> None:
        self._failed_decision = (decision.decision_id, code)
        self._set_last_failure(code)
        # The last failure of a walk is the one named, so the cases checked
        # again keep the order they failed in.
        self._recheck_cases.pop(decision.review_case_id, None)
        self._recheck_cases[decision.review_case_id] = None

    def _clear_decision_failure(self, decision_id: str) -> None:
        if (
            self._failed_decision is not None
            and self._failed_decision[0] == decision_id
        ):
            self._failed_decision = None
            self._set_last_failure(None)

    def _schedule_capability_ready(
        self,
        category: str,
        connection: str,
        destination: str,
        observed_at: int,
        affected_review_case_ids: set[str],
    ) -> bool:
        """Apply the same recoverable suspension rule to each planned member."""
        if category != "allowed":
            scope = (
                "connection" if category == "connection_unavailable" else "destination"
            )
            affected_review_case_ids.update(
                self._repository.suspend_field_effect_capability(
                    scope=scope,
                    connection=connection,
                    destination=destination,
                    reason=category,
                    changed_at=observed_at,
                )
            )
            return False
        for reason in ("insufficient_permission", "field_unavailable"):
            self._repository.clear_field_effect_capability_suspension(
                scope="destination",
                connection=connection,
                destination=destination,
                reason=reason,
                observed_at=observed_at,
            )
        self._repository.clear_field_effect_capability_suspension(
            scope="connection",
            connection=connection,
            destination="",
            reason="connection_unavailable",
            observed_at=observed_at,
        )
        return (
            self._repository.field_effect_capability_suspension(connection, destination)
            is None
        )

    def _settle_owner_answers(self) -> None:
        self._complete_owner_field_resumes()
        # A question check left waiting for a plan or a Resume is checked
        # again once that has ended (ADR-0108, contract T12); like Resume's
        # completion, only where the application runs beside preparation.
        retry = getattr(self._repository, "retry_question_checks", None)
        if retry is not None and self._scan_progress is not None:
            retry(
                None,
                self._clock(),
                provisional_only=True,
                settled=self._answer_settled,
            )

    def _answer_settled(self, review_case_id: str, asked_again: bool) -> None:
        """Take a carried answer's new decision, which nothing else names, and
        tell the pages that show the case (#2246). Activity's row for the
        choice changes only where it is asked again; a carried one changes
        there once it is planned."""
        self.case_changed(review_case_id)
        self._announce("library", review_case_id)
        self._announce("case", review_case_id)
        if asked_again:
            self._announce("activity", None)

    def _schedule(self, limit: int, affected_review_case_ids: set[str]) -> int:
        self._settle_owner_answers()
        with self._schedule_lock:
            generation = self._schedule_generation
            epoch = self._notice_epoch
            cursor = self._schedule_cursor
        self._page.clear()
        documents = self._repository.pending_field_effect_decision_documents(
            limit, cursor
        )
        planned = 0
        for document in documents:
            decision = self._pending_decision(document)
            if not isinstance(decision, tuple):
                planned += self._schedule_decision(
                    decision, generation, epoch, affected_review_case_ids
                )
            self._advance_schedule_cursor(decision, generation)
        if planned and not affected_review_case_ids:
            self._announce("activity", None)
        return planned

    def _schedule_decision(
        self,
        decision: AutomaticDecision
        | CoverAutomaticDecision
        | HumanDecision
        | AuthoredDescriptionDecision,
        generation: int,
        epoch: int,
        affected_review_case_ids: set[str],
    ) -> bool:
        """Plan one pending decision; whether a plan was formed."""
        if type(decision) is HumanDecision and decision.application != "apply":
            # A decision retained from before audiobook writes existed
            # is history, not pending work, and a carried `settled` row
            # plans nothing (ADR-0108). Advancing past it keeps the
            # schedule moving and forms no plan the target could ever
            # receive (#968).
            return False
        if type(decision) is HumanDecision and decision.destination == "cover":
            # Its authority also stands on the picture's file, the provider's
            # state and the cover rules in force, which no stamp sees (#2653).
            self._recheck_cases.setdefault(decision.review_case_id)
        # This is intentionally before authority, consent and capability: an
        # equal automatic candidate is a terminal decision fact, not a write.
        no_change = getattr(
            self._repository, "record_current_field_effect_no_change", None
        )
        try:
            if (
                type(decision) in (AutomaticDecision, AuthoredDescriptionDecision)
                and no_change is not None
                and no_change(decision, self._clock())
            ):
                self._clear_decision_failure(decision.decision_id)
                return False
            snapshot = self._authority.resolve(decision)
        except (FieldEffectError, GuardedApplicationError, ValueError) as error:
            # Retirement answers a binding that no longer holds. A storage
            # fault says nothing about the selection, and retiring on one
            # would write a `stale` cover event and swallow the fault, so
            # it propagates instead. The resolver only began naming this
            # code when its storage faults stopped escaping untyped.
            code = getattr(error, "code", None)
            if code == "persistence":
                raise
            if decision.destination == "cover" and (
                self._repository.retire_stale_cover_decision(
                    decision.decision_id, self._clock()
                )
            ):
                return False
            # A buffered document may have been withdrawn since its page was
            # read, with no notice to say so: discovery's own retirements,
            # or another process. A decision no longer pending has nothing
            # left to fail; one still pending fails as before (#2115).
            if (
                decision.destination == "cover" or type(error) is FieldEffectError
            ) and self._withdrawn(decision):
                return False
            # One decision that cannot bind is a fact about that decision,
            # not about the queue behind it. The pending order is a single
            # union across every library, so aborting here starves every
            # later decision -- human accepts included -- until a restart
            # meets the same row again. A cover this retired once on a case
            # still current is pending on every later walk (#2862). Name the
            # failure and move on; a storage fault still propagates, because
            # it says nothing about this decision and the next read would
            # fault too.
            if type(error) is FieldEffectError:
                self._name_decision_failure(decision, code or "unavailable")
                return False
            raise
        self._clear_decision_failure(decision.decision_id)
        key = (snapshot.connection, snapshot.library)
        application = self._applications.get(key)
        capability = self._capabilities.get(key)
        if application is None or capability is None:
            return False
        # A field whose write is kept for its read-back across an upgrade
        # plans nothing until the read settles it, as under a field hold;
        # the settled read starts the schedule over (ADR-0108, #2200).
        if any(
            self._repository.field_effect_readback_pending(
                snapshot.connection, snapshot.library, snapshot.work_id, destination
            )
            for destination in (
                (snapshot.destination, "subtitle")
                if snapshot.paired_bundle_id is not None
                else (snapshot.destination,)
            )
        ):
            return False
        try:
            consent = self._repository.current_field_effect_consent(
                snapshot.connection, snapshot.library, snapshot.destination
            )
        except FieldEffectError as error:
            if error.code == "consent":
                return False
            raise
        del consent
        # A decision released by a lost connection is planned again with
        # its waiting plan's capability unless the connection is still
        # lost: the preclaim's guards then decide, staling a field refusal
        # through its own code and counting a lost connection against the
        # bound. While the connection is lost it is observed here, as any
        # other decision is (#1402), and a decision with no plan waits
        # through its own item, spending no re-plan attempt (#1423).
        released = self._repository.field_effect_connection_replan(decision.decision_id)
        observed_at = self._clock()
        if (
            released is not None
            and self._repository.field_effect_capability_suspension(
                snapshot.connection, snapshot.destination
            )
            != "connection_unavailable"
        ):
            capability_digest = released.plan.capability_digest
        else:
            probe = _CapabilityProbe(snapshot.work_id, snapshot.destination)
            observed = capability.observe(
                probe  # type: ignore[arg-type]  # reason: observers read only work_id and destination, which the probe supplies; a full FieldEffectPlan does not exist before planning.
            )
            if not self._schedule_capability_ready(
                observed.category,
                snapshot.connection,
                snapshot.destination,
                observed_at,
                affected_review_case_ids,
            ):
                lost = observed.category == "connection_unavailable"
                if lost and released is not None:
                    self._wait_for_connection(key)
                elif lost and not observed.connection_reached:
                    self._wait_for_connection(
                        key, (decision.decision_id, probe, generation, epoch)
                    )
                return False
            capability_digest = observed.digest
        operation: FieldEffectOperation | None
        try:
            if snapshot.paired_bundle_id is not None:
                operation = self._plan_paired_title(
                    decision,
                    snapshot,
                    application,
                    capability,
                    released,
                    capability_digest,
                    observed_at,
                    key,
                    generation,
                    epoch,
                    affected_review_case_ids,
                )
            else:
                operation = application.plan(
                    decision,
                    connection=snapshot.connection,
                    library=snapshot.library,
                    work_id=snapshot.work_id,
                    destination=snapshot.destination,
                    pre_value=snapshot.pre_value,
                    desired_value=snapshot.decision_value,
                    target_fingerprint=snapshot.target_fingerprint,
                    target_version=snapshot.target_version,
                    dependency_digests=(
                        snapshot.dependency_digests or (snapshot.target_fingerprint,)
                    ),
                    capability_digest=capability_digest,
                    allow_corrective_keep_current=(
                        type(decision) is HumanDecision
                        and decision.outcome == "keep_current"
                    ),
                )
        except (FieldEffectError, GuardedApplicationError) as error:
            # The owner answered one half of the title and subtitle, which
            # holds both (ADR-0073): nothing plans, and nothing failed, until
            # that answer is withdrawn (#2875).
            if error.code == "bundle_answered":
                return False
            # A later answer for the field replaced this decision while it was
            # read and checked: its plan's record refuses it and nothing plans
            # (#2663, #2664). Or the plan does not match what the decision
            # binds now, or cannot carry its value, which are facts about that
            # decision too. One still pending is named, as a decision that
            # cannot bind is, so the queue behind it still moves. A storage
            # fault, like any other code, propagates.
            if error.code not in {
                "authority",
                "authority_binding",
                "invalid_value",
                "plan_too_large",
            }:
                raise
            if not self._withdrawn(decision):
                self._name_decision_failure(decision, error.code)
            return False
        if operation is None:
            return False
        if (
            snapshot.destination == "cover"
            and operation.state == "superseded"
            and self._repository.field_effect_cleanup_pending(operation.plan.plan_id)
        ):
            # Its revive was refused until its recovery bytes are gone. A
            # notice since the decision was read may have withdrawn it, so the
            # schedule starts over instead (#2115).
            with self._schedule_lock:
                if epoch == self._notice_epoch:
                    self._revives_awaiting_cleanup.add(operation.plan.plan_id)
                else:
                    self._reset_schedule("notice")
        return True

    def _plan_paired_title(
        self,
        decision: AutomaticDecision
        | CoverAutomaticDecision
        | HumanDecision
        | AuthoredDescriptionDecision,
        snapshot: AuthoritySnapshot,
        application: GuardedFieldApplication,
        capability: CapabilityObserver,
        released: FieldEffectOperation | None,
        capability_digest: str,
        observed_at: int,
        key: tuple[str, str],
        generation: int,
        epoch: int,
        affected_review_case_ids: set[str],
    ) -> FieldEffectOperation | None:
        """Plan a title with its paired subtitle; None where nothing plans."""
        if decision.destination != "title" or type(decision) is not AutomaticDecision:
            return None
        siblings = tuple(
            sibling
            for sibling in (
                self._pending_decision(raw)
                for raw in self._repository.get_review_case_decisions(
                    decision.review_case_id
                )
            )
            if not isinstance(sibling, tuple)
        )
        sibling = next(
            (
                item
                for item in siblings
                if item.decision_id == snapshot.paired_decision_id
            ),
            None,
        )
        if type(sibling) is not AutomaticDecision or sibling.destination != "subtitle":
            return None
        sibling_snapshot = self._authority.resolve(sibling)
        if (
            sibling_snapshot.paired_bundle_id != snapshot.paired_bundle_id
            or sibling_snapshot.paired_decision_id != decision.decision_id
        ):
            return None
        try:
            self._repository.current_field_effect_consent(
                snapshot.connection, snapshot.library, "subtitle"
            )
        except FieldEffectError as error:
            if error.code != "consent":
                raise
            return None
        waiting = None if released is None else released.plan.subtitle_companion
        if (
            waiting is not None
            and self._repository.field_effect_capability_suspension(
                snapshot.connection, "subtitle"
            )
            != "connection_unavailable"
        ):
            companion_digest = waiting.capability_digest
        else:
            probe = _CapabilityProbe(snapshot.work_id, "subtitle")
            companion_capability = capability.observe(
                probe  # type: ignore[arg-type]  # reason: observers read work_id and destination; the paired plan does not exist until both capabilities pass.
            )
            if not self._schedule_capability_ready(
                companion_capability.category,
                snapshot.connection,
                "subtitle",
                observed_at,
                affected_review_case_ids,
            ):
                lost = companion_capability.category == "connection_unavailable"
                if lost and released is not None:
                    self._wait_for_connection(key)
                elif lost and not companion_capability.connection_reached:
                    self._wait_for_connection(
                        key, (decision.decision_id, probe, generation, epoch)
                    )
                return None
            companion_digest = companion_capability.digest
        return application.plan_title_subtitle(
            decision,
            sibling,
            title_capability_digest=capability_digest,
            subtitle_capability_digest=companion_digest,
        )

    def _withdrawn(
        self,
        decision: AutomaticDecision
        | CoverAutomaticDecision
        | HumanDecision
        | AuthoredDescriptionDecision,
    ) -> bool:
        """Whether a decision that failed is no longer pending at all."""
        documents = self._repository.pending_field_effect_case_decision_documents(
            decision.review_case_id
        )
        return len(documents) < _PAGE and all(
            (pending[1] if isinstance(pending, tuple) else pending.decision_id)
            != decision.decision_id
            for pending in map(self._pending_decision, documents)
        )

    def _schedule_next(self, affected_review_case_ids: set[str]) -> bool:
        """Take one pending decision: a changed case's first, then the walk's.

        A walk reads the pending decisions a page at a time and takes one per
        cycle. Once it has read them all the worker rests: only a restart, a
        changed case, or an unsolicited walk once the database has moved reads
        them again (#2115). While no write permission is given, a database that
        moved without touching what they were evaluated from brings back only
        the cases that depend on more than it (#2653). Whether anything was
        taken or read.
        """
        with self._schedule_lock:
            noticed = list(self._noticed_cases)
        if len(noticed) > 1:
            order = {case: index for index, case in enumerate(self._recheck_cases)}
            noticed.sort(key=lambda case: (order.get(case, -1), case))
        for review_case_id in noticed:
            with self._schedule_lock:
                generation = self._schedule_generation
                epoch = self._notice_epoch
            documents = self._repository.pending_field_effect_case_decision_documents(
                review_case_id
            )
            with self._schedule_lock:
                # A notice during the read may follow a commit it missed.
                if epoch == self._notice_epoch:
                    self._noticed_cases.discard(review_case_id)
            self._case_queue = [
                entry for entry in self._case_queue if entry[0] != review_case_id
            ]
            if len(documents) >= _PAGE:
                self._restart_schedule("notice")
            else:
                self._case_queue.extend(
                    (review_case_id, generation, epoch, document)
                    for document in documents
                )
        with self._schedule_lock:
            generation = self._schedule_generation
            epoch = self._notice_epoch
            walked = self._walked_generation == generation
        # A changed case's decisions are taken behind the cursor or ahead of
        # it alike, and move it nowhere; a restart walks them anyway.
        self._case_queue = [
            entry for entry in self._case_queue if entry[1] == generation
        ]
        if self._case_queue:
            entry = self._case_queue.pop(0)
            try:
                queued = self._pending_decision(entry[3])
                planned = not isinstance(queued, tuple) and self._schedule_decision(
                    queued,
                    entry[1],
                    entry[2],
                    affected_review_case_ids,
                )
            except BaseException:
                # Read the case again rather than replay a document that may
                # be what failed.
                self._case_queue = [
                    queued for queued in self._case_queue if queued[0] != entry[0]
                ]
                with self._schedule_lock:
                    self._noticed_cases.add(entry[0])
                raise
            if planned and not affected_review_case_ids:
                self._announce("activity", None)
            return True
        now = self._clock()
        if self._page and (
            self._page_key != (generation, epoch)
            or now - self._page_read_at >= _PAGE_SECONDS
        ):
            self._page.clear()
        if not self._page and not walked:
            self._settle_owner_answers()
            with self._schedule_lock:
                if self._noticed_cases:
                    return True
                generation = self._schedule_generation
                epoch = self._notice_epoch
                cursor = self._schedule_cursor
            if self._walk_generation != generation:
                self._walk_pages = 0
                self._walk_decisions = 0
                # Both before the first page, the revision first: a change
                # during any of the three reads as moved.
                self._walk_revision = self._repository.field_effect_revision()
                self._walk_stamp = self._repository.field_effect_waiting_stamp()
                self._recheck_cases.clear()
                self._walk_generation = generation
            documents = self._repository.pending_field_effect_decision_documents(
                _PAGE, cursor
            )
            with self._schedule_lock:
                if (generation, epoch) != (
                    self._schedule_generation,
                    self._notice_epoch,
                ):
                    return True
            self._walk_pages += 1
            self._page = list(documents)
            self._page_key = (generation, epoch)
            self._page_read_at = now
            self._page_last = len(documents) < _PAGE
            if not documents:
                self._complete_walk(generation)
                return False
        if self._page:
            try:
                decision = self._pending_decision(self._page[0])
                planned = not isinstance(decision, tuple) and self._schedule_decision(
                    decision, generation, epoch, affected_review_case_ids
                )
            except BaseException:
                # The cursor stays before it, so the next page reads it again.
                self._page.clear()
                raise
            self._page.pop(0)
            self._advance_schedule_cursor(decision, generation)
            self._walk_decisions += 1
            if planned and not affected_review_case_ids:
                self._announce("activity", None)
            if not self._page and self._page_last:
                self._complete_walk(generation)
            return True
        self._settle_owner_answers()
        with self._schedule_lock:
            # What settled is taken now, not at the next poll.
            if (generation, epoch) != (self._schedule_generation, self._notice_epoch):
                return True
        if (
            self._walk_ended_at is not None
            and now - self._walk_ended_at >= _UNSOLICITED_WALK_SECONDS
        ):
            # A change nothing announced is found within this long.
            self._walk_ended_at = now
            revision = self._repository.field_effect_revision()
            if revision != self._walk_revision:
                stamp = self._repository.field_effect_waiting_stamp()
                # Each case costs a read of its own, so past a page of them the
                # walk is the cheaper way to check them.
                if (
                    stamp is None
                    or stamp != self._walk_stamp
                    or len(self._recheck_cases) > _PAGE
                ):
                    self._restart_schedule("revision")
                    return True
                self._walk_revision = revision
                with self._schedule_lock:
                    self._noticed_cases.update(self._recheck_cases)
                return bool(self._recheck_cases)
        return False

    def _complete_walk(self, generation: int) -> None:
        with self._schedule_lock:
            if generation != self._schedule_generation:
                return
            self._walked_generation = generation
            cause = self._walk_cause
        # Read again at the end: a pointer that moved during the walk can move
        # back before the next check, which the stamp taken before the first
        # page would then read as no change at all.
        if self._repository.field_effect_waiting_stamp() != self._walk_stamp:
            self._walk_stamp = None
        self._walk_ended_at = self._clock()
        _walk_event(cause, self._walk_pages, self._walk_decisions)

    def run_cycle(self) -> bool:
        """Report bounded selection progress or an applied plan, not plan count."""
        # Each repository operation owns its local database boundary. Selection
        # stays bounded while target observation and application run outside it.
        affected_review_case_ids: set[str] = set()
        try:
            progressed = self._schedule_next(affected_review_case_ids)
        finally:
            self._flush_affected_review_case_ids(affected_review_case_ids)
        selected = cast(
            "tuple[str, str] | None",
            self._serialize(
                lambda: self._repository.next_field_effect_plan_id(self._last_library)
            ),
        )
        if selected is None:
            return progressed
        plan_id, library = selected
        try:
            self.apply(plan_id)
        except GuardedApplicationError as error:
            # The posture or case changed between selection and the guard:
            # the plan waits unclaimed and selection now passes it by, so
            # this is an empty poll, not a failure (#1568).
            if error.code != "deferred":
                raise
            return True
        self._last_library = library
        self._pass_progressed = True
        return True

    def classify_request(self, work_class: WorkClass) -> AbstractContextManager[None]:
        """Carry purpose to this reader without entering its admission queue."""
        return (
            nullcontext()
            if self._operation_admission is None
            else self._operation_admission.classify(work_class)
        )

    def activity(
        self,
        *,
        search: str | None = None,
        result: Literal["stopped"] | None = None,
        event_type: str = "all",
        range_days: int = 30,
        page: int = 1,
        page_size: int = 25,
    ) -> dict[str, object]:
        normalized_search = search_fold(search.strip()) if search is not None else None
        if (
            (
                normalized_search is not None
                and (not normalized_search or len(normalized_search) > 128)
            )
            or event_type
            not in {"all", "review", "policy", "metadata", "safety", "unknown"}
            or result not in (None, "stopped")
            or range_days not in {7, 30, 90}
            or type(page) is not int
            or not 1 <= page <= 1_000_000
            or page_size not in {25, 50, 100}
        ):
            raise GuardedApplicationError("activity_query")
        with self._activity_reader_lock:
            return self._activity_snapshot(
                lambda: self._activity_projection(
                    normalized_search=normalized_search,
                    result=result,
                    event_type=event_type,
                    range_days=range_days,
                    page=page,
                    page_size=page_size,
                )
            )

    def activity_consent(self) -> dict[str, object]:
        """Read the consent inputs Activity states, without its history (#1236).

        Library's write-ready notice needs only these, and none is an Activity
        fact, so the read takes no catch-up and waits for no history step.
        """
        with self._activity_reader_lock:
            return self._repository.field_effect_consent_snapshot(self._consent_state)

    def _consent_state(self) -> dict[str, object]:
        permission, waiting, _ = self._consent_projection(
            self._repository.field_effect_consent_summary(self._libraries)
        )
        return {
            "backup_ready": None,
            "capabilities": permission["capabilities"],
            "configured_libraries": permission["configured_libraries"],
            "lapsed_consents": permission["lapsed_consents"],
            # Library's notice says prepared changes wait for Resume writes
            # while paused, as Activity's card does (#2260).
            "paused": self._repository.field_effect_paused(),
            "waiting": waiting,
        }

    def activity_permission_readiness(self) -> dict[str, object]:
        with self._activity_reader_lock:
            return self._repository.field_effect_permission_readiness_snapshot(
                self._permission_readiness_projection
            )

    def _permission_readiness_projection(
        self, backup_ready: bool | None
    ) -> dict[str, object]:
        permission, _ = self._permission_projection(
            self._repository.field_effect_activity_summary(self._libraries)
        )
        permission.pop("enabled_libraries")
        permission.pop("lapsed_consents")
        return {
            **permission,
            "backup_ready": backup_ready,
            "plan": self._inline_write_plan(),
        }

    def _configured_prepared_counts(self) -> tuple[dict[str, object], ...]:
        """The prepared counts of the libraries configured in Settings.

        The store keeps a removed library's rows (#2208), and no grant can be
        offered for one, so its prepared work is not awaiting permission and
        counts toward no total beside the offer (#2605).
        """
        return tuple(
            row
            for row in self._repository.pending_field_effect_decision_counts()
            if (row["connection"], row["library"]) in self._libraries
        )

    def _inline_write_plan(self) -> dict[str, object]:
        """Group every prepared change and resolve a bounded set of examples.

        Counts are the counts statement's, less the decisions an earlier
        version qualified, which permission never writes (#1261): the total is
        ``prepared.total - prepared.stale_manifest`` of the same snapshot, and a
        group left with nothing to write is not listed. Up to ``INLINE_ALL``
        every change is listed; past it each group shows its first few, within
        ``INLINE_ROWS``, and a later group carries its count only.
        """
        applicable: dict[tuple[str, str, str], int] = {}
        for counted in self._configured_prepared_counts():
            group = (
                str(counted["library"]),
                str(counted["destination"]),
                str(counted["origin"]),
            )
            applicable[group] = (
                applicable.get(group, 0)
                + int(cast(int, counted["count"]))
                - int(cast(int, counted["stale_manifest"]))
            )
        counts = {group: count for group, count in applicable.items() if count > 0}
        total = sum(counts.values())
        library_order = tuple(name for _, name in self._libraries)
        order = sorted(counts, key=group_order(library_order))
        entries = (
            ()
            if not total
            else self._repository.pending_field_effect_plan_entries(
                None, INLINE_ALL, library_order, self._libraries
            )
            if total <= INLINE_ALL
            else self._repository.pending_field_effect_plan_entries(
                EXAMPLES_PER_GROUP,
                EXAMPLES_PER_GROUP * len(order),
                library_order,
                self._libraries,
            )
        )
        chosen: dict[tuple[str, str, str], list[str]] = {}
        for _, library, origin, destination, decision_id, _ in entries:
            chosen.setdefault((library, destination, origin), []).append(decision_id)
        budget = INLINE_ROWS
        for group in order:
            chosen[group] = chosen.get(group, [])[: max(budget, 0)]
            budget -= len(chosen[group])
        documents = self._repository.field_effect_plan_documents(
            tuple(value for group in order for value in chosen[group])
        )
        groups = []
        for group in order:
            rows = [
                inline_row(row)
                for decision_id in chosen[group]
                if (row := self._plan_row(documents.get(decision_id))) is not None
            ]
            library, destination, kind = group
            groups.append(
                {
                    "library": library,
                    "destination": destination,
                    "kind": kind,
                    "count": counts[group],
                    "rows": rows,
                }
            )
        return {"total": total, "groups": groups}

    def _plan_row(self, document: str | None) -> PlanRow | None:
        """Resolve one prepared decision, or ``None`` when it cannot be read.

        A storage fault cannot be represented as an unreadable row, so it
        propagates (the rule ``_capability_readiness`` follows).
        """
        if document is None:
            return None
        try:
            decision = self._decision(document)
            snapshot = self._authority.resolve(decision)
            named = self._repository.field_effect_plan_row(decision)
        except (FieldEffectError, GuardedApplicationError, ValueError) as error:
            if getattr(error, "code", None) == "persistence":
                raise
            return None
        return PlanRow(
            library=snapshot.library,
            work=str(named["work"]),
            authors=str(named["authors"]),
            destination=snapshot.destination,
            kind="automatic"
            if type(decision) is AutomaticDecision
            or type(decision) is CoverAutomaticDecision
            or (
                type(decision) is AuthoredDescriptionDecision
                and decision.origin != "human"
            )
            else "human",
            current=snapshot.pre_value,
            new=project_decision_value(snapshot.destination, snapshot.decision_value),
            reason=plan_reason(decision),
            sources=tuple(cast("list[str]", named["sources"])),
        )

    def activity_write_plan_file(
        self,
        format: PlanFormat,
        closing: Callable[[], bool],
        library_labels: Mapping[str, str],
    ) -> ProducedStream:
        """Make the complete write plan as one CSV or JSON file, sent as made.

        The list of changes is read in one short snapshot and each chunk of
        rows in a bounded one of its own, with no Activity catch-up; none is
        open while bytes are sent. A work's rows are adjacent, so a snapshot's
        bounded caches reuse its case and documents. Nothing is stored, sent
        or granted.
        """
        if format not in {"csv", "json"}:
            raise GuardedApplicationError("activity_query")

        def produce(
            emit: Callable[[bytes], None], cancelled: Callable[[], bool]
        ) -> None:
            # A second download waits for the first to end, which it does by
            # itself, and gives up at once when it is stopped or closing.
            while not self._activity_reader_lock.acquire(timeout=_READER_WAIT_SECONDS):
                if cancelled():
                    raise GuardedApplicationError("unavailable")
            try:
                self._write_plan_file(format, emit, cancelled, library_labels)
            finally:
                self._activity_reader_lock.release()

        return ProducedStream(produce, closing)

    def _write_plan_file(
        self,
        format: PlanFormat,
        emit: Callable[[bytes], None],
        cancelled: Callable[[], bool],
        library_labels: Mapping[str, str],
    ) -> None:
        # The store keeps a rollback journal: a read transaction refuses every
        # other connection's commit. So each read below is a snapshot of its
        # own that has ended before anything is emitted.
        snapshot = self._repository.field_effect_write_plan_snapshot
        # Like the panel beside it, the file lists configured libraries only
        # (#2605).
        listing = snapshot(
            lambda: {
                "total": sum(
                    int(cast(int, row["count"]))
                    for row in self._configured_prepared_counts()
                ),
                # The pairs are filtered before the row limit, so a removed
                # connection's library of the same name takes none of it.
                "entries": self._repository.pending_field_effect_plan_entries(
                    None,
                    FILE_ROWS,
                    tuple(name for _, name in self._libraries),
                    self._libraries,
                ),
            },
            cancelled,
        )
        made_at = self._clock()
        entries = cast(
            "tuple[tuple[str, str, str, str, str, str], ...]", listing["entries"]
        )
        encoder = PlanFileEncoder(format, library_labels)
        emit(encoder.head)
        position = unreadable = changed = 0
        rows: list[PlanRow] = []

        def read_chunk() -> dict[str, object]:
            nonlocal position, unreadable, changed
            decision_ids = tuple(
                entry[4] for entry in entries[position : position + CLOSING_CHECK_ROWS]
            )
            deadline = time.monotonic() + CHUNK_SNAPSHOT_SECONDS
            # Listed a moment ago; applied, replaced or withdrawn since, it is
            # no longer a prepared change and is not listed.
            prepared = self._repository.prepared_field_effect_decisions(decision_ids)
            documents = self._repository.field_effect_plan_documents(decision_ids)
            for decision_id in decision_ids:
                position += 1
                if decision_id not in prepared:
                    changed += 1
                elif (row := self._plan_row(documents.get(decision_id))) is None:
                    unreadable += 1
                else:
                    rows.append(row)
                if time.monotonic() >= deadline:
                    break
            return {}

        while position < len(entries):
            if cancelled():
                raise GuardedApplicationError("unavailable")
            rows.clear()
            snapshot(read_chunk, cancelled)
            chunk = []
            for row in rows:
                line = encoder.row(row)
                if line is None:
                    break
                chunk.append(line)
            # A chunk whose rows were all left out sends nothing.
            if chunk:
                emit(b"".join(chunk))
            if len(chunk) < len(rows):
                break
        emit(
            encoder.tail(
                total=cast(int, listing["total"]),
                unreadable=unreadable,
                changed=changed,
                made_at=made_at,
            )
        )

    def _permission_projection(
        self, data: dict[str, object]
    ) -> tuple[dict[str, object], dict[tuple[str, str, str], int]]:
        """Share the exact destination and prepared-work gates across both reads.

        The second value counts, per connection, library and destination, the prepared
        decisions consent could apply: those not qualified by an earlier
        version (#1261).
        """
        consented = {
            (
                str(value["connection"]),
                str(value["library"]),
                str(value["destination"]),
            )
            for value in cast(
                "list[dict[str, object]]",
                data.pop("consented_destinations", []),
            )
        }
        prepared_rows = self._configured_prepared_counts()
        empty = {"automatic": 0, "human": 0, "total": 0, "stale_manifest": 0}
        # Keyed by connection and library: two connections can each configure
        # a library of the same name.
        prepared_by_library: dict[tuple[str, str], dict[str, int]] = {
            pair: dict(empty) for pair in self._libraries
        }
        # Prepared work that no destination in the offer can carry is what an
        # owner is actually looking at when a screen says a number and an
        # `Enable writes` action beside it. Keeping the two apart is why this is
        # counted per destination rather than per library (#639). It counts
        # what consent could apply: a decision an earlier version qualified
        # never writes, so it is counted on its own, per library, and neither
        # as waiting for permission nor in the offer's prepared changes
        # (#1261).
        applicable_by_destination: dict[tuple[str, str, str], int] = {}
        for item in prepared_rows:
            pair = (str(item["connection"]), str(item["library"]))
            origin = str(item["origin"])
            prepared_destination = str(item["destination"])
            count = int(cast(int, item["count"]))
            stale = int(cast(int, item["stale_manifest"]))
            values = prepared_by_library.setdefault(pair, dict(empty))
            values[origin] += count
            values["total"] += count
            values["stale_manifest"] += stale
            key = (*pair, prepared_destination)
            applicable_by_destination[key] = (
                applicable_by_destination.get(key, 0) + count - stale
            )
        enabled = []
        for connection, library in self._libraries:
            if any(
                candidate_connection == connection and candidate_library == library
                for candidate_connection, candidate_library, _ in consented
            ):
                enabled.append({"connection": connection, "library": library})
        capabilities = self._capability_readiness(
            tuple(library for _, library in self._libraries), force=False
        )
        for capability in capabilities:
            connection = str(capability["connection"])
            library = str(capability["library"])
            for destination in cast(
                "list[dict[str, object]]", capability["destinations"]
            ):
                name = str(destination["destination"])
                destination["consented"] = (connection, library, name) in consented
                destination["prepared"] = applicable_by_destination.get(
                    (connection, library, name), 0
                )
        prepared = {
            name: sum(value[name] for value in prepared_by_library.values())
            for name in empty
        }
        return {
            "configured_libraries": [
                {
                    "connection": connection,
                    "library": library,
                    "prepared": prepared_by_library[(connection, library)],
                }
                for connection, library in self._libraries
            ],
            "capabilities": capabilities,
            "enabled_libraries": enabled,
            # A lapse is stated only for a library this instance still
            # configures, beside the offer that could restore it (#1370).
            "lapsed_consents": [
                value
                for value in cast(
                    "list[dict[str, object]]", data.pop("lapsed_consents")
                )
                if (value["connection"], value["library"]) in self._libraries
            ],
            "prepared": prepared,
        }, applicable_by_destination

    def _activity_projection(
        self,
        *,
        normalized_search: str | None,
        result: Literal["stopped"] | None,
        event_type: str,
        range_days: int,
        page: int,
        page_size: int,
    ) -> dict[str, object]:
        """Project Activity inside the repository's exact read boundary."""

        data = self._repository.field_effect_activity_summary(self._libraries)
        page_projection = self._repository.field_effect_activity_page(
            search=normalized_search,
            stopped_in=self._libraries if result == "stopped" else None,
            event_type=event_type,
            occurred_after=max(0, self._clock() - range_days * 86_400),
            page=page,
            page_size=page_size,
        )
        data["events"] = page_projection["events"]
        data["report_documents"] = page_projection["report_documents"]
        data["current_waiting"] = page_projection["current_waiting"]
        events = data.get("events", [])
        report_documents = data.pop("report_documents", {})
        if (
            type(events) is not list
            or type(report_documents) is not dict
            # A 100-row Activity page may legitimately reference 100 distinct
            # reports.  Keep the application boundary aligned with that closed
            # page-size limit rather than rejecting a valid paged projection.
            or len(report_documents) > 100
            or any(
                type(key) is not str or type(value) is not str
                for key, value in report_documents.items()
            )
        ):
            raise GuardedApplicationError("activity")
        validated_reports = page_projection.get("validated_reports")
        if "validated_reports" in page_projection:
            try:
                if (
                    type(validated_reports) is not dict
                    or set(validated_reports) != set(report_documents)
                    or any(
                        type(key) is not str
                        or type(value) is not MetadataReport
                        or not report_documents[key]
                        or len(report_documents[key].encode("utf-8")) > MAX_REPORT_BYTES
                        or value.report_id != key
                        or value.to_json() != report_documents[key]
                        for key, value in validated_reports.items()
                    )
                ):
                    raise GuardedApplicationError("activity")
            except (ReportValueError, UnicodeError) as error:
                raise GuardedApplicationError("activity") from error
        reports: dict[str, MetadataReport] = {}
        current_waiting = data.get("current_waiting")
        if current_waiting is not None and (
            type(current_waiting) is not dict
            or set(current_waiting)
            != {"destination", "library", "state", "work_id", "work_label"}
            or any(
                type(value) is not str or len(value) > 512
                for value in current_waiting.values()
            )
            or current_waiting["state"]
            not in {"planned", "claimed", "applying", "reconciling", "retryable"}
        ):
            raise GuardedApplicationError("activity")
        for index, event in enumerate(events):
            if type(event) is ReadableActivityEvent:
                events[index] = event.to_data()
                continue
            if type(event) is not dict:
                raise GuardedApplicationError("activity")
            connection = event.get("connection")
            report_id = event.get("report_id")
            if connection is None and report_id is None:
                project_readable_activity_event(event, None)
                continue
            if type(connection) is not str or type(report_id) is not str:
                raise GuardedApplicationError("activity")
            report = reports.get(report_id)
            if report is None:
                report_document = report_documents.get(report_id)
                if type(report_document) is not str:
                    raise GuardedApplicationError("activity")
                try:
                    report = (
                        cast("dict[str, MetadataReport]", validated_reports)[report_id]
                        if validated_reports is not None
                        else MetadataReport.from_json(report_document)
                    )
                except ReportValueError as error:
                    # ``from_json`` now funnels every malformed-document
                    # outcome, the length guard's codec failure included, into
                    # its one declared type, so an unreadable row is one
                    # ``activity`` refusal and a fault in the parser itself is
                    # no longer reclassified as one.
                    raise GuardedApplicationError("activity") from error
                if report.report_id != report_id:
                    raise GuardedApplicationError("activity")
                reports[report_id] = report
            try:
                project_readable_activity_event(event, report)
            except ActivityProjectionError as error:
                raise GuardedApplicationError("activity") from error
        notes = page_projection.get("notes", {})
        if type(notes) is not dict or any(
            type(key) is not str
            or value
            not in {
                "asked_again",
                "asked_again_choices",
                "asked_again_matching",
                "asked_again_matching_written",
                "asked_again_resume",
                "asked_again_retired",
                "asked_again_value",
                "asked_again_withdrawn",
                "cover_stopped",
                "held",
                "held_back",
                "retry_spent",
                "retry_stopped",
                "retry_waiting",
                "title_stopped",
                "waiting_for_check",
                "waiting_for_link",
                "waiting_for_preparation",
            }
            for key, value in notes.items()
        ):
            raise GuardedApplicationError("activity")
        for event in events:
            event["note"] = notes.get(event.get("event_id"))
            if event["note"] == "retry_waiting":
                say_last_try(event)
        # Read with the same default as ``counts``: no field effects, none stopped.
        owner_action = data.setdefault("owner_action_required", 0)
        if type(owner_action) is not int or owner_action < 0:
            raise GuardedApplicationError("activity")
        cleanup = data.pop("cleanup", None)
        if cleanup is not None and (
            type(cleanup) is not dict
            or set(cleanup) != {"pending", "exhausted"}
            or any(type(value) is not int or value < 0 for value in cleanup.values())
        ):
            raise GuardedApplicationError("activity")
        permission, waiting, provider_recovery = self._consent_projection(data)
        return {
            **data,
            **permission,
            "backup_ready": None,
            "waiting": waiting,
            "example": None,
            "last_failure": self._last_failure,
            "writes_failing": self._writes_failing,
            "ledger": {
                "event_type": event_type,
                "page": int(cast(int, page_projection["page"])),
                "page_count": int(cast(int, page_projection["page_count"])),
                "page_size": int(cast(int, page_projection["page_size"])),
                "query": normalized_search,
                "range_days": range_days,
                "total": int(cast(int, page_projection["total"])),
            },
            "schema_version": CONTINUOUS_FIELD_ACTIVITY_SCHEMA,
            "provider_recovery": provider_recovery,
        }

    def _consent_projection(
        self, data: dict[str, object]
    ) -> tuple[
        dict[str, object],
        dict[str, int],
        list[dict[str, int | str | list[str] | None]],
    ]:
        """Project the gates Activity's consent section reads, for both reads.

        Activity and the narrow consent read call this one projection, so the
        Library notice and Activity cannot come to state different offers.
        """
        permission, applicable_by_destination = self._permission_projection(data)
        # Stopped writes tried again on their own, which no state count holds.
        retry_waiting = data.pop("retry_waiting", 0)
        if type(retry_waiting) is not int or retry_waiting < 0:
            raise GuardedApplicationError("activity")
        awaiting_preparation = data.pop("awaiting_preparation", 0)
        if type(awaiting_preparation) is not int or awaiting_preparation < 0:
            raise GuardedApplicationError("activity")
        provider_recovery = list(self._provider_recovery_snapshot())
        if len(provider_recovery) > 100 or any(
            type(item) is not dict
            or set(item)
            not in (
                {"state", "next_eligible_at", "affected_count"},
                {"state", "next_eligible_at", "affected_count", "dispatch_reasons"},
                {"state", "next_eligible_at", "affected_count", "failure_reasons"},
                {
                    "state",
                    "next_eligible_at",
                    "affected_count",
                    "dispatch_reasons",
                    "failure_reasons",
                },
            )
            or item["state"]
            not in {
                "waiting",
                "checking",
                "dormant",
                "recovered",
                "fanout",
                "exhausted",
            }
            or type(item["affected_count"]) is not int
            or not 1 <= item["affected_count"] <= 1_000_000
            or (
                "failure_reasons" in item
                and (
                    type(item["failure_reasons"]) is not list
                    or len(item["failure_reasons"]) > 7
                    or any(
                        type(reason) is not str or reason not in RECOVERY_FAILURES
                        for reason in item["failure_reasons"]
                    )
                    or item["failure_reasons"] != sorted(set(item["failure_reasons"]))
                )
            )
            or (
                "dispatch_reasons" in item
                and (
                    type(item["dispatch_reasons"]) is not list
                    or len(item["dispatch_reasons"])
                    != len(set(item["dispatch_reasons"]))
                    or any(
                        reason
                        not in {
                            "missing_corroboration",
                            "zero_provider_evidence",
                            "settleable_disagreement",
                            "blanket_scan",
                        }
                        for reason in item["dispatch_reasons"]
                    )
                )
            )
            or (
                item["next_eligible_at"] is not None
                and (
                    type(item["next_eligible_at"]) is not int
                    or not 0 <= item["next_eligible_at"] <= 8_640_000_000_000
                )
            )
            for item in provider_recovery
        ):
            raise GuardedApplicationError("activity")
        waiting = _waiting_reasons(
            counts=cast("dict[str, int]", data.get("counts", {})),
            retry_waiting=retry_waiting,
            awaiting_preparation=awaiting_preparation,
            prepared_by_destination=applicable_by_destination,
            capabilities=cast("list[dict[str, object]]", permission["capabilities"]),
            suspensions=cast("list[dict[str, object]]", data.get("suspensions", [])),
            provider_recovery=provider_recovery,
        )
        return permission, waiting, provider_recovery

    def activity_transitions(
        self, event_id: str, after_sequence: int | None = None
    ) -> dict[str, object]:
        with self._activity_reader_lock:
            transitions = self._repository.field_effect_activity_transitions(
                event_id, after_sequence
            )
        if len(transitions) > 21:
            raise GuardedApplicationError("activity")
        return {"events": list(transitions[:20]), "has_more": len(transitions) > 20}

    def _capability_readiness(
        self,
        libraries: tuple[str, ...],
        *,
        force: bool,
    ) -> list[dict[str, object]]:
        affected_review_case_ids: set[str] = set()
        try:
            return self._collect_capability_readiness(
                libraries,
                force=force,
                affected_review_case_ids=affected_review_case_ids,
            )
        finally:
            self._flush_affected_review_case_ids(affected_review_case_ids)

    def _collect_capability_readiness(
        self,
        libraries: tuple[str, ...],
        *,
        force: bool,
        affected_review_case_ids: set[str],
    ) -> list[dict[str, object]]:
        """Project least-authority readiness before consent can be granted."""
        if self._activity_only:
            # The live field application persists every negative observation as
            # a suspension and clears that suspension only after an allowed
            # observation.  The dedicated reader therefore preserves that
            # state by treating an unsuspended destination as allowed.  It
            # grants no authority: ``enable`` force-probes the live capability
            # again before consent can be committed.
            results: list[dict[str, object]] = []
            for connection, library in self._libraries:
                if library not in libraries:
                    continue
                destinations: tuple[tuple[str, str], ...] | list[dict[str, str]] = (
                    tuple(
                        (
                            destination,
                            self._repository.field_effect_capability_suspension(
                                connection, destination
                            )
                            or "allowed",
                        )
                        for destination in sorted(SUPPORTED_DESTINATIONS)
                    )
                )
                results.append(
                    {
                        "connection": connection,
                        "library": library,
                        "state": (
                            "connection_unavailable"
                            if any(
                                state == "connection_unavailable"
                                for _, state in destinations
                            )
                            else "allowed"
                            if all(state == "allowed" for _, state in destinations)
                            else "partially_allowed"
                            if any(state == "allowed" for _, state in destinations)
                            else "not_ready"
                        ),
                        "destinations": [
                            {"destination": destination, "state": state}
                            for destination, state in destinations
                        ],
                    }
                )
            return results
        now = self._clock()
        representatives: dict[str, str] = {}
        cursor: tuple[int, str] | None = None
        while len(representatives) < len(libraries):
            documents = self._repository.pending_field_effect_decision_documents(
                100, cursor
            )
            if not documents:
                break
            for document in documents:
                decision = self._pending_decision(document)
                if isinstance(decision, tuple):
                    cursor = decision
                    continue
                cursor = (decision.occurred_at, decision.decision_id)
                try:
                    snapshot = self._authority.resolve(decision)
                except (FieldEffectError, GuardedApplicationError, ValueError) as error:
                    # Same rule, higher stakes. A library left without a
                    # representative is reported `not_ready` across every
                    # destination, and that verdict is written to the 30-second
                    # capability cache below, so a fault absorbed here would be
                    # served as a false negative to callers that never met it.
                    # Raising from this loop keeps it out of the cache as well
                    # as out of the response: nothing is written until after.
                    if getattr(error, "code", None) == "persistence":
                        raise
                    continue
                if snapshot.library in libraries:
                    representatives.setdefault(snapshot.library, snapshot.work_id)
        results = []
        for connection, library in self._libraries:
            if library not in libraries:
                continue
            with self._capability_lock:
                cached = self._capability_cache.get(library)
            if not force and cached is not None and now - cached[0] <= 30:
                results.append(
                    {
                        **cached[1],
                        "destinations": [
                            {"destination": destination, "state": state}
                            for destination, state in cast(
                                "tuple[tuple[str, str], ...]", cached[1]["destinations"]
                            )
                        ],
                    }
                )
                continue
            work_id = representatives.get(library)
            destinations = []
            state = "not_ready"
            if work_id is not None:
                observer = self._capabilities[(connection, library)]
                for destination in sorted(SUPPORTED_DESTINATIONS):
                    observed_at = self._clock()
                    observed = observer.observe(_CapabilityProbe(work_id, destination))  # type: ignore[arg-type]
                    destinations.append(
                        {
                            "destination": destination,
                            "state": observed.category,
                        }
                    )
                    if observed.category == "allowed":
                        prior_suspension = (
                            self._repository.field_effect_capability_suspension(
                                connection, destination
                            )
                        )
                        if not self._activity_only:
                            for reason in (
                                "insufficient_permission",
                                "field_unavailable",
                            ):
                                self._repository.clear_field_effect_capability_suspension(
                                    scope="destination",
                                    connection=connection,
                                    destination=destination,
                                    reason=reason,
                                    observed_at=observed_at,
                                )
                            self._repository.clear_field_effect_capability_suspension(
                                scope="connection",
                                connection=connection,
                                destination="",
                                reason="connection_unavailable",
                                observed_at=observed_at,
                            )
                        remaining = self._repository.field_effect_capability_suspension(
                            connection, destination
                        )
                        if prior_suspension is not None and remaining is None:
                            self.wake()
                        if remaining is not None:
                            destinations[-1]["state"] = remaining
                    elif observed.category == "connection_unavailable":
                        if not self._activity_only:
                            affected_review_case_ids.update(
                                self._repository.suspend_field_effect_capability(
                                    scope="connection",
                                    connection=connection,
                                    destination=destination,
                                    reason=observed.category,
                                    changed_at=observed_at,
                                )
                            )
                        destinations = [
                            {"destination": name, "state": "connection_unavailable"}
                            for name in sorted(SUPPORTED_DESTINATIONS)
                        ]
                        break
                    else:
                        if not self._activity_only:
                            self._repository.clear_field_effect_capability_suspension(
                                scope="connection",
                                connection=connection,
                                destination="",
                                reason="connection_unavailable",
                                observed_at=observed_at,
                            )
                            affected_review_case_ids.update(
                                self._repository.suspend_field_effect_capability(
                                    scope="destination",
                                    connection=connection,
                                    destination=destination,
                                    reason=observed.category,
                                    changed_at=observed_at,
                                )
                            )
                        remaining = self._repository.field_effect_capability_suspension(
                            connection, destination
                        )
                        if remaining is not None:
                            destinations[-1]["state"] = remaining
                if any(
                    value["state"] == "connection_unavailable" for value in destinations
                ):
                    state = "connection_unavailable"
                elif all(value["state"] == "allowed" for value in destinations):
                    state = "allowed"
                elif any(value["state"] == "allowed" for value in destinations):
                    state = "partially_allowed"
                else:
                    state = "not_ready"
            else:
                destinations = [
                    {"destination": destination, "state": "not_ready"}
                    for destination in sorted(SUPPORTED_DESTINATIONS)
                ]
            cached_result = {
                "connection": connection,
                "library": library,
                "state": state,
                "destinations": tuple(
                    (str(value["destination"]), str(value["state"]))
                    for value in destinations
                ),
            }
            with self._capability_lock:
                self._capability_cache[library] = (
                    now,
                    cast("dict[str, object]", cached_result),
                )
            results.append(
                {
                    **cached_result,
                    "destinations": [
                        {"destination": destination, "state": destination_state}
                        for destination, destination_state in cached_result[
                            "destinations"
                        ]
                    ],
                }
            )
        return results

    def _run(self) -> None:
        self._admission.wait()
        with (
            nullcontext(not self._stop.is_set())
            if self._operation_admission is None
            else self._operation_admission.workers("writes", self, self._stop.is_set)
        ) as admitted:
            if admitted:
                self._work()

    def _work(self) -> None:
        with (
            nullcontext()
            if self._operation_admission is None
            else self._operation_admission.classify("background")
        ):
            # A pass that fails can leave a write claimed or sent with its
            # outcome unrecorded. The next pass first settles such writes by
            # the restart rules (`_recover_interrupted`): a claimed one is
            # handed back unsent, a sent one is read back, never sent again.
            recovery_owed = False
            if self._dormant_start:
                self._dormant_start = False
                try:
                    self._recover_startup()
                except AdmissionClosedError:
                    return
                except ExceptionGroup as group:
                    if group.subgroup(AdmissionClosedError) is not None:
                        return
                    self._set_last_failure("unavailable")
                    recovery_owed = True
                except Exception as error:
                    self._set_last_failure(getattr(error, "code", "unavailable"))
                    recovery_owed = True
            reported: str | None = None
            while not self._stop.is_set():
                self._wake.wait(self._polling_seconds)
                self._wake.clear()
                self._pass_progressed = False
                # A recovery that fails still lets the pass run: one write it
                # cannot settle must not hold back every other (#2623).
                recovery_failure: Exception | None = None
                if recovery_owed:
                    try:
                        self._recover_interrupted()
                        recovery_owed = False
                    except AdmissionClosedError:
                        return
                    except Exception as error:
                        recovery_failure = error
                try:
                    self._run_until_idle()
                    if recovery_failure is not None:
                        raise recovery_failure
                except AdmissionClosedError:
                    # The database is closing for good; nothing later can pass.
                    return
                except (FieldEffectError, GuardedApplicationError, ValueError) as error:
                    self._set_last_failure(getattr(error, "code", "unavailable"))
                    recovery_owed = True
                    # A store failure wraps the database error that caused
                    # it, which is as unexpected as a raw one (#2711).
                    unexpected = _unexpected(error)
                    if unexpected is not None and unexpected != reported:
                        reported = unexpected
                        _pass_failed_event(reported, error)
                    self._count_pass(unexpected is not None)
                except Exception as error:
                    # Anything else, a busy or failing database included, is
                    # this pass's failure, not the worker's end: the next pass
                    # tries again (#2623). It is logged once until a pass
                    # completes or the failure changes.
                    self._set_last_failure("unavailable")
                    recovery_owed = True
                    if type(error).__name__ != reported:
                        reported = type(error).__name__
                        _pass_failed_event(reported, error)
                    self._count_pass(_unexpected(error) is not None)
                else:
                    reported = None
                    self._count_pass(False, completed=True)
                    # A completed poll recovers a transient worker/storage fault,
                    # not a rejected decision still pending behind the cursor.
                    self._set_last_failure(
                        self._failed_decision[1] if self._failed_decision else None
                    )

    def _recover_interrupted(self) -> None:
        """Settle every write a failed pass left claimed or sent.

        These are the restart rules (`_recover_startup`), for those two states
        only: a claimed write returns to ``retryable`` unsent, and a sent one,
        whose outcome was not recorded, is read back rather than sent again. A
        write being read back is the ordinary pass's work and is left to it.
        ``apply`` rereads each write under the slot, so one a foreground
        request finished meanwhile is left as it ended; one it handed back as
        ``retryable`` goes through every guard and a fresh claim, as the
        scheduler would take it. A failure leaves the recovery owed.
        """
        failures: list[Exception] = []
        if self._drain_recovery(
            lambda limit: self._repository.pending_field_effect_plan_ids(
                limit, served=frozenset(self._applications), interrupted=True
            ),
            self.apply,
            failures,
        ):
            # A write this settled is progress, as one the pass applies is,
            # even if another write's recovery fails after it.
            self._pass_progressed = True
        for failure in failures:
            if isinstance(failure, AdmissionClosedError):
                raise failure
        if failures:
            raise GuardedApplicationError("recovery") from failures[0]

    def _run_until_idle(self) -> None:
        with (
            nullcontext()
            if self._operation_admission is None
            else self._operation_admission.classify("background")
        ):
            next(iter(self._applications.values())).run_pending_cleanups(limit=100)
            # A revive refused for its pending cleanup is planned again once
            # that cleanup completes; starting over drops every member, and
            # one still refused rejoins (#1415).
            with self._schedule_lock:
                awaiting = tuple(self._revives_awaiting_cleanup)
            if any(
                not self._repository.field_effect_cleanup_pending(plan_id)
                for plan_id in awaiting
            ):
                self._restart_schedule("cleanup")
            # A read-back that failed mid-run leaves a queued targeted read that
            # no cycle selects; resolve one page of them per pass rather than
            # wait for a restart (#1382). One page, not the restart drain: a
            # third value queues a re-evaluation for the same plan, which the
            # next pass takes. A failure is reported after the cycle runs.
            failures: list[Exception] = []
            if not self._stop.is_set():
                for plan_id in self._served(
                    self._repository.pending_field_effect_action_plan_ids
                )(100):
                    try:
                        self.reconcile(plan_id)
                    except Exception as error:
                        failures.append(error)
                    else:
                        self._pass_progressed = True
            if not self._stop.is_set():
                self._lift_expired_holds()
            if not self._stop.is_set():
                self._ask_refused_fields()
            if not self._stop.is_set():
                self._revive_due_retries()
            if not self._stop.is_set():
                self._observe_waiting_connections()
            while not self._stop.is_set() and self.run_cycle():
                pass
            if failures:
                raise GuardedApplicationError("recovery") from failures[0]

    def _complete_owner_field_resumes(self) -> None:
        if self._scan_progress is None:
            return
        pending = self._repository.pending_owner_field_resumes(100, self._resume_cursor)
        for row in pending:
            if (
                type(row) is not tuple
                or len(row) != 7
                or any(type(value) is not str for value in row[:6])
                or type(row[6]) is not int
            ):
                raise GuardedApplicationError("persistence")
            resume = _PendingResume(
                (row[0], row[1], row[2]), row[3], row[4], row[5], row[6]
            )
            if resume.item[:2] not in self._applications:
                continue
            try:
                progress = self._scan_progress(*resume.item[:2])
            except Exception as error:
                # Same injected, untyped seam as the Resume request. A progress
                # reading that did not arrive proves nothing about the scan,
                # so it must raise rather than let the open Resume complete
                # against an unobserved state.
                raise GuardedApplicationError("scan") from error
            if (
                getattr(progress, "scan_id", None) != resume.scan_id
                or getattr(progress, "state", None) != "completed"
                or getattr(progress, "rescan_requested", None) is not False
                or type(getattr(progress, "updated_at", None)) is not int
                or cast(_ScanProgress, progress).updated_at < resume.requested_at
            ):
                continue
            if self._repository.complete_owner_field_resume(
                *resume.item,
                resume.destination,
                resume.request_id,
                self._clock(),
            ):
                self._restart_schedule("resume")
        self._resume_cursor = (
            (pending[-1][6], pending[-1][4]) if len(pending) == 100 else None
        )

    def _application(self, operation: FieldEffectOperation) -> GuardedFieldApplication:
        application = self._applications.get(
            (operation.plan.connection, operation.plan.library)
        )
        if application is None:
            raise GuardedApplicationError("configuration")
        return application

    @staticmethod
    def _decision(
        document: str,
    ) -> (
        HumanDecision
        | AutomaticDecision
        | CoverAutomaticDecision
        | AuthoredDescriptionDecision
    ):
        raw = json.loads(document)
        if type(raw) is not dict:
            raise FieldEffectError("authority_binding")
        if raw.get("schema_version") == "authored-description-decision-v1":
            return AuthoredDescriptionDecision.from_json(document)
        if raw.get("schema_version") == HUMAN_DECISION_SCHEMA:
            return HumanDecision.from_json(document)
        if raw.get("schema_version") == "automatic-decision-v1":
            return AutomaticDecision.from_json(document)
        if raw.get("schema_version") == COVER_AUTOMATIC_DECISION_SCHEMA:
            return parse_automatic_authority(document)
        raise FieldEffectError("authority_binding")

    @classmethod
    def _pending_decision(
        cls,
        document: str,
    ) -> (
        HumanDecision
        | AutomaticDecision
        | CoverAutomaticDecision
        | AuthoredDescriptionDecision
        | tuple[int, str]
    ):
        """Read one pending document, or the key of one an earlier version
        qualified.

        An automatic field decision whose qualification manifest is no longer
        current cannot be built, so it never authorizes a write. It stays
        pending, and Activity counts it apart from what awaits permission
        (#1261). The lane steps over it by its (occurred_at, decision_id)
        key, as it steps over a decision that cannot bind, rather than stop
        every decision behind it. It names no failure: after an upgrade it is
        an expected state, not a fault. Any other unreadable document raises.
        Callers tell the key apart with ``isinstance(value, tuple)``: no
        decision type is a tuple, and the check narrows the union.
        """
        try:
            return cls._decision(document)
        except AutomaticDecisionError:
            raw = json.loads(document)
            if (
                type(raw) is not dict
                or raw.get("schema_version") != "automatic-decision-v1"
            ):
                raise
            # The history read keeps every check but manifest currency, so a
            # document that is damaged in any other way still raises here and
            # its key, which callers advance the schedule cursor by, is the
            # validated one: its decision id digests its timestamp.
            history = AutomaticDecision.from_history_json(document)
            if qualification_manifest_is_current(
                history.policy_category,
                history.policy_option,
                history.qualification_manifest_sha256,
            ):
                raise
            return history.occurred_at, history.decision_id
