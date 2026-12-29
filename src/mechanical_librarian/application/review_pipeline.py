from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from typing import Protocol, TypeVar

from mechanical_librarian.application.catalogue import (
    CatalogueEntry,
    TargetConnectionError,
)
from mechanical_librarian.application.failure_diagnostics import sqlite_error_code
from mechanical_librarian.application.metadata_report import (
    CredentialError,
    DatabaseBusyError,
)
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.application.operations import (
    Incident,
    StageTimer,
    preparation_restart_incident,
)
from mechanical_librarian.domain.audio_inspection import AudioInspectionOutcome
from mechanical_librarian.domain.epub_inspection import EpubInspectionOutcome
from mechanical_librarian.domain.kindle_inspection import KindleInspectionOutcome
from mechanical_librarian.domain.metadata_report import ProviderStatus
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger

__all__ = [
    "DISCOVERY_FAILURE_CODES",
    "PipelineAction",
    "PipelineProgress",
    "ReviewPipelineClaimContention",
    "ReviewPipelineContention",
    "ReviewPipelineDraining",
    "ReviewSuccessorAwaitingDiscovery",
    "ReviewSuccessorAwaitingTarget",
    "ReviewSuccessorHeld",
    "ReviewPipelineError",
    "ReviewPipelineGuardContention",
    "ReviewPipelineReadContention",
    "ReviewPipelineScanRequestContention",
    "ReviewPipelineSettlementContention",
    "ReviewPipelineStartContention",
    "ReviewPipelineRepository",
    "ReviewPreparationPipeline",
    "ReviewPreparationSupervisor",
    "TargetConnectionCondition",
    "audio_inspection_failure_code",
    "preparation_failure_reference",
    "inspection_failure_code",
    "kindle_inspection_failure_code",
]


_STAGES = (
    "discovery",
    "extraction",
    "provider",
    "proposal",
    "admission",
    "projection",
)

_COOPERATIVE_ACTION_DWELL_SECONDS = 0.01
# How long a recovery successor waits, and how often it looks, while the other
# preparation lane settles the staged work it claimed first (#2301). Past the
# wait the retry is not complete. The recovery member's lease is renewed every
# few seconds while it waits, well inside the store's lease.
_SUCCESSOR_HANDOVER_SECONDS = 300.0
_SUCCESSOR_HANDOVER_DWELL_SECONDS = 0.25
_SUCCESSOR_HANDOVER_HEARTBEAT_SECONDS = 5.0

# Seconds from an unavailable connection's last change to its next automatic
# check, by how many automatic checks this process has made; the last repeats
# (#2186).
_CONNECTION_CHECK_DELAYS = (60, 300, 900, 3600)

# Seconds from a library's scan that ended with failures to its next automatic
# scan, by how many automatic scans this process has made since; the last
# repeats, and the polling interval is the least (#2198).
_SCAN_RETRY_DELAYS = (3600, 7200, 14400, 28800, 57600, 86400)
# While books are waiting, how long lane 1 prepares before it runs its
# background work, such as a due taste profile build, again (#2979).
_BACKGROUND_WORK_SECONDS = 10.0

# Why a whole library's discovery stopped (#2013). The scans table's CHECK
# repeats this list and a read-back test holds the two equal.
DISCOVERY_FAILURE_CODES = (
    "library_unavailable",
    "library_too_large",
    "response_too_large",
    "response_unreadable",
    "catalogue_unavailable",
    "persistence",
    "unknown",
)
_UNREAD_EVENT_CODES = ("changed", "no_media", "oversized", "unreadable")


_ForegroundResult = TypeVar("_ForegroundResult")


def _unconfigured_connection_check(_connection: str) -> None:
    # Direct pipeline construction remains a pure test/application seam. The
    # composed product always supplies the adapter-owned probe.
    return None


class ReviewPipelineError(RuntimeError):
    """A fixed, value-free review-preparation failure."""

    def __init__(self, code: str, *, root: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.root = root


class ReviewPipelineContention(ReviewPipelineError):
    """A step met a database another connection held, and changed nothing.

    Raised only for a plain busy result once what the step began is proven
    rolled back and released, so the step can be tried again as it was. A
    failure that leaves any doubt about what is stored is never one (#2963).
    """

    def __init__(self) -> None:
        super().__init__("contention")


class ReviewPipelineClaimContention(ReviewPipelineContention):
    """A claim lost the database writer lock to a reader and retained nothing.

    A repository raises this only once the claim's transaction has rolled back
    and released its scope, so no work was claimed and nothing is owned. The lane
    retries on its next ordinary wake instead of latching for recovery (#1216).
    """


class ReviewPipelineSettlementContention(ReviewPipelineContention):
    """Recording what a claimed action did met a held database (#2963).

    The durable claim and its attempt are exactly as they were, so the lane
    keeps the claim and records the same outcome again once it can.
    """


class ReviewPipelineReadContention(ReviewPipelineContention):
    """Opening the database, or a read of it, met a held database (#2963)."""


class ReviewPipelineGuardContention(ReviewPipelineContention):
    """A claimed action's connection guard lost the writer lock and changed nothing.

    A repository raises this only once the guard's transaction has rolled back
    and released its scope, so the durable claim and its attempt are exactly as
    they were. The lane retries the guard while keeping that claim instead of
    settling the item as an unknown failure (#1547).
    """


class ReviewPipelineScanRequestContention(ReviewPipelineContention):
    """A scan request lost the database writer lock and changed nothing.

    A repository raises this only once the request's transaction has rolled
    back and released its scope, so the stored scans are exactly as they were.
    The scheduler asks again on its next pass instead of latching for
    recovery (#2463); any other caller sees an ordinary refused request.
    """


class ReviewSuccessorHeld(ReviewPipelineError):
    """A staged successor cannot run yet, though nothing about it failed.

    This lane holds no claim, and the staged work stays where it is, so the
    recovery member is held rather than settled (#2301).
    """


class ReviewPipelineDraining(ReviewSuccessorHeld):
    """The pipeline stopped admitting claims before a staged successor finished.

    The staged work stays queued at the stage it reached, or still with the
    other lane, until claims are admitted again or the next process starts.
    """

    def __init__(self) -> None:
        super().__init__("draining")


class ReviewSuccessorAwaitingDiscovery(ReviewSuccessorHeld):
    """A staged successor joined a scan whose discovery has not finished.

    Work is claimed only under a processing scan, so the successor waits for
    the other lane's discovery to end.
    """

    def __init__(self) -> None:
        super().__init__("discovering")


class ReviewSuccessorAwaitingTarget(ReviewSuccessorHeld):
    """A staged successor's target connection is paused (#2336).

    A paused connection returns claimed work to the stage it reached, so the
    successor waits for that connection to answer again.
    """

    def __init__(self) -> None:
        super().__init__("paused")


class ReviewPipelineStartContention(ReviewPipelineContention):
    """A start step met a held database and changed nothing.

    Recovery's reset, one retried question check, or taking in deferred
    library additions raises this only once its transaction has rolled back
    and released its scope, so what it would have written is exactly as it
    was. The supervisor keeps its start pending and tries the step again
    before any claim instead of latching for recovery (#2466). A scan start
    retries its question checks the same way, keeping its claim (#2963).
    """


def _log_claim_contention() -> None:
    """Record one value-free wait before, during or after a claim; a failing
    sink cannot stop the lane."""
    try:
        sys.stderr.write(
            '{"code":"contention","event":"preparation_claim_contended",'
            '"level":"warning"}\n'
        )
    except Exception:
        pass


def wait_out_contention[T](
    step: Callable[[], T],
    wait: Callable[[], None] = lambda: time.sleep(_COOPERATIVE_ACTION_DWELL_SECONDS),
) -> T:
    """Run one step of a claimed action again after each ``wait``, until no
    other connection holds the database (#2963)."""
    while True:
        try:
            return step()
        except ReviewPipelineContention:
            _log_claim_contention()
            wait()


def _log_scan_request_contention() -> None:
    """Record one value-free scheduled scan request retry; a failing sink cannot stop the lane."""
    try:
        sys.stderr.write(
            '{"code":"contention","event":"preparation_scan_request_contended",'
            '"level":"warning"}\n'
        )
    except Exception:
        pass


def _log_start_contention() -> None:
    """Record one value-free start step retry; a failing sink cannot stop the lane."""
    try:
        sys.stderr.write(
            '{"code":"contention","event":"preparation_start_contended",'
            '"level":"warning"}\n'
        )
    except Exception:
        pass


def _write_event(payload: dict[str, object]) -> None:
    """Write one value-free event line; a failing sink cannot stop the lane."""
    try:
        sys.stderr.write(
            json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        )
    except Exception:
        pass


def _log_stop(incident: Incident, error: BaseException | None) -> None:
    """Record that preparation stopped until a restart, and only why (#2963)."""
    _write_event(
        {
            "attempt": incident.attempt,
            "code": incident.code,
            "event": "preparation_stopped",
            "level": "warning",
            "reference": incident.diagnostic_reference,
            "settlement_code": incident.settlement_code,
            "sqlite_error_code": None if error is None else sqlite_error_code(error),
            "stage": incident.stage,
        }
    )


def _log_discovery_failure(code: str, error: Exception) -> None:
    """Record that one library's discovery stopped, and only why (#2013)."""
    _write_event(
        {
            "code": code if code in DISCOVERY_FAILURE_CODES else "unknown",
            "event": "preparation_discovery_failed",
            "level": "warning",
            "sqlite_error_code": sqlite_error_code(error),
        }
    )


def _log_unread_items(
    action: PipelineAction, entries: tuple[CatalogueEntry, ...]
) -> None:
    """Count one library's items the service could not give usably (#2013)."""
    try:
        counts = dict.fromkeys(_UNREAD_EVENT_CODES, 0)
        for entry in entries:
            if (
                entry.unread in counts
                and entry.connection == action.connection
                and entry.library == action.library
            ):
                counts[entry.unread] += 1
    except Exception:
        return
    if not any(counts.values()):
        return
    _write_event(
        {
            **{code: min(count, 10_000) for code, count in counts.items()},
            "event": "preparation_items_unread",
            "level": "warning",
        }
    )


def preparation_failure_reference(
    action_id: str, stage: str, attempt: int, recovery_attempt: int, code: str
) -> str:
    """Return a durable, value-free terminal preparation reference."""
    if (
        type(action_id) is not str
        or type(stage) is not str
        or type(code) is not str
        or type(attempt) is not int
        or type(recovery_attempt) is not int
    ):
        raise ReviewPipelineError("state")
    material = "\0".join(
        (
            "review-preparation-failure-v1",
            action_id,
            stage,
            str(attempt),
            str(recovery_attempt),
            code,
        )
    )
    return "prep-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _log_storage_failure(
    action: PipelineAction, code: str, store: str, error: BaseException
) -> None:
    """Record one value-free storage failure the stage mapped to a closed code.

    ``store`` is ``catalogue`` or ``reports``; ``code`` is ``transient`` when the
    work is retried later and ``persistence`` when it fails (#2024). A failing
    sink cannot stop the lane.
    """
    try:
        # A transient settlement rewrites the row to attempt 0 and the next
        # recovery attempt, and status derives a terminal reference from that
        # row, so the line names the settled identity rather than the claim.
        settled = (
            (0, action.recovery_attempt + 1)
            if code == "transient"
            else (action.attempt, action.recovery_attempt)
        )
        payload = json.dumps(
            {
                "event": "preparation_storage_failure",
                "level": "warning",
                "code": code,
                "store": store,
                "sqlite_error_code": sqlite_error_code(error),
                "attempt": action.attempt,
                "recovery_attempt": action.recovery_attempt,
                "reference": preparation_failure_reference(
                    action.action_id,
                    action.stage,
                    *settled,
                    code,
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        sys.stderr.write(payload + "\n")
    except Exception:
        pass


def _log_unknown_failure(
    error: Exception, execution_stage: str, owned: PipelineAction
) -> None:
    """Project trusted code identities at a directly testable privacy boundary."""
    try:
        exceptions: list[dict[str, str]] = []
        frames: list[dict[str, str | int]] = []
        seen: set[int] = set()
        inspected = 0
        chain_truncated = False
        frames_truncated = False
        cycle = False
        current: BaseException | None = error
        while current is not None:
            if id(current) in seen:
                cycle = True
                break
            if len(exceptions) == 4:
                chain_truncated = True
                break
            seen.add(id(current))
            identity = {
                "module": type(current).__module__,
                "type": type(current).__name__,
            }
            for key, value in identity.items():
                limit = 128 if key == "module" else 64
                pattern = (
                    r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*"
                    if key == "module"
                    else r"[A-Za-z_][A-Za-z_0-9]*"
                )
                if (
                    type(value) is not str
                    or len(value) > limit
                    or not re.fullmatch(pattern, value)
                ):
                    identity[key] = "unknown"
            exceptions.append(identity)
            trace = current.__traceback__
            while trace is not None:
                if inspected == 64:
                    frames_truncated = True
                    break
                inspected += 1
                module = trace.tb_frame.f_globals.get("__name__")
                if (
                    type(module) is str
                    and len(module) <= 128
                    and re.fullmatch(
                        r"mechanical_librarian(?:\.[A-Za-z_][A-Za-z_0-9]*)*", module
                    )
                ):
                    function = trace.tb_frame.f_code.co_name
                    if len(function) > 64 or not re.fullmatch(
                        r"[A-Za-z_][A-Za-z_0-9]*", function
                    ):
                        function = "unknown"
                    line = trace.tb_lineno
                    if len(frames) == 8:
                        frames.pop(0)
                        frames_truncated = True
                    frames.append(
                        {
                            "module": module,
                            "function": function,
                            "line": line if 0 <= line <= 2_147_483_647 else 0,
                        }
                    )
                trace = trace.tb_next
            current = (
                current.__cause__
                if current.__cause__ is not None
                else None
                if current.__suppress_context__
                else current.__context__
            )
        payload = json.dumps(
            {
                "event": "preparation_unknown_failure",
                "level": "warning",
                "code": "unknown",
                "observation": "before_fail",
                "reference": preparation_failure_reference(
                    owned.action_id,
                    owned.stage,
                    owned.attempt,
                    owned.recovery_attempt,
                    "unknown",
                ),
                "restart_reference": preparation_failure_reference(
                    owned.action_id,
                    owned.stage,
                    owned.attempt,
                    0,
                    "preparation_restart_required",
                ),
                "execution_stage": execution_stage,
                "owned_stage": owned.stage,
                "attempt": owned.attempt,
                "recovery_attempt": owned.recovery_attempt,
                "exceptions": exceptions,
                "frames": frames,
                "chain_truncated": chain_truncated,
                "frames_truncated": frames_truncated,
                "cycle": cycle,
                "sqlite_error_code": sqlite_error_code(error),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        if len((payload + "\n").encode("utf-8")) <= 4096:
            sys.stderr.write(payload + "\n")
    except Exception:
        # Advisory projection and sinks cannot replace settlement or recovery.
        pass


def inspection_failure_code(outcome: EpubInspectionOutcome) -> str:
    if outcome in {
        EpubInspectionOutcome.SUCCESS,
        EpubInspectionOutcome.NO_APPLICABLE_EVIDENCE,
    }:
        return "success"
    if outcome in {
        EpubInspectionOutcome.UNSUPPORTED_FORMAT,
        EpubInspectionOutcome.UNSUPPORTED_VERSION,
        EpubInspectionOutcome.UNSUPPORTED_COMPRESSION,
        EpubInspectionOutcome.UNSUPPORTED_MULTIPLE_RENDITIONS,
        EpubInspectionOutcome.ENCRYPTED,
    }:
        return "unsupported_media"
    if outcome in {
        EpubInspectionOutcome.INTEGRITY_FAILURE,
        EpubInspectionOutcome.UNSTABLE_SOURCE,
        EpubInspectionOutcome.UNAVAILABLE_SOURCE,
    }:
        return "unreadable_media"
    if outcome in {
        EpubInspectionOutcome.INVALID_REFERENCE,
        EpubInspectionOutcome.MALFORMED,
        EpubInspectionOutcome.RESOURCE_LIMIT,
        EpubInspectionOutcome.CANCELLATION,
    }:
        return "parser_refused"
    if outcome in {
        EpubInspectionOutcome.INVALID_INVOCATION,
        EpubInspectionOutcome.INVALID_CONFIGURATION,
        EpubInspectionOutcome.CHILD_FAILURE,
        EpubInspectionOutcome.INTERNAL_FAILURE,
        # A busy machine runs out of time on a file it reads another day, so
        # replacing the file is not the remedy (#2573).
        EpubInspectionOutcome.TIMEOUT,
    }:
        return "internal_failure"
    raise ReviewPipelineError("state")


def kindle_inspection_failure_code(outcome: KindleInspectionOutcome) -> str:
    """Name a Kindle header outcome in the EPUB's owner-facing vocabulary (#751)."""
    if outcome is KindleInspectionOutcome.SUCCESS:
        return "success"
    if outcome in {
        KindleInspectionOutcome.UNSTABLE_SOURCE,
        KindleInspectionOutcome.UNAVAILABLE_SOURCE,
    }:
        return "unreadable_media"
    if outcome in {
        KindleInspectionOutcome.MALFORMED,
        KindleInspectionOutcome.RESOURCE_LIMIT,
        KindleInspectionOutcome.TIMEOUT,
        KindleInspectionOutcome.CANCELLATION,
    }:
        return "parser_refused"
    if outcome in {
        KindleInspectionOutcome.CHILD_FAILURE,
        KindleInspectionOutcome.INTERNAL_FAILURE,
    }:
        return "internal_failure"
    raise ReviewPipelineError("state")


def audio_inspection_failure_code(outcome: AudioInspectionOutcome) -> str:
    """Name an audiobook inspection outcome in the owner-facing vocabulary.

    Every member of the outcome vocabulary is answered here.  A missing probe
    binary is a deployment fault rather than anything an owner configured, so
    it lands with the other internal failures instead of borrowing the
    provider-configuration meaning.
    """
    if outcome in {
        AudioInspectionOutcome.SUCCESS,
        AudioInspectionOutcome.NO_APPLICABLE_EVIDENCE,
    }:
        return "success"
    if outcome is AudioInspectionOutcome.UNSUPPORTED_FORMAT:
        return "unsupported_media"
    if outcome is AudioInspectionOutcome.UNAVAILABLE_SOURCE:
        return "unreadable_media"
    if outcome is AudioInspectionOutcome.MULTI_FILE_BUDGET_EXCEEDED:
        return "multi_file_budget_exceeded"
    if outcome is AudioInspectionOutcome.MULTI_FILE_TIME_EXCEEDED:
        return "multi_file_time_exceeded"
    if outcome in {
        AudioInspectionOutcome.MALFORMED,
        AudioInspectionOutcome.PROBE_FAILURE,
        AudioInspectionOutcome.RESOURCE_LIMIT,
        AudioInspectionOutcome.CANCELLATION,
    }:
        return "parser_refused"
    if outcome in {
        AudioInspectionOutcome.INVALID_CONFIGURATION,
        AudioInspectionOutcome.CHILD_FAILURE,
        AudioInspectionOutcome.INTERNAL_FAILURE,
        # As for an EPUB: the machine, not the file (#2573).
        AudioInspectionOutcome.TIMEOUT,
    }:
        return "internal_failure"
    raise ReviewPipelineError("state")


@dataclass(frozen=True, slots=True)
class PipelineProgress:
    scan_id: str
    connection: str
    library: str
    state: str
    checked: int
    total: int
    ready: int
    blocked: int
    recorded: int
    not_matched: int
    rescan_requested: bool
    updated_at: int = 0
    stages: tuple[tuple[str, int], ...] = ()
    """How many works stand at each preparation stage, in owner order.

    `checked` partitions into `ready`, `recorded`, `not_matched` and
    `blocked`: a case to decide, evidence recorded with nothing to decide, a
    work no provider matched, or a work that could not finish. `recorded` is
    what a completed preparation with no case is, whether its proposals asked
    nothing or no work identity was admitted at all (#966), unless its current
    package is one no provider matched, which is `not_matched` (#1407).

    `checked`, `ready` and `blocked` answer "how far through", which is what a
    progress bar needs and all an owner had. They cannot answer "what is it
    doing", which is what an owner watching a library prepare for days actually
    asks, and answering it is #641's first acceptance. The stage names are the
    persisted pipeline's own; the owner-facing wording is chosen at the surface,
    because the two vocabularies change for different reasons.
    """
    run_id: str | None = None
    """The visible preparation run at the read that made this progress.

    Read in the same transaction as the counts, with `in_run` saying whether
    that run enrolled this scan, so a run's current figures summed from the
    progress it enrolled agree exactly with those rows, and a run replaced
    since another read is detectable rather than summed as empty (#1366). A
    single-library read leaves both unset.
    """
    in_run: bool = False
    discovery_failure: str | None = None
    """Why this library's last discovery stopped, while its scan stands
    failed; one of `DISCOVERY_FAILURE_CODES` (#2013)."""
    waiting: int = 0
    """Of `blocked`, the failed works that wait for the owner's Scan now or
    Retry: a refused key or setting, with no automatic retry scheduled
    (#2198). The rest are tried again by themselves (ADR-0114). Only the
    status read sets it."""
    source_added: bool = False
    """Whether a save gave the library a source that no scan was asked to
    look up yet (#1495). Only the status read sets it."""


@dataclass(frozen=True, slots=True)
class TargetConnectionCondition:
    """The value-free durable condition for one configured target connection."""

    connection: str
    code: str
    state: str
    epoch: int
    affected: int
    updated_at: int


@dataclass(frozen=True, slots=True)
class PipelineAction:
    action_id: str
    scan_id: str
    stage: str
    attempt: int
    connection: str
    library: str
    library_id: str
    producer_fingerprint: str
    catalogue_generation: int | None = None
    catalogue_fingerprint: str | None = None
    item_id: str | None = None
    file_identity: str | None = None
    source_revision: int | None = None
    report_id: str | None = None
    proposal_set_id: str | None = None
    review_case_id: str | None = None
    source_fingerprint: str | None = None
    lineage_checkpoint: int | None = None
    policy_generation: int | None = None
    recovery_attempt: int = 0
    # An extraction claimed while the item holds the re-search mark (#1451,
    # ADR-0102): a finished work's scheduled search, or its requeue after a
    # transient failure. It asks every provider live rather than reusing a
    # held answer (#1064).
    research: bool = False
    # Such an extraction claimed once a slot time has passed since the work's
    # previous publication: its period's slot search, never an unmatched
    # audiobook's weekly one (ADR-0102 decision 5), so it looks up a record
    # the search lets go (#1353, ADR-0111).
    research_slot: bool = False
    # Such an extraction the owner started afresh while it waited (a verified
    # write or an owner-link change): it asks live but carries no record
    # (ADR-0111 decision 1).
    refreshed: bool = False

    def __post_init__(self) -> None:
        if (
            self.stage not in _STAGES
            or type(self.research) is not bool
            or type(self.research_slot) is not bool
            or (self.research_slot and not self.research)
            or type(self.refreshed) is not bool
            or type(self.attempt) is not int
            or self.attempt < 1
            or type(self.recovery_attempt) is not int
            or not 0 <= self.recovery_attempt <= 3
            or type(self.producer_fingerprint) is not str
            or len(self.producer_fingerprint) != 64
            or any(
                character not in "0123456789abcdef"
                for character in self.producer_fingerprint
            )
        ):
            raise ReviewPipelineError("state")
        if self.stage != "discovery" and (
            self.item_id is None
            or self.file_identity is None
            or self.source_revision is None
            or type(self.source_revision) is not int
            or self.source_revision < 0
            or self.catalogue_generation is None
            or self.catalogue_fingerprint is None
            or type(self.source_fingerprint) is not str
            or len(self.source_fingerprint) != 64
            or any(value not in "0123456789abcdef" for value in self.source_fingerprint)
        ):
            raise ReviewPipelineError("state")
        if self.lineage_checkpoint is not None and (
            type(self.lineage_checkpoint) is not int or self.lineage_checkpoint < 1
        ):
            raise ReviewPipelineError("state")
        if self.policy_generation is not None and (
            type(self.policy_generation) is not int or self.policy_generation < 1
        ):
            raise ReviewPipelineError("state")


class ReviewPipelineRepository(Protocol):
    def bind_review_pipeline_owner(
        self,
        owner: Callable[[PipelineAction | None], None] | None,
        publication_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> None: ...

    def require_current(self) -> None: ...

    def request_review_scan(
        self,
        connection: str,
        library: str,
        library_id: str,
        producer_fingerprint: str,
        requested_at: int,
        *,
        first_boot: bool = False,
        trigger: PreparationTrigger | None = None,
    ) -> PipelineProgress: ...

    def request_library_addition(
        self,
        connection: str,
        library: str,
        library_id: str,
        producer_fingerprint: str,
        requested_at: int,
    ) -> PipelineProgress | None: ...

    def deferred_library_additions(self) -> tuple[tuple[str, str], ...]: ...

    def review_pipeline_progress(
        self, connection: str, library: str
    ) -> PipelineProgress | None: ...

    def review_pipeline_status(
        self, libraries: tuple[tuple[str, str], ...]
    ) -> tuple[tuple[PipelineProgress | None, ...], bool]: ...

    def recover_review_pipeline(
        self, producers: tuple[tuple[str, str, str, str], ...]
    ) -> None: ...

    def review_pipeline_paused(self) -> bool: ...

    def set_review_pipeline_paused(self, paused: bool, updated_at: int) -> None: ...

    def resume_review_pipeline(
        self,
        libraries: tuple[tuple[str, str, str, str], ...],
        updated_at: int,
    ) -> None: ...

    def drain_library_additions(
        self,
        libraries: tuple[tuple[str, str, str, str], ...],
        updated_at: int,
    ) -> None: ...

    def target_connection_conditions(self) -> tuple[TargetConnectionCondition, ...]: ...
    def guard_target_connection(
        self, action: PipelineAction, checked_at: int
    ) -> bool: ...
    def discovery_requires_qualification(self, action: PipelineAction) -> bool: ...
    def qualify_review_discovery(
        self, action: PipelineAction, qualified_at: int
    ) -> bool: ...
    def defer_for_target_connection(
        self, action: PipelineAction, code: str, updated_at: int
    ) -> None: ...
    def hold_target_connection(
        self, connection: str, code: str, updated_at: int
    ) -> None: ...
    def begin_target_connection_check(
        self,
        connection: str,
        checked_at: int,
        *,
        expected_epoch: int | None = None,
        expected_updated_at: int | None = None,
    ) -> TargetConnectionCondition | None: ...
    def finish_target_connection_check(
        self, connection: str, epoch: int, code: str | None, checked_at: int
    ) -> bool: ...

    def claim_review_pipeline_action(
        self, claimed_at: int
    ) -> PipelineAction | None: ...
    def claim_review_pipeline_work(
        self, work_id: str, claimed_at: int
    ) -> PipelineAction | None: ...
    def provider_retry_work_id(self, report_id: str) -> str: ...
    def provider_retry_complete(self, report_id: str) -> bool: ...
    def provider_retry_awaits_discovery(self, work_id: str) -> bool: ...
    def provider_retry_awaits_target(self, work_id: str) -> bool: ...
    def completed_provider_retry_successor(
        self, source_report_id: str
    ) -> str | None: ...

    def take_review_pipeline_claim(self) -> PipelineAction | None: ...

    def take_extraction_ended(self) -> bool: ...

    def begin_review_pipeline_output(self) -> None: ...

    def rollback_review_pipeline_output(self) -> None: ...

    def reconcile_case_level(self, review_case_id: str, reconciled_at: int) -> str: ...

    def persist_shadow_outcome(
        self,
        review_case_id: str,
        evaluated_at: int,
        *,
        staged_action: PipelineAction | None = None,
    ) -> str: ...

    def complete_review_discovery(
        self,
        action: PipelineAction,
        generation: int,
        fingerprint: str,
        entries: tuple[CatalogueEntry, ...],
        completed_at: int,
        *,
        cover_policy_reference: str | None = None,
        cover_replay_reference: str | None = None,
        cover_ready_reviewer: tuple[int, str] | None = None,
    ) -> None: ...

    def request_cover_comparison(
        self,
        replay_reference: str,
        ready_reviewer: tuple[int, str] | None,
        requested_at: int,
    ) -> int: ...

    def advance_review_pipeline_action(
        self,
        action: PipelineAction,
        output_id: str | None,
        completed_at: int,
        claim_next: bool = False,
        exact_next: bool = False,
    ) -> PipelineAction | None: ...

    def fail_review_pipeline_action(
        self,
        action: PipelineAction,
        code: str,
        retryable: bool,
        completed_at: int,
        failure_root: str | None = None,
    ) -> None: ...

    def close(self) -> None: ...


class ReviewPreparationPipeline:
    """Advance one persisted, exact-current review-preparation action at a time.

    ``ReviewPipelineRepository`` is a protocol with no declared error type, and
    the composition root binds it to a repository this layer never names, so no
    call on it has an enumerable raisable set. Where a repository call site
    below converts at all it follows one shape: re-raise ``ReviewPipelineError``
    untouched, so a code the repository or a stage already chose is never
    overwritten, then convert the remainder to
    ``ReviewPipelineError("persistence")`` with the cause chained. The two
    handlers that do something other than convert -- the connection probe and
    the claimed-action epilogue -- record their own invariant where they stand.

    The shape is now universal. ``check_connection``'s two durable transitions,
    ``hold_connection`` and ``run_recovery_successor`` held the repository open
    under a bare ``try/finally``: they released the handle on every path but
    converted nothing, so the bound repository's own error reached their caller
    untyped. Each now converts like the rest, and the ``finally`` still releases
    the handle. None of the three needed it to keep a lane alive -- the two
    recovery callers run inside a handler that classifies every failure, and the
    check is owner-triggered -- so the conversion is owed to the seam's contract
    rather than to a thread, and no caller's outcome changes: the recovery
    classifier already treated a raw fault and a ``ReviewPipelineError`` alike,
    and the web boundary already answered ``persistence`` for both.
    """

    def __init__(
        self,
        *,
        repository_factory: Callable[[], ReviewPipelineRepository],
        observation_repository_factory: Callable[[], ReviewPipelineRepository]
        | None = None,
        libraries: tuple[tuple[str, str, str, str], ...],
        discover: Callable[[str, str], tuple[int, str, tuple[CatalogueEntry, ...]]],
        extract: Callable[
            [ReviewPipelineRepository, PipelineAction, bool], tuple[str, bool]
        ],
        providers: Callable[
            [ReviewPipelineRepository, str], tuple[ProviderStatus, ...]
        ],
        propose: Callable[[ReviewPipelineRepository, str], str],
        admit: Callable[[ReviewPipelineRepository, str], tuple[str, str | None]],
        project: Callable[[ReviewPipelineRepository, PipelineAction], bool | str],
        before_projection: Callable[
            [ReviewPipelineRepository, PipelineAction], None
        ] = (lambda *_args: None),
        after_advance: Callable[
            [ReviewPipelineRepository, PipelineAction, str | None], None
        ] = lambda *_args: None,
        check_connection: Callable[[str], None] = _unconfigured_connection_check,
        clock: Callable[[], int] = lambda: int(time.time()),
        timing: StageTimer | None = None,
        announce: Callable[[str, str | None], object] = lambda *_args: None,
        first_boot: bool = False,
        admission: OperationAdmission | None = None,
        cover_policy_reference: str | None = None,
        cover_comparison: Callable[
            [ReviewPipelineRepository], tuple[str, tuple[int, str] | None] | None
        ] = lambda _repository: None,
    ) -> None:
        if not libraries or len(libraries) != len(set(libraries)):
            raise ReviewPipelineError("configuration")
        self._operation_admission = admission
        self._repository_factory = repository_factory
        self._observation_repository_factory = (
            repository_factory
            if observation_repository_factory is None
            else observation_repository_factory
        )
        self._libraries = {
            (connection, library): (library_id, producer_fingerprint)
            for connection, library, library_id, producer_fingerprint in libraries
        }
        self._discover = discover
        self._extract = extract
        self._providers = providers
        self._propose = propose
        self._admit = admit
        self._project = project
        self._before_projection = before_projection
        self._after_advance = after_advance
        self._check_connection = check_connection
        # A check whose finish failed to save, by connection: its epoch and
        # observed code, settled again at the next automatic pass (#2186).
        self._unfinished_checks: dict[str, tuple[int, str | None]] = {}
        self._unfinished_lock = threading.Lock()
        # Whether `recover` has committed its reset, so a start tried again
        # after contention does not reset twice (#2466).
        self._recovery_reset = False
        self._clock = clock
        self._announce = announce
        self._timing = timing or StageTimer(None)
        self._first_boot = first_boot
        self._cover_policy_reference = cover_policy_reference
        # The live cover replay reference and the ready reviewer's access
        # revision, read at each discovery (#2289); None leaves the policy
        # test alone.
        self._cover_comparison = cover_comparison
        self._cooperative_wait: Callable[[], None] = lambda: time.sleep(
            _COOPERATIVE_ACTION_DWELL_SECONDS
        )
        self._handover_wait: Callable[[], None] = lambda: time.sleep(
            _SUCCESSOR_HANDOVER_DWELL_SECONDS
        )
        self._draining = threading.Event()
        self._claim_lock = threading.Lock()
        self._observation_lock = threading.RLock()
        self._observation_repository: ReviewPipelineRepository | None = None
        self._owners_lock = threading.Lock()
        self._owners: dict[int, PipelineAction] = {}
        # When the batch this thread runs claims no further stage (`run_next`).
        self._batch = threading.local()
        self._recovery_incidents: dict[int, Incident] = {}
        self._recovery_stop = threading.Event()

    @property
    def recovery_required(self) -> bool:
        return self._recovery_stop.is_set()

    @property
    def draining(self) -> bool:
        return self._draining.is_set()

    @property
    def recovery_incidents(self) -> tuple[Incident, ...]:
        with self._owners_lock:
            return tuple(self._recovery_incidents.values())

    @property
    def owned_claims(self) -> tuple[PipelineAction, ...]:
        """Exact active or unsettled claims, retained through a shutdown timeout."""
        with self._owners_lock:
            return tuple(self._owners.values())

    def _own(self, action: PipelineAction | None) -> None:
        with self._owners_lock:
            if action is None:
                self._owners.pop(threading.get_ident(), None)
            else:
                self._owners[threading.get_ident()] = action

    def _owned(self) -> PipelineAction | None:
        with self._owners_lock:
            return self._owners.get(threading.get_ident())

    def _claimed_elsewhere(self, work_id: str) -> bool:
        """Whether another thread of this process holds the work's claim."""
        current = threading.get_ident()
        with self._owners_lock:
            return any(
                owner != current and action.action_id == work_id
                for owner, action in self._owners.items()
            )

    def _owner_requires_recovery(self) -> bool:
        with self._owners_lock:
            return threading.get_ident() in self._recovery_incidents

    def stop_for_recovery(self, code: str, *, settlement_failed: bool = False) -> None:
        """Latch once per owner; only a fresh process may recover durable work."""
        with self._claim_lock:
            self._draining.set()
            self._recovery_stop.set()
        with self._owners_lock:
            owner = threading.get_ident()
            stopped = owner not in self._recovery_incidents
            action = self._owners.get(owner)
            stage = "discovery" if action is None else action.stage
            attempt = 1 if action is None else action.attempt
            reference = preparation_failure_reference(
                "startup" if action is None else action.action_id,
                stage,
                attempt,
                0,
                "preparation_restart_required",
            )
            incident = self._recovery_incidents.setdefault(
                owner,
                preparation_restart_incident(
                    reference,
                    stage,
                    code,
                    attempt,
                    settlement_failed=settlement_failed,
                ),
            )
        if stopped:
            _log_stop(incident, sys.exception())
        try:
            self._announce("preparation", None)
        except Exception:
            # A notification is not the authority for the latched stop.
            pass

    @property
    def libraries(self) -> tuple[tuple[str, str, str], ...]:
        return tuple(
            (connection, library, values[0])
            for (connection, library), values in sorted(self._libraries.items())
        )

    def attach_updates(self, announce: Callable[[str, str | None], object]) -> None:
        """Bind the invalidation channel this pipeline announces stages on."""
        self._announce = announce

    def _open_repository(self) -> ReviewPipelineRepository:
        try:
            return self._repository_factory()
        except ReviewPipelineError:
            raise
        except DatabaseBusyError as error:
            raise ReviewPipelineReadContention() from error
        except Exception as error:
            raise ReviewPipelineError("persistence") from error

    def _with_foreground_repository(
        self, call: Callable[[ReviewPipelineRepository], _ForegroundResult]
    ) -> _ForegroundResult:
        """Serialize one foreground snapshot or control on the lifecycle handle."""
        with self._observation_lock:
            repository = self._observation_repository
            if repository is not None:
                try:
                    repository.require_current()
                    return call(repository)
                except ReviewPipelineError:
                    raise
                except Exception as error:
                    raise ReviewPipelineError("persistence") from error
            repository = self._open_repository()
            try:
                try:
                    return call(repository)
                except ReviewPipelineError:
                    raise
                except Exception as error:
                    raise ReviewPipelineError("persistence") from error
            finally:
                repository.close()

    def request(
        self,
        connection: str,
        library: str,
        *,
        trigger: PreparationTrigger | None = None,
    ) -> PipelineProgress:
        if self.recovery_required:
            raise ReviewPipelineError("preparation_restart_required")
        selected = self._libraries.get((connection, library))
        if selected is None:
            raise ReviewPipelineError("library")
        library_id, producer_fingerprint = selected

        def request(repository: ReviewPipelineRepository) -> PipelineProgress:
            arguments = (
                connection,
                library,
                library_id,
                producer_fingerprint,
                self._clock(),
            )
            if self._first_boot:
                return repository.request_review_scan(
                    *arguments,
                    first_boot=True,
                    trigger=trigger or PreparationTrigger.INITIAL_SETUP,
                )
            if trigger is None:
                return repository.request_review_scan(*arguments)
            return repository.request_review_scan(*arguments, trigger=trigger)

        progress = self._with_foreground_repository(request)
        self._announce("preparation", None)
        return progress

    def request_cover_comparison(
        self, replay_reference: str, ready_reviewer: tuple[int, str] | None
    ) -> int:
        """Queue each current cover due to be compared again after a reviewer
        save (#2289); returns how many."""
        if self.recovery_required:
            raise ReviewPipelineError("preparation_restart_required")
        queued = self._with_foreground_repository(
            lambda repository: repository.request_cover_comparison(
                replay_reference, ready_reviewer, self._clock()
            )
        )
        self._announce("preparation", None)
        return queued

    def request_library_addition(
        self, connection: str, library: str
    ) -> PipelineProgress | None:
        if self.recovery_required:
            raise ReviewPipelineError("preparation_restart_required")
        selected = self._libraries.get((connection, library))
        if selected is None:
            raise ReviewPipelineError("library")
        library_id, producer_fingerprint = selected
        progress = self._with_foreground_repository(
            lambda repository: repository.request_library_addition(
                connection,
                library,
                library_id,
                producer_fingerprint,
                self._clock(),
            )
        )
        self._announce("preparation", None)
        return progress

    def drain_library_additions(self) -> None:
        libraries = tuple(
            (connection, library, values[0], values[1])
            for (connection, library), values in self._libraries.items()
        )
        self._with_foreground_repository(
            lambda repository: repository.drain_library_additions(
                libraries, self._clock()
            )
        )
        self._announce("preparation", None)

    def deferred_library_additions(self) -> tuple[tuple[str, str], ...]:
        return self._with_foreground_repository(
            lambda repository: repository.deferred_library_additions()
        )

    def progress(self, connection: str, library: str) -> PipelineProgress | None:
        if (connection, library) not in self._libraries:
            raise ReviewPipelineError("library")
        return self._with_foreground_repository(
            lambda repository: repository.review_pipeline_progress(connection, library)
        )

    def status(self) -> tuple[tuple[PipelineProgress | None, ...], bool]:
        libraries = tuple(sorted(self._libraries))
        return self._with_foreground_repository(
            lambda repository: repository.review_pipeline_status(libraries)
        )

    def recover(self) -> None:
        if self.recovery_required:
            raise ReviewPipelineError("preparation_restart_required")
        repository = self._open_repository()
        try:
            try:
                if not self._recovery_reset:
                    repository.recover_review_pipeline(
                        tuple(
                            (connection, library, values[0], values[1])
                            for (connection, library), values in sorted(
                                self._libraries.items()
                            )
                        )
                    )
                    # A start tried again after contention resets only once:
                    # nothing has claimed since, and each question check
                    # below is its own transaction (#2466).
                    self._recovery_reset = True
                # A refused or never-run question check is retried at startup
                # and dormant start, once recovery has reset the pipeline
                # (ADR-0108).
                self._retry_question_checks(repository, None)
                # The skip holds only within one start: the next recovery,
                # such as a supervisor started again, resets afresh.
                self._recovery_reset = False
            except ReviewPipelineError:
                raise
            except Exception as error:
                raise ReviewPipelineError("persistence") from error
        finally:
            repository.close()

    def _retry_question_checks(
        self,
        repository: ReviewPipelineRepository,
        library: tuple[str, str] | None,
    ) -> None:
        """Retry the checks still owed and announce each case one settled: to
        the writer, which may have walked already and reads each case a
        "library" notice names, and to the pages that show it (#2246). A
        released plain busy check is contention (#2466, #2963)."""

        def settled(review_case_id: str, asked_again: bool) -> None:
            self._announce("library", review_case_id)
            self._announce("case", review_case_id)
            if asked_again:
                self._announce("activity", None)

        retry = getattr(repository, "retry_question_checks", None)
        if retry is not None:
            retry(library, self._clock(), settled=settled, busy_contends=True)

    def paused(self) -> bool:
        repository = self._open_repository()
        try:
            try:
                return repository.review_pipeline_paused()
            except ReviewPipelineError:
                raise
            except Exception as error:
                raise ReviewPipelineError("persistence") from error
        finally:
            repository.close()

    def set_paused(self, paused: bool) -> None:
        if self.recovery_required:
            raise ReviewPipelineError("preparation_restart_required")
        repository = self._open_repository()
        try:
            try:
                if paused:
                    repository.set_review_pipeline_paused(True, self._clock())
                else:
                    repository.resume_review_pipeline(
                        tuple(
                            (connection, library, values[0], values[1])
                            for (connection, library), values in self._libraries.items()
                        ),
                        self._clock(),
                    )
            except ReviewPipelineError:
                raise
            except Exception as error:
                raise ReviewPipelineError("persistence") from error
        finally:
            repository.close()
        self._announce("preparation", None)

    def connection_conditions(self) -> tuple[TargetConnectionCondition, ...]:
        return self._with_foreground_repository(
            lambda repository: repository.target_connection_conditions()
        )

    def open_observation(self) -> None:
        """Validate the foreground preparation reader before workers start."""
        with self._observation_lock:
            if self._observation_repository is None:
                try:
                    self._observation_repository = (
                        self._observation_repository_factory()
                    )
                except ReviewPipelineError:
                    raise
                except DatabaseBusyError as error:
                    raise ReviewPipelineReadContention() from error
                except Exception as error:
                    raise ReviewPipelineError("persistence") from error

    def close_observation(self) -> None:
        """Release the foreground reader after the preparation lanes stop."""
        with self._observation_lock:
            if self._observation_repository is not None:
                self._observation_repository.close()
                self._observation_repository = None

    def check_connection(
        self,
        connection: str,
        *,
        expected_epoch: int | None = None,
        expected_updated_at: int | None = None,
        finished: Callable[[str | None], None] | None = None,
    ) -> bool:
        """One epoch-bound connection check, the owner's or an automatic one.

        A duplicate click while checking is intentionally a no-op.  A stale
        checker cannot clear a later failure because finish compares its epoch.
        ``expected_epoch`` and ``expected_updated_at`` bind an automatic check
        to the condition it chose; ``finished`` hears the outcome once it
        changed the condition (None when it recovered).
        """
        # The durable begin/finish transitions are deliberately separate from
        # the external probe.  Holding a SQLite connection (or the web
        # application's serialization gate) across network I/O would make an
        # owner check globally disruptive.
        automatic = expected_epoch is not None
        if automatic and self._draining.is_set():
            return False
        try:
            condition, released = self._released(
                lambda repository: repository.begin_target_connection_check(
                    connection,
                    self._clock(),
                    expected_epoch=expected_epoch,
                    expected_updated_at=expected_updated_at,
                )
            )
        except ReviewPipelineError:
            raise
        except Exception as error:
            raise ReviewPipelineError("persistence") from error
        if condition is None:
            if released is not None:
                raise ReviewPipelineError("persistence") from released
            return False
        # A claim whose release failed, or an automatic one a drain overtook,
        # sends nothing and puts the condition back as it was.
        code: str | None = condition.code
        if released is None and not (automatic and self._draining.is_set()):
            try:
                self._check_connection(connection)
                code = None
            except TargetConnectionError as error:
                code = error.code
            except Exception:
                # A probe that did not produce a closed successful observation
                # must never strand this connection in checking.
                code = "unavailable"
        saved, finish_released = self._finish_connection_check(
            connection, condition.epoch, code
        )
        if saved is None:
            # Kept for the next automatic pass, so a lost save never leaves
            # the connection checking until a restart. A later claim's outcome
            # is the only one that can still apply, so an older one never
            # replaces it.
            with self._unfinished_lock:
                pending = self._unfinished_checks.get(connection)
                if pending is None or pending[0] < condition.epoch:
                    self._unfinished_checks[connection] = (condition.epoch, code)
            raise ReviewPipelineError("persistence")
        if saved and finished is not None:
            finished(code)
        self._announce("preparation", None)
        if released is not None or finish_released is not None:
            raise ReviewPipelineError("persistence") from (released or finish_released)
        return True

    def _released[T](
        self, call: Callable[[ReviewPipelineRepository], T]
    ) -> tuple[T, Exception | None]:
        """One repository call, its result kept apart from a failed release.

        A call that committed stays committed when the release after it fails,
        so the caller still acts on what it did.
        """
        repository = self._open_repository()
        try:
            result = call(repository)
        except BaseException:
            with suppress(Exception):
                repository.close()
            raise
        try:
            repository.close()
        except Exception as error:
            return result, error
        return result, None

    def _finish_connection_check(
        self, connection: str, epoch: int, code: str | None
    ) -> tuple[bool | None, Exception | None]:
        """Save a check's outcome: whether it changed the condition (None if
        unsaved), and a failed release after the save."""
        try:
            return self._released(
                lambda repository: repository.finish_target_connection_check(
                    connection, epoch, code, self._clock()
                )
            )
        except Exception:
            return None, None

    def settle_unfinished_checks(
        self, finished: Callable[[str, str | None], None]
    ) -> None:
        """Save again each check outcome whose first save failed.

        The finish is bound to the check's epoch and to `checking`, so one a
        restart or a later check already moved on changes nothing.
        """
        with self._unfinished_lock:
            pending = tuple(self._unfinished_checks.items())
        for connection, (epoch, code) in pending:
            # A failed release after the save still leaves the save made.
            saved, _ = self._finish_connection_check(connection, epoch, code)
            if saved is None:
                continue
            with self._unfinished_lock:
                if self._unfinished_checks.get(connection) == (epoch, code):
                    del self._unfinished_checks[connection]
            if saved:
                # A restart or a later check that moved on keeps its own count.
                finished(connection, code)
                self._announce("preparation", None)

    def hold_connection(self, connection: str, code: str) -> None:
        """Record a retry-successor target observation as a connection hold."""
        repository = self._open_repository()
        try:
            repository.hold_target_connection(connection, code, self._clock())
        except ReviewPipelineError:
            raise
        except Exception as error:
            raise ReviewPipelineError("persistence") from error
        finally:
            repository.close()
        self._announce("preparation", None)

    def begin_drain(self) -> None:
        """Finish the current claim without admitting another one."""
        with self._claim_lock:
            self._draining.set()

    def begin_start(self) -> None:
        """Reset afresh at this start's recovery: the skip a contended start's
        retry takes belongs to that start alone, even one stopped while still
        pending (#2466)."""
        self._recovery_reset = False

    def resume_claiming(self) -> None:
        with self._claim_lock:
            if not self.recovery_required:
                self._draining.clear()

    @contextmanager
    def _publication_claim_guard(self) -> Iterator[bool]:
        # Publication acquires before its writer. Direct advance may already
        # hold that writer, so both gate acquisitions must be nonblocking.
        acquired = self._claim_lock.acquire(blocking=False)
        try:
            yield acquired and self._may_claim_next()
        finally:
            if acquired:
                self._claim_lock.release()

    def _may_claim_next(self) -> bool:
        """Whether a finished stage's thread may claim the stage after it."""
        until: float | None = getattr(self._batch, "until", None)
        return not self._draining.is_set() and (
            until is None or time.monotonic() < until
        )

    def run_next(
        self, maximum_actions: int = 64, *, until: float | None = None
    ) -> bool:
        """Claim one stage and carry its item on, for at most
        ``maximum_actions`` stages. Past ``until`` on the monotonic clock it
        claims no further stage, and the item waits in the queue (#2979)."""
        if type(maximum_actions) is not int or not 1 <= maximum_actions <= 64:
            raise ReviewPipelineError("configuration")
        if self.recovery_required:
            return False
        with (
            nullcontext()
            if self._operation_admission is None
            else self._operation_admission.classify("background")
        ):
            try:
                repository = self._open_repository()
            except ReviewPipelineContention:
                # Nothing is claimed yet, so the next wake opens it again.
                _log_claim_contention()
                return False
            try:
                repository.bind_review_pipeline_owner(
                    self._own, self._publication_claim_guard
                )
                with self._claim_lock:
                    if self._draining.is_set():
                        return False
                    try:
                        action = repository.claim_review_pipeline_action(self._clock())
                    except ReviewPipelineClaimContention:
                        _log_claim_contention()
                        return False
                    except ReviewPipelineError:
                        raise
                    except Exception as error:
                        raise ReviewPipelineError("persistence") from error
                if action is None:
                    return False
                self._own(action)
                self._batch.until = until
                for index in range(maximum_actions):
                    next_action = self._run_claimed_action(
                        repository,
                        action,
                        claim_next=(
                            index + 1 < maximum_actions and not self._draining.is_set()
                        ),
                    )
                    if next_action is None:
                        return True
                    action = next_action
                return True
            except BaseException:
                if self._owned() is not None:
                    self.stop_for_recovery("persistence")
                raise
            finally:
                self._batch.until = None
                repository.bind_review_pipeline_owner(None)
                repository.close()

    def run_recovery_successor(
        self, report_id: str, heartbeat: Callable[[], None] = lambda: None
    ) -> bool:
        """Complete one staged successor through ordinary F22 stages.

        The other lane keeps preparing meanwhile. It may hold the claim gate
        when a stage here advances, which leaves the next stage queued
        unclaimed, or claim the staged work itself, since the ordinary claim
        takes it in discovery order. Neither is a failure: the work is claimed
        again here, or the other lane is waited for while it settles the work
        (#2301). Raises ``ReviewSuccessorHeld`` when claims stop first, while
        the scan it joined is still being discovered, or while its target
        connection is paused (#2336), so the staged work is left for a later
        attempt.
        """
        if not callable(heartbeat):
            raise ReviewPipelineError("state")
        heartbeat()
        repository = self._open_repository()
        try:
            repository.bind_review_pipeline_owner(
                self._own, self._publication_claim_guard
            )
            work_id = repository.provider_retry_work_id(report_id)
            # provider, proposal, admission and projection each run once; an
            # empty claim is looked at again a few times.
            stages, looks = 4, 4
            handover_ends = time.monotonic() + _SUCCESSOR_HANDOVER_SECONDS
            renewed = time.monotonic()
            while True:
                if self._claimed_elsewhere(work_id):
                    if self._draining.is_set():
                        raise ReviewPipelineDraining()
                    now = time.monotonic()
                    if now >= handover_ends:
                        return False
                    if now - renewed >= _SUCCESSOR_HANDOVER_HEARTBEAT_SECONDS:
                        heartbeat()
                        renewed = now
                    self._handover_wait()
                    continue
                if stages <= 0 or looks <= 0:
                    return False
                with self._claim_lock:
                    if self._draining.is_set():
                        raise ReviewPipelineDraining()
                    action = repository.claim_review_pipeline_work(
                        work_id, self._clock()
                    )
                    self._own(action)
                if action is None:
                    if repository.provider_retry_complete(report_id):
                        return True
                    if repository.provider_retry_awaits_discovery(work_id):
                        # A rescan's discovery runs on the other lane and may
                        # take longer than any wait here.
                        raise ReviewSuccessorAwaitingDiscovery()
                    # Failed, delayed or no longer claimable, or the other
                    # lane let it go after this claim found it running: look
                    # again, a few times.
                    looks -= 1
                    continue
                # The stage graph bounds one claim's chain; the budget bounds
                # how often a stage that failed and was delayed is claimed.
                while action is not None:
                    stages -= 1
                    heartbeat()
                    action = self._run_claimed_action(
                        repository,
                        action,
                        claim_next=False,
                        exact_next=True,
                    )
                    heartbeat()
                if repository.provider_retry_complete(report_id):
                    return True
                if repository.provider_retry_awaits_target(work_id):
                    # The guard put the claim back; the next would go the same
                    # way until the connection answers.
                    raise ReviewSuccessorAwaitingTarget()
        except Exception as error:
            owned = self._owned()
            if owned is not None and not self._owner_requires_recovery():
                self._fail(repository, owned, "persistence", False)
            if isinstance(error, ReviewPipelineError):
                raise
            raise ReviewPipelineError("persistence") from error
        finally:
            repository.bind_review_pipeline_owner(None)
            repository.close()

    def _run_claimed_action(
        self,
        repository: ReviewPipelineRepository,
        action: PipelineAction,
        *,
        claim_next: bool,
        exact_next: bool = False,
    ) -> PipelineAction | None:
        timing = {
            "proposal": ("proposal", "none"),
            "admission": ("policy_evaluation", "none"),
            "projection": ("policy_evaluation", "none"),
        }.get(action.stage)
        if timing is None:
            return self._execute_claimed_action(
                repository,
                action,
                claim_next=claim_next,
                exact_next=exact_next,
            )
        with self._timing.measure(*timing):
            return self._execute_claimed_action(
                repository,
                action,
                claim_next=claim_next,
                exact_next=exact_next,
            )

    def _wait_out_contention[T](self, step: Callable[[], T]) -> T:
        """Run one step of a claimed action, waiting while the database is held.

        A contended step released everything it touched, so it is run again
        for the same durable claim after a cooperative wait, holding no
        admission or connection lock in between, until the other connection
        finishes (#1547, #2963). A draining lane still finishes its current
        claim this way.
        """
        return wait_out_contention(step, self._cooperative_wait)

    def _execute_claimed_action(
        self,
        repository: ReviewPipelineRepository,
        action: PipelineAction,
        *,
        claim_next: bool,
        exact_next: bool = False,
    ) -> PipelineAction | None:
        self._own(action)
        output_transaction = False
        try:
            # A connection can become paused after this worker obtained its
            # durable claim. Re-check before every target-dependent stage so
            # the claim returns to its retained checkpoint without an item
            # failure.
            guard = getattr(repository, "guard_target_connection", None)
            if guard is not None and not self._wait_out_contention(
                lambda: guard(action, self._clock())
            ):
                self._own(None)
                return None
            output_id: str | None = None
            if action.stage == "discovery":
                # And at scan start, for the library the scan reads (ADR-0108).
                self._wait_out_contention(
                    lambda: self._retry_question_checks(
                        repository, (action.connection, action.library)
                    )
                )
                requires_qualification = getattr(
                    repository, "discovery_requires_qualification", None
                )
                if requires_qualification is not None and self._wait_out_contention(
                    lambda: requires_qualification(action)
                ):
                    self._check_connection(action.connection)
                    if not self._wait_out_contention(
                        lambda: repository.qualify_review_discovery(
                            action, self._clock()
                        )
                    ):
                        self._own(None)
                        return None
                generation, fingerprint, entries = self._discover(
                    action.connection, action.library
                )
                self._complete_discovery(
                    repository, action, generation, fingerprint, entries
                )
                _log_unread_items(action, entries)
                return None
            if action.stage == "extraction":
                try:
                    output_id, checkpoint_committed = self._extract(
                        repository, action, claim_next
                    )
                finally:
                    # A work can end with its report: nothing identified it, or
                    # a scheduled search changed nothing. No later stage says
                    # so, so this does, as an admission with no case would,
                    # even when what followed the commit failed (#2349).
                    if repository.take_extraction_ended():
                        self._announce("preparation", None)
                        self._announce("library", None)
                if checkpoint_committed:
                    successor = self._owned()
                    if successor is not None:
                        self._cooperative_wait()
                    return successor
            elif action.stage == "provider":
                if action.report_id is None:
                    raise ReviewPipelineError("state")
                # The report already contains one bounded terminal observation
                # for every dispatched provider lane (an audiobook dispatches
                # only its dispatch set, #1247). Proposal admission, not a
                # sibling technical status, decides whether the complete report
                # can form a coherent package.
                self._providers(repository, action.report_id)
            elif action.stage == "proposal":
                if action.report_id is None:
                    raise ReviewPipelineError("state")
                repository.begin_review_pipeline_output()
                output_transaction = True
                output_id = self._propose(repository, action.report_id)
            elif action.stage == "admission":
                if action.proposal_set_id is None:
                    raise ReviewPipelineError("state")
                repository.begin_review_pipeline_output()
                output_transaction = True
                _, output_id = self._admit(repository, action.proposal_set_id)
            elif action.stage == "projection":
                if action.review_case_id is not None:
                    # Advisory cover review settles before F22's projection
                    # transaction, so a stale or persistence failure cannot
                    # publish a package without the required comparison.
                    self._before_projection(repository, action)
                    repository.begin_review_pipeline_output()
                    output_transaction = True
                    projection = self._project(repository, action)
                    if projection == "stale":
                        raise ReviewPipelineError("stale")
                    if projection is not True and projection != "complete":
                        raise ReviewPipelineError("projection")
            return self._advance(
                repository,
                action,
                output_id,
                claim_next=claim_next,
                exact_next=exact_next,
            )
        except Exception as error:
            if self._owner_requires_recovery():
                raise ReviewPipelineError("persistence") from None
            owned = self._owned()
            if owned is None:
                return None
            code = (
                error.code
                if isinstance(error, ReviewPipelineError)
                else "authentication"
                if isinstance(error, CredentialError)
                else "unknown"
            )
            try:
                if output_transaction and owned == action:
                    repository.rollback_review_pipeline_output()
                if code == "unknown" and not isinstance(error, TargetConnectionError):
                    _log_unknown_failure(error, action.stage, owned)
                if isinstance(error, TargetConnectionError):
                    lost = error.code
                    self._wait_out_contention(
                        lambda: repository.defer_for_target_connection(
                            owned, lost, self._clock()
                        )
                    )
                    self._own(None)
                else:
                    self._fail(
                        repository,
                        owned,
                        code,
                        code in {"stale", "transient"},
                        error.root
                        if isinstance(error, ReviewPipelineError)
                        else error.provider
                        if isinstance(error, CredentialError)
                        else None,
                    )
                    if owned.stage == "discovery":
                        _log_discovery_failure(code, error)
            except Exception:
                if self._owned() is None:
                    # Settlement committed before its notification failed.
                    return None
                self.stop_for_recovery(code, settlement_failed=True)
                raise ReviewPipelineError("persistence") from None
        except BaseException as error:
            if output_transaction:
                try:
                    repository.rollback_review_pipeline_output()
                except BaseException:
                    # Cleanup cannot replace a process-control interruption.
                    # Repository rollback is best effort at this application
                    # boundary; its owned transaction methods provide the
                    # stronger rollback guarantee.
                    pass
            raise error from None
        return None

    def _complete_discovery(
        self,
        repository: ReviewPipelineRepository,
        action: PipelineAction,
        generation: int,
        fingerprint: str,
        entries: tuple[CatalogueEntry, ...],
    ) -> None:
        try:
            replay, ready = self._cover_comparison(repository) or (None, None)
            self._wait_out_contention(
                lambda: repository.complete_review_discovery(
                    action,
                    generation,
                    fingerprint,
                    entries,
                    self._clock(),
                    cover_policy_reference=self._cover_policy_reference,
                    cover_replay_reference=replay,
                    cover_ready_reviewer=ready,
                )
            )
            self._own(None)
        except ReviewPipelineError:
            raise
        except Exception as error:
            raise ReviewPipelineError("persistence") from error
        self._announce("preparation", None)

    def _advance(
        self,
        repository: ReviewPipelineRepository,
        action: PipelineAction,
        output_id: str | None,
        *,
        claim_next: bool,
        exact_next: bool = False,
    ) -> PipelineAction | None:
        self._own(action)
        try:
            if claim_next:
                # An output transaction may already own SQLite's writer lock.
                # A competing initial claim can hold this gate while waiting
                # for that writer, so publish without taking another claim.
                acquired = self._claim_lock.acquire(blocking=False)
                try:
                    advanced = repository.advance_review_pipeline_action(
                        action,
                        output_id,
                        self._clock(),
                        acquired and self._may_claim_next(),
                    )
                finally:
                    if acquired:
                        self._claim_lock.release()
            elif exact_next:
                acquired = self._claim_lock.acquire(blocking=False)
                try:
                    advanced = repository.advance_review_pipeline_action(
                        action,
                        output_id,
                        self._clock(),
                        False,
                        acquired and not self._draining.is_set(),
                    )
                finally:
                    if acquired:
                        self._claim_lock.release()
            else:
                advanced = repository.advance_review_pipeline_action(
                    action, output_id, self._clock(), False
                )
            self._own(advanced)
            try:
                self._after_advance(repository, action, output_id)
            except Exception:
                # The cutover is already durable even when its recovery outbox
                # delivery is not. Readers must refetch the normal committed
                # state before any claimed successor is settled.
                try:
                    self._announce_stage(action, output_id)
                finally:
                    # ``advance_review_pipeline_action`` can atomically claim
                    # the successor before the post-cutover outbox is delivered.
                    # A delivery fault must settle that successor now; leaving it
                    # running would consume one of the fixed lanes until restart.
                    if advanced is not None:
                        self._fail(repository, advanced, "persistence", True)
                return None
        except ReviewPipelineError:
            raise
        except Exception as error:
            raise ReviewPipelineError("persistence") from error
        self._announce_stage(action, output_id)
        if advanced is not None:
            self._cooperative_wait()
        return advanced

    def _announce_stage(self, action: PipelineAction, output_id: str | None) -> None:
        """Name what a committed stage change invalidated, and nothing more.

        This runs after the durable transition, never inside it: a browser
        convenience must not be able to fail a stage. The announcement carries a
        topic and, for a published work, its review case identity -- never a
        count, a stage name, or any part of the package that just committed.

        `projection` reaching `complete`, and a non-actionable `admission`, are
        the two shapes of #597's atomic current-package cutover, which is the
        moment a work becomes browseable.
        """
        published = action.stage == "projection" or (
            action.stage == "admission" and output_id is None
        )
        self._announce("preparation", None)
        if not published:
            return
        review_case_id = (
            action.review_case_id
            if action.stage == "projection"
            else (output_id if output_id is not None else None)
        )
        self._announce("library", review_case_id)
        if review_case_id is not None:
            self._announce("case", review_case_id)

    def _fail(
        self,
        repository: ReviewPipelineRepository,
        action: PipelineAction,
        code: str,
        retryable: bool,
        failure_root: str | None = None,
    ) -> None:
        self._own(action)
        try:
            self._wait_out_contention(
                lambda: repository.fail_review_pipeline_action(
                    action, code, retryable, self._clock(), failure_root
                )
            )
            self._own(None)
        except Exception:
            if self._owned() is None:
                return
            self.stop_for_recovery(code, settlement_failed=True)
            raise ReviewPipelineError("persistence") from None
        # A terminal failure is preparation state an owner acts on, and a work
        # that becomes visible as "could not finish", so both are announced.
        self._announce("preparation", None)
        self._announce("library", None)


class ReviewPreparationSupervisor:
    """Run the fixed two-lane persisted pipeline and wake it after owner requests."""

    def __init__(
        self,
        pipeline: ReviewPreparationPipeline,
        *,
        polling_interval_seconds: int | None = None,
        graceful_shutdown_seconds: int = 30,
        clock: Callable[[], int] = lambda: int(time.time()),
        recovery_wake: Callable[[int], object] | None = None,
        recovery_drain: Callable[[], None] | None = None,
        recovery_resume: Callable[[], None] | None = None,
        on_stop: Callable[[], None] | None = None,
        background_wake: (
            Callable[[int, Callable[[], object], bool], object] | None
        ) = None,
        background_close: Callable[[], None] | None = None,
    ) -> None:
        if polling_interval_seconds is not None and (
            type(polling_interval_seconds) is not int
            or not 60 <= polling_interval_seconds <= 86_400
        ):
            raise ReviewPipelineError("configuration")
        if (
            type(graceful_shutdown_seconds) is not int
            or not 1 <= graceful_shutdown_seconds <= 300
        ):
            raise ReviewPipelineError("configuration")
        self._pipeline = pipeline
        self._polling_interval_seconds = polling_interval_seconds
        self._graceful_shutdown_seconds = graceful_shutdown_seconds
        self._clock = clock
        self._recovery_wake = recovery_wake
        self._recovery_drain = recovery_drain
        self._recovery_resume = recovery_resume
        self._background_wake = background_wake
        self._background_close = background_close
        self._announce: Callable[[str, str | None], object] = lambda _topic, _subject: (
            None
        )
        self._schedule_lock = threading.Lock()
        self._next_schedule_at: int | None = None
        self._schedule_paused = False
        self._admission = threading.Event()
        self._admission.set()
        self._startup_lock = threading.Lock()
        self._startup_ready = threading.Event()
        # Set from a dormant start, or a start whose step met contention,
        # until a lane has finished the start (#2466).
        self._dormant_start = False
        self._recover_pending = False
        self._drain_pending = False
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._threads: tuple[threading.Thread, ...] = ()
        self._on_stop = on_stop
        self._observation_open = False
        self._observation_pending = False
        self._connection_check_lock = threading.Lock()
        self._connection_checks: dict[str, int] = {}
        self._scan_retry_lock = threading.Lock()
        self._scan_retries: dict[tuple[str, str], int] = {}

    @property
    def libraries(self) -> tuple[tuple[str, str, str], ...]:
        return self._pipeline.libraries

    @property
    def recovery_required(self) -> bool:
        return self._pipeline.recovery_required

    @property
    def recovery_incidents(self) -> tuple[Incident, ...]:
        return self._pipeline.recovery_incidents

    def attach_updates(self, announce: Callable[[str, str | None], object]) -> None:
        """Bind the invalidation channel the pipeline announces stages on."""
        self._announce = announce
        self._pipeline.attach_updates(announce)

    def start(self) -> None:
        if self._threads:
            return
        self._stop.clear()
        self._admission.clear()
        try:
            self._open_observation()
            if self._recovery_resume is not None:
                self._recovery_resume()
            resume = getattr(self._pipeline, "resume_claiming", None)
            if resume is not None:
                resume()
            self._begin_start()
            self._recover_pending = True
            self._drain_pending = True
            try:
                self._finish_start_steps()
            except ReviewPipelineContention:
                # Another connection held the database and nothing changed, so
                # the start stays pending and a lane tries it again before any
                # claim (#2466).
                _log_start_contention()
                self._startup_ready.clear()
                self._dormant_start = True
            else:
                self._schedule_due()
            self._admission.set()
            threads = tuple(
                threading.Thread(
                    target=self._run,
                    args=(lane,),
                    name=f"review-preparation-{lane}",
                    daemon=True,
                )
                for lane in range(2)
            )
            started: list[threading.Thread] = []
            try:
                for thread in threads:
                    thread.start()
                    started.append(thread)
            except BaseException as error:
                self._threads = tuple(started)
                try:
                    self.stop()
                except BaseException as cleanup_error:
                    error.add_note(
                        "review preparation start cleanup failed: "
                        + type(cleanup_error).__name__
                    )
                raise
            self._threads = threads
            self._wake.set()
        except BaseException as error:
            if isinstance(error, Exception):
                self._pipeline.stop_for_recovery("persistence")
            if not self._threads:
                try:
                    self._close_observation()
                except BaseException:
                    pass
            failure = error
        else:
            return
        raise failure from None

    def start_dormant(self) -> None:
        """Start both lanes behind a closed claim-admission latch."""
        if self._threads:
            raise ReviewPipelineError("configuration")
        self._stop.clear()
        self._admission.clear()
        self._startup_ready.clear()
        self._dormant_start = True
        self._begin_start()
        self._recover_pending = True
        self._drain_pending = False
        try:
            self._open_observation()
        except Exception:
            self._pipeline.stop_for_recovery("persistence")
            raise
        threads = tuple(
            threading.Thread(
                target=self._run,
                args=(lane,),
                name=f"review-preparation-{lane}",
                daemon=True,
            )
            for lane in range(2)
        )
        started: list[threading.Thread] = []
        try:
            for thread in threads:
                thread.start()
                started.append(thread)
        except BaseException:
            self._threads = tuple(started)
            self._stop.set()
            self._admission.set()
            self.stop()
            raise
        self._threads = threads

    def admit(self) -> None:
        """Open the already-started lanes after their generation is published."""
        with self._schedule_lock:
            try:
                self._pipeline.drain_library_additions()
            except ReviewPipelineContention:
                if not self._dormant_start:
                    raise
                # Nothing changed, and the pending start takes the additions
                # in before any claim (#2466).
                _log_start_contention()
                self._drain_pending = True
            # Here and not when the lanes start, which can be a long step later:
            # a Settings save may have paused claims again by then (#2626).
            self.resume_admission()
            self._admission.set()

    def _begin_start(self) -> None:
        """Begin a new start, whose recovery resets afresh (#2466)."""
        begin = getattr(self._pipeline, "begin_start", None)
        if begin is not None:
            begin()

    def _open_observation(self) -> None:
        """Open the foreground reader, or leave it to the start's own retry
        while another connection holds the database (#2963)."""
        self._observation_open = True
        try:
            self._pipeline.open_observation()
        except ReviewPipelineContention:
            _log_start_contention()
            self._observation_pending = True
        else:
            self._observation_pending = False

    def _finish_start_steps(self) -> None:
        """Open the foreground reader, recover, then take in deferred additions,
        each until it has succeeded.

        Any may raise ``ReviewPipelineContention``; a step that succeeded is
        not repeated when the start is tried again (#2466, #2963).
        """
        if self._observation_pending:
            self._pipeline.open_observation()
            self._observation_pending = False
        if self._recover_pending:
            self._pipeline.recover()
            self._recover_pending = False
        if self._drain_pending:
            with self._schedule_lock:
                self._pipeline.drain_library_additions()
            self._drain_pending = False

    def suspend_admission(self) -> None:
        """Close claims while leaving active lanes available for restoration."""
        drain = getattr(self._pipeline, "begin_drain", None)
        if drain is not None:
            drain()
        if self._recovery_drain is not None:
            self._recovery_drain()

    def resume_admission(self) -> None:
        if self._recovery_resume is not None:
            self._recovery_resume()
        resume = getattr(self._pipeline, "resume_claiming", None)
        if resume is not None:
            resume()
        self._wake.set()

    def begin_drain(self) -> None:
        """Close claim admission and wake workers without waiting."""
        self.suspend_admission()
        self._admission.set()
        self._stop.set()
        self._wake.set()

    def wait_for_drain(self, deadline: float | None = None) -> None:
        """Stop workers while retaining dependencies borrowed by accepted reads."""
        self.begin_drain()
        if deadline is None:
            deadline = time.monotonic() + self._graceful_shutdown_seconds
        for thread in self._threads:
            thread.join(timeout=max(deadline - time.monotonic(), 0))
        active = tuple(thread for thread in self._threads if thread.is_alive())
        self._threads = active
        if active:
            raise ReviewPipelineError("shutdown_timeout")

    def stop(self, deadline: float | None = None) -> None:
        self.wait_for_drain(deadline)
        try:
            if self._on_stop is not None:
                self._on_stop()
                self._on_stop = None
        finally:
            try:
                # Both lanes have drained, so lane 1's resources are unused.
                if self._background_close is not None:
                    self._background_close()
                    self._background_close = None
            finally:
                self._close_observation()

    def _close_observation(self) -> None:
        """Relinquish this supervisor's observation ownership at most once."""
        if not self._observation_open:
            return
        self._observation_open = False
        self._pipeline.close_observation()

    def request(
        self,
        connection: str,
        library: str,
        *,
        trigger: PreparationTrigger | None = None,
    ) -> PipelineProgress:
        previous = self._pipeline.progress(connection, library)
        if previous is not None and previous.state == "completed":
            # A completed scan ends its library's backoff even when another
            # scan replaces it before the schedule reads it (#2198).
            with self._scan_retry_lock:
                self._scan_retries.pop((connection, library), None)
        progress = self._pipeline.request(connection, library, trigger=trigger)
        with self._schedule_lock:
            self._next_schedule_at = None
        self._wake.set()
        return progress

    def request_cover_comparison(
        self, replay_reference: str, ready_reviewer: tuple[int, str] | None
    ) -> int:
        queued = self._pipeline.request_cover_comparison(
            replay_reference, ready_reviewer
        )
        self._wake.set()
        return queued

    def request_library_addition(
        self, connection: str, library: str
    ) -> PipelineProgress | None:
        """Atomically admit or durably defer one configured library addition."""
        with self._schedule_lock:
            progress = self._pipeline.request_library_addition(connection, library)
            self._next_schedule_at = None
        self._wake.set()
        return progress

    def progress(self, connection: str, library: str) -> PipelineProgress | None:
        return self._pipeline.progress(connection, library)

    def status(self) -> tuple[tuple[PipelineProgress | None, ...], bool]:
        return self._pipeline.status()

    def paused(self) -> bool:
        return self._pipeline.paused()

    def set_paused(self, paused: bool) -> None:
        with self._schedule_lock:
            self._pipeline.set_paused(paused)
            self._schedule_paused = paused
            if not paused:
                self._next_schedule_at = None
        if not paused:
            self._schedule_due()
            self._wake.set()

    def retry(self, connection: str, library: str) -> PipelineProgress:
        progress = self.progress(connection, library)
        if progress is None or progress.state != "completed_with_failures":
            raise ReviewPipelineError("retry")
        return self.request(connection, library, trigger=PreparationTrigger.MANUAL_SCAN)

    def connection_conditions(self) -> tuple[TargetConnectionCondition, ...]:
        return self._pipeline.connection_conditions()

    def check_connection(
        self,
        connection: str,
        *,
        expected_epoch: int | None = None,
        expected_updated_at: int | None = None,
    ) -> bool:
        if self._dormant_start or self.recovery_required:
            raise ReviewPipelineError("unavailable")
        changed = self._pipeline.check_connection(
            connection,
            expected_epoch=expected_epoch,
            expected_updated_at=expected_updated_at,
            finished=lambda code: self._connection_check_finished(connection, code),
        )
        if changed:
            self._wake.set()
        return changed

    def _connection_check_finished(self, connection: str, code: str | None) -> None:
        """Start the schedule afresh once a check ends the outage.

        A recovery, the owner's or an automatic one, drops the count at once,
        so an outage that follows before the next pass starts at one minute; a
        refusal is never checked automatically. A failed `unavailable` check
        keeps it.
        """
        if code == "unavailable":
            return
        with self._connection_check_lock:
            self._connection_checks.pop(connection, None)

    def hold_connection(self, connection: str, code: str) -> None:
        self._pipeline.hold_connection(connection, code)
        self._wake.set()

    def next_connection_check_at(
        self, condition: TargetConnectionCondition
    ) -> int | None:
        """When preparation checks this held connection again by itself, if it will.

        Only a paused `unavailable` condition is checked again: a refused
        certificate, key or access does not pass with time. The owner's pause
        needs a database read, so callers apply it themselves.
        """
        if condition.code != "unavailable" or condition.state != "paused":
            return None
        if (
            self._dormant_start
            or self._stop.is_set()
            or self._pipeline.recovery_required
            or self._pipeline.draining
        ):
            return None
        with self._connection_check_lock:
            count = self._connection_checks.get(condition.connection, 0)
        return (
            condition.updated_at
            + _CONNECTION_CHECK_DELAYS[min(count, len(_CONNECTION_CHECK_DELAYS) - 1)]
        )

    def next_scan_at(
        self, connection: str, library: str, progress: PipelineProgress | None
    ) -> int | None:
        """When preparation scans a library that ended with failures by itself.

        Never sooner than the polling interval, and none without one. The
        owner's pause needs a database read, so callers apply it themselves.
        """
        if (
            progress is None
            or progress.state != "completed_with_failures"
            or self._polling_interval_seconds is None
            or self._dormant_start
            or self._stop.is_set()
            or self._pipeline.recovery_required
            or self._pipeline.draining
        ):
            return None
        with self._scan_retry_lock:
            count = self._scan_retries.get((connection, library), 0)
        return progress.updated_at + max(
            self._polling_interval_seconds,
            _SCAN_RETRY_DELAYS[min(count, len(_SCAN_RETRY_DELAYS) - 1)],
        )

    def _check_connection_due(self) -> None:
        """Check the earliest due unavailable connection again through the owner's path.

        The count lives in this supervisor only, so a restart or a settings
        save starts the schedule again (#2186). A failed owner check moves the
        condition's update time and so the wait, never the count; a condition
        that recovered or changed to a refusal drops it.
        """
        try:
            self._pipeline.settle_unfinished_checks(self._connection_check_finished)
            conditions = self._pipeline.connection_conditions()
            held = {
                condition.connection
                for condition in conditions
                if condition.code == "unavailable"
                and condition.state in {"paused", "checking"}
            }
            with self._connection_check_lock:
                for connection in tuple(self._connection_checks):
                    if connection not in held:
                        del self._connection_checks[connection]
            now = self._clock()
            due = [
                (due_at, condition.connection, condition.epoch, condition.updated_at)
                for condition in conditions
                if (due_at := self.next_connection_check_at(condition)) is not None
                and due_at <= now
            ]
            if not due or self._pipeline.paused():
                return
            _, connection, epoch, updated_at = min(due)
            with self._connection_check_lock:
                count = self._connection_checks.get(connection, 0)
                # Counted before the check, so the view its finish announces
                # already says when the next one is due.
                self._connection_checks[connection] = count + 1
            if not self.check_connection(
                connection, expected_epoch=epoch, expected_updated_at=updated_at
            ):
                # An owner check is in flight or already changed the condition,
                # and its finish moves the wait. A recovery that dropped the
                # count meanwhile keeps it dropped.
                with self._connection_check_lock:
                    if self._connection_checks.get(connection) == count + 1:
                        self._connection_checks[connection] = count
        except Exception:
            # Contained like provider recovery in `_run`: the owner's check
            # reports its own failure, while losing lane 0 would stop
            # scheduling. A failed begin leaves the condition paused and the
            # count already taken makes the next try wait longer; a claim
            # whose release failed is put back unprobed; a failed finish is
            # saved again at the next pass; a failed read retries at the next
            # wake. Nothing here needs a channel of its own.
            pass

    def recover_provider_once(self) -> None:
        """Use the same durable claim path for an explicit owner invocation."""
        if self._recovery_wake is None:
            raise ReviewPipelineError("recovery")
        self._recover(self._recovery_wake)

    def _recover(self, wake: Callable[[int], object]) -> None:
        """Run recovery once and say when its run changed what preparation shows.

        A run that found nothing due, or was held by its target before it
        settled any member, changed nothing durable and can repeat every
        second, so it stays silent. Any other run refreshes the preparation
        read, and so does any run that settled a member -- stale, failed or
        completed -- whatever its final state, since that changes the waiting
        count (#1494).
        """
        # Imported here: the recovery runner's evidence module imports this
        # module's error type, so a module-level import would be a cycle.
        from mechanical_librarian.application.provider_recovery_runner import (
            RecoveryRun,
        )

        run = wake(self._clock())
        if type(run) is not RecoveryRun:
            return
        if run.state in {"idle", "target_held"} and not run.settled:
            return
        self._announce("preparation", None)

    def _schedule_due(self) -> None:
        """Scan each library again once its polling interval has passed.

        A library whose scan ended with failures is scanned again on its own
        backoff (`next_scan_at`). The count lives in this supervisor only, so
        a restart starts it again; a completed scan drops it, and the owner's
        own scans leave it (#2198).

        Nothing is scheduled while a start step is still pending: the start
        that finishes its steps schedules once they succeed (#2466).
        """
        with self._schedule_lock:
            if self._pipeline.recovery_required:
                return
            if self._recover_pending or self._drain_pending:
                return
            if self._polling_interval_seconds is None:
                return
            if self._schedule_paused:
                return
            now = self._clock()
            if self._next_schedule_at is not None and now < self._next_schedule_at:
                return
            try:
                progresses, paused = self._pipeline.status()
            except ReviewPipelineContention:
                # Nothing was read or asked for, so the next pass reads it
                # again (#2963).
                _log_scan_request_contention()
                return
            if paused:
                self._schedule_paused = True
                self._next_schedule_at = None
                return
            if (
                any(
                    progress is not None
                    and progress.source_added
                    and progress.state not in {"queued", "discovering", "processing"}
                    for progress in progresses
                )
                and not self._pipeline.draining
            ):
                # Resume leaves a scan with work in flight to finish, and its
                # library's new source is asked for here once it has (#1495).
                # A generation that a save is replacing leaves the save's
                # sources, and the libraries it added, to the next one.
                try:
                    self._pipeline.drain_library_additions()
                except ReviewPipelineContention:
                    # Nothing changed, so the next pass asks again.
                    _log_scan_request_contention()
                self._next_schedule_at = now + 1
                return
            next_schedule_at: int | None = None
            libraries = self.libraries
            configured = {(connection, library) for connection, library, _ in libraries}
            with self._scan_retry_lock:
                for key in tuple(self._scan_retries):
                    if key not in configured:
                        del self._scan_retries[key]
            for (connection, library, _), progress in zip(
                libraries, progresses, strict=True
            ):
                due_at: int | None = None
                if progress is not None and progress.state == "completed":
                    with self._scan_retry_lock:
                        self._scan_retries.pop((connection, library), None)
                    due_at = progress.updated_at + self._polling_interval_seconds
                elif progress is not None:
                    due_at = self.next_scan_at(connection, library, progress)
                if progress is None or (due_at is not None and due_at <= now):
                    retrying = (
                        progress is not None
                        and progress.state == "completed_with_failures"
                    )
                    count = 0
                    if retrying:
                        with self._scan_retry_lock:
                            count = self._scan_retries.get((connection, library), 0)
                            self._scan_retries[(connection, library)] = count + 1
                    try:
                        requested = self._pipeline.request(connection, library)
                    except ReviewPipelineContention:
                        # A writer held the lock and nothing changed, so the
                        # next pass asks again (#2463).
                        _log_scan_request_contention()
                        if retrying:
                            with self._scan_retry_lock:
                                self._scan_retries[(connection, library)] = count
                        next_schedule_at = now + 1
                        break
                    if retrying and requested.state == "completed_with_failures":
                        # The first preparation of another library is still
                        # running, so nothing was scanned (`request`).
                        with self._scan_retry_lock:
                            self._scan_retries[(connection, library)] = count
                    next_schedule_at = now + 1
                elif progress.state in {"queued", "discovering", "processing"}:
                    next_schedule_at = now + 1
                elif due_at is not None:
                    next_schedule_at = (
                        due_at
                        if next_schedule_at is None
                        else min(next_schedule_at, due_at)
                    )
            self._next_schedule_at = next_schedule_at

    def _run(self, lane: int) -> None:
        self._admission.wait()
        admission = self._pipeline._operation_admission
        with (
            nullcontext(not self._stop.is_set())
            if admission is None
            else admission.workers("preparation", self, self._stop.is_set)
        ) as admitted:
            if admitted:
                self._work(lane)

    def _run_background(
        self,
        wake: Callable[[int, Callable[[], object], bool], object],
        preparing: bool,
    ) -> float:
        """Run lane 1's background work once and say when, on the monotonic
        clock, it is due again while books are waiting.

        Lane 1 carries owner-requested work such as a taste profile build, so
        a slow request never holds up recovery or scheduling on lane 0. The
        work persists its own state; a failure here is contained like
        recovery's in `_work` and retried at the next wake. ``preparing`` says
        books are still waiting on this lane.
        """
        try:
            # The work says when what Covers → Taste profile shows changed:
            # Covers reads again on a library notice (#1372).
            wake(self._clock(), lambda: self._announce("library", None), preparing)
        except Exception:  # noqa: BLE001 - see above
            pass
        return time.monotonic() + _BACKGROUND_WORK_SECONDS

    def _work(self, lane: int) -> None:
        # When lane 1's background work is due again; lane 0 carries none.
        until: float | None = None
        # Books may be waiting until a pass claims nothing at all.
        preparing = True
        with (
            nullcontext()
            if self._pipeline._operation_admission is None
            else self._pipeline._operation_admission.classify("background")
        ):
            if self._dormant_start:
                with self._startup_lock:
                    if self._dormant_start:
                        try:
                            while True:
                                try:
                                    self._finish_start_steps()
                                except ReviewPipelineContention:
                                    # Another connection held the database
                                    # and nothing changed: try again soon,
                                    # still before any claim (#2466).
                                    _log_start_contention()
                                    if self._stop.wait(1):
                                        break
                                else:
                                    # A stop that landed during the step
                                    # schedules nothing.
                                    if not self._stop.is_set():
                                        self._schedule_due()
                                    break
                        except Exception:
                            self._pipeline.stop_for_recovery("persistence")
                        finally:
                            self._dormant_start = False
                            self._startup_ready.set()
                self._startup_ready.wait()
            while not self._stop.is_set() and not self._pipeline.recovery_required:
                self._wake.wait(timeout=1)
                self._wake.clear()
                try:
                    if lane == 0:
                        # Recovery has no scheduler of its own.  It shares the
                        # supervisor's clock, wake, drain and shutdown lifecycle.
                        # A failed recovery observation is already persisted by
                        # its runner, so it must not prevent ordinary preparation.
                        if self._recovery_wake is not None:
                            try:
                                self._recover(self._recovery_wake)
                            except Exception:
                                # Explicit owner recovery reports its closed
                                # failure. The background lane instead preserves
                                # preparation capacity until the next normal wake,
                                # and contains any failure and not only a closed
                                # one: the supervisor does not own the injected
                                # wake's vocabulary, and losing this lane would
                                # stop `_schedule_due` below for the process's
                                # remaining life. The runner has already persisted
                                # every observation it reached, and a failure
                                # before it retries within the second, so nothing
                                # here needs a channel of its own.
                                pass
                        self._schedule_due()
                    elif self._background_wake is not None:
                        until = self._run_background(self._background_wake, preparing)
                        preparing = False
                    while (
                        not self._stop.is_set() and not self._pipeline.recovery_required
                    ):
                        advanced = self._pipeline.run_next(until=until)
                        if lane == 0:
                            self._schedule_due()
                            self._check_connection_due()
                        if not advanced:
                            break
                        preparing = True
                        if (
                            until is not None
                            and self._background_wake is not None
                            and time.monotonic() >= until
                            and not self._stop.is_set()
                        ):
                            # A library read in full keeps this loop going for
                            # hours, so the work above cannot wait for its end
                            # (#2979).
                            until = self._run_background(self._background_wake, True)
                except Exception:
                    self._pipeline.stop_for_recovery("persistence")


def pipeline_scan_id(connection: str, library: str, *, first_boot: bool = False) -> str:
    namespace = "first-preparation-v1" if first_boot else "review-preparation-v1"
    material = f"{namespace}\0{connection}\0{library}"
    return "review_scan_" + hashlib.sha256(material.encode("utf-8")).hexdigest()


def is_first_boot_scan_id(scan_id: str, connection: str, library: str) -> bool:
    return scan_id == pipeline_scan_id(connection, library, first_boot=True)
