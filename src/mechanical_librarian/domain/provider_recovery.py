"""Closed, non-executing provider recovery state transitions.

This module intentionally decides eligibility only.  It neither imports a
provider adapter nor exposes a replay operation; activation owns execution.
"""

from __future__ import annotations

from dataclasses import dataclass

from mechanical_librarian.domain.validation import bounded_integer, text


class ProviderRecoveryError(ValueError):
    """A value-free provider recovery boundary failure."""


@dataclass(frozen=True, slots=True)
class ProviderRecoveryJob:
    """The immutable exact-current input for one scoped retry member."""

    connection: str
    adapter: str
    scope: str
    generation: int
    member_id: str
    target_connection: str
    library: str
    item: str
    file_identity: str
    source_report_id: str
    package_proposal_id: str | None
    package_report_id: str
    package_case_id: str | None
    package_checkpoint: int | None
    package_outcome: str
    lane_ids: str
    state: str = "queued"
    attempt: int = 0
    dispatch_reason: str = "blanket_scan"
    dispatch_rank: int = 3
    enrollment_ordinal: int = 0
    cohort_epoch: int | None = None

    def __post_init__(self) -> None:
        strings = (
            self.connection,
            self.adapter,
            self.scope,
            self.member_id,
            self.target_connection,
            self.library,
            self.item,
            self.file_identity,
            self.source_report_id,
            self.package_report_id,
            self.package_outcome,
            self.lane_ids,
        )
        package = (
            self.package_proposal_id,
            self.package_case_id,
            self.package_checkpoint,
        )
        valid_package = (
            (self.package_outcome == "report_only" and package == (None, None, None))
            or (
                self.package_outcome in {"admitted", "superseded"}
                and all(value is not None for value in package)
            )
            or (
                self.package_outcome in {"no_case", "retired"}
                and self.package_proposal_id is not None
                and self.package_case_id is None
                and self.package_checkpoint is not None
            )
        )
        if (
            not all(type(value) is str and value for value in strings)
            or self.package_proposal_id is not None
            and (
                type(self.package_proposal_id) is not str
                or not self.package_proposal_id
            )
            or self.package_case_id is not None
            and (type(self.package_case_id) is not str or not self.package_case_id)
            or self.package_checkpoint is not None
            and (
                type(self.package_checkpoint) is not int or self.package_checkpoint < 0
            )
            or not valid_package
            or type(self.generation) is not int
            or self.generation < 1
            or self.state not in {"queued", "running", "complete", "failed", "stale"}
            or type(self.attempt) is not int
            or not 0 <= self.attempt <= 5
            or type(self.dispatch_reason) is not str
            or type(self.dispatch_rank) is not int
            or self.dispatch_reason
            not in {
                "missing_corroboration",
                "zero_provider_evidence",
                "settleable_disagreement",
                "blanket_scan",
            }
            or self.dispatch_rank
            != {
                "missing_corroboration": 0,
                "zero_provider_evidence": 1,
                "settleable_disagreement": 2,
                "blanket_scan": 3,
            }[self.dispatch_reason]
            or type(self.enrollment_ordinal) is not int
            or self.enrollment_ordinal < 0
            or (
                self.cohort_epoch is not None
                and (type(self.cohort_epoch) is not int or self.cohort_epoch < 1)
            )
        ):
            raise ProviderRecoveryError("provider recovery job is invalid")


TRANSIENT_RECOVERY_FAILURES = frozenset({"transient", "rate_limited"})
REFUSED_RECOVERY_FAILURES = frozenset({"authentication", "authorization"})
DORMANT_RECOVERY_FAILURES = REFUSED_RECOVERY_FAILURES | {"configuration"}
DEFERRED_RECOVERY_FAILURES = frozenset({"burst_throttled", "quota_exhausted"})
RECOVERY_FAILURES = (
    TRANSIENT_RECOVERY_FAILURES | DORMANT_RECOVERY_FAILURES | DEFERRED_RECOVERY_FAILURES
)
_BACKOFF = (7_200, 14_400, 28_800, 57_600, 86_400)
# A scope at this attempt has failed its last checks in a row (#2206).
MAX_RECOVERY_ATTEMPT = len(_BACKOFF)
MAX_RECOVERY_DELAY = 90_000
# A source that refused a check is checked at most once in this time (#2676).
REFUSED_CHECK_INTERVAL = 86_400
MAX_TIMESTAMP = 8_640_000_000_000

RECOVERY_OUTCOMES = RECOVERY_FAILURES | frozenset(
    {"terminal_response", "terminal_failure", "no_match", "completed"}
)


@dataclass(frozen=True, slots=True)
class RecoveryAttemptEvidence:
    """Bounded operational facts, never retry or publication authority."""

    outcome: str
    physical_requests: int | None = None
    request_count_status: str = "unknown"

    def __post_init__(self) -> None:
        if (
            not text(self.outcome)
            or self.outcome not in RECOVERY_OUTCOMES
            or not text(self.request_count_status)
            or self.request_count_status not in {"observed", "partial", "unknown"}
            or (
                self.physical_requests is not None
                if self.request_count_status == "unknown"
                else not bounded_integer(0, 54)(self.physical_requests)
            )
        ):
            raise ProviderRecoveryError("provider recovery evidence is invalid")


def _valid_failure_delay(failure: str, retry_after: object) -> bool:
    return (
        type(retry_after) is int
        and 1 <= retry_after <= MAX_RECOVERY_DELAY
        and (failure == "quota_exhausted" or retry_after <= 86_400)
    )


@dataclass(frozen=True, slots=True)
class ProviderRecovery:
    connection: str
    adapter: str
    scope: str
    generation: int
    state: str
    attempt: int
    next_eligible_at: int | None

    def __post_init__(self) -> None:
        if (
            not all(
                type(value) is str and 1 <= len(value) <= 64
                for value in (self.connection, self.adapter, self.scope)
            )
            or type(self.generation) is not int
            or self.generation < 1
            or self.state
            not in {
                "waiting",
                "dormant",
                "checking",
                "fanout",
                "recovered",
                "exhausted",
            }
            or type(self.attempt) is not int
            or not 0 <= self.attempt <= len(_BACKOFF)
            or (
                self.next_eligible_at is not None
                and (
                    type(self.next_eligible_at) is not int
                    or not 0 <= self.next_eligible_at <= MAX_TIMESTAMP
                )
            )
        ):
            raise ProviderRecoveryError("provider recovery is invalid")
        if (self.state == "waiting") != (self.next_eligible_at is not None):
            raise ProviderRecoveryError("provider recovery is invalid")
        if (
            self.state in {"fanout", "recovered", "exhausted"}
            and self.next_eligible_at is not None
        ):
            raise ProviderRecoveryError("provider recovery is invalid")
        if self.state == "recovered" and self.attempt != 0:
            raise ProviderRecoveryError("provider recovery is invalid")

    @classmethod
    def failed(
        cls,
        *,
        connection: str,
        adapter: str,
        scope: str,
        generation: int,
        failure: str,
        now: int,
        retry_after: int | None = None,
    ) -> "ProviderRecovery":
        if (
            type(now) is not int
            or not 0 <= now <= MAX_TIMESTAMP
            or failure not in RECOVERY_FAILURES
        ):
            raise ProviderRecoveryError("provider recovery failure is invalid")
        if failure in DORMANT_RECOVERY_FAILURES:
            return cls(connection, adapter, scope, generation, "dormant", 0, None)
        if failure in DEFERRED_RECOVERY_FAILURES and retry_after is None:
            raise ProviderRecoveryError("provider retry delay is invalid")
        if retry_after is not None and not _valid_failure_delay(failure, retry_after):
            raise ProviderRecoveryError("provider retry delay is invalid")
        deadline = now + (retry_after or _BACKOFF[0])
        if deadline > MAX_TIMESTAMP:
            raise ProviderRecoveryError("provider recovery failure is invalid")
        return cls(
            connection,
            adapter,
            scope,
            generation,
            "waiting",
            0 if failure in DEFERRED_RECOVERY_FAILURES else 1,
            deadline,
        )

    def retry(self, *, now: int, retry_after: int | None = None) -> "ProviderRecovery":
        if (
            self.state != "waiting"
            or type(now) is not int
            or not 0 <= now <= MAX_TIMESTAMP
        ):
            raise ProviderRecoveryError("provider recovery retry is invalid")
        if retry_after is not None and (
            type(retry_after) is not int or not 1 <= retry_after <= 86_400
        ):
            raise ProviderRecoveryError("provider retry delay is invalid")
        attempt = min(self.attempt + 1, len(_BACKOFF))
        deadline = now + (retry_after or _BACKOFF[attempt - 1])
        if deadline > MAX_TIMESTAMP:
            raise ProviderRecoveryError("provider recovery retry is invalid")
        return ProviderRecovery(
            self.connection,
            self.adapter,
            self.scope,
            self.generation,
            "waiting",
            attempt,
            deadline,
        )

    def defer(self, *, now: int, retry_after: int) -> "ProviderRecovery":
        if (
            self.state != "waiting"
            or type(now) is not int
            or not 0 <= now <= MAX_TIMESTAMP
            or type(retry_after) is not int
            or not 1 <= retry_after <= MAX_RECOVERY_DELAY
        ):
            raise ProviderRecoveryError("provider recovery deferral is invalid")
        deadline = now + retry_after
        if deadline > MAX_TIMESTAMP:
            raise ProviderRecoveryError("provider recovery deferral is invalid")
        return ProviderRecovery(
            self.connection,
            self.adapter,
            self.scope,
            self.generation,
            "waiting",
            self.attempt,
            deadline,
        )

    def rearm(self, *, now: int) -> "ProviderRecovery":
        """Wait a day for spent members while the source keeps failing (#2206).

        Only a scope whose source failed its last checks, its attempt at the
        last backoff step, is rearmed; it keeps that attempt.
        """
        if (
            self.state != "exhausted"
            or self.attempt != MAX_RECOVERY_ATTEMPT
            or type(now) is not int
            or not 0 <= now <= MAX_TIMESTAMP
            or now + _BACKOFF[-1] > MAX_TIMESTAMP
        ):
            raise ProviderRecoveryError("provider recovery rearm is invalid")
        return ProviderRecovery(
            self.connection,
            self.adapter,
            self.scope,
            self.generation,
            "waiting",
            self.attempt,
            now + _BACKOFF[-1],
        )

    def reopen(self, *, now: int) -> "ProviderRecovery":
        """Check spent members again at once after the source answered (#2206).

        The recovery attempt restarts.
        """
        if (
            self.state not in {"exhausted", "recovered"}
            or type(now) is not int
            or not 0 <= now <= MAX_TIMESTAMP
        ):
            raise ProviderRecoveryError("provider recovery reopen is invalid")
        return ProviderRecovery(
            self.connection,
            self.adapter,
            self.scope,
            self.generation,
            "waiting",
            0,
            now,
        )

    def answered(self, *, now: int, refused_check: int | None) -> "ProviderRecovery":
        """Check a refused scope after its source answered another lookup (#2676).

        ``refused_check`` is when the last check that did not end the refusal
        ran; the next one is due a day after it, or at once without one.
        """
        if (
            self.state != "dormant"
            or type(now) is not int
            or not 0 <= now <= MAX_TIMESTAMP
        ):
            raise ProviderRecoveryError("provider recovery answer is invalid")
        return ProviderRecovery(
            self.connection,
            self.adapter,
            self.scope,
            self.generation,
            "waiting",
            0,
            now
            if refused_check is None
            else max(now, refused_check + REFUSED_CHECK_INTERVAL),
        )

    def after_failure(
        self, *, failure: str, now: int, retry_after: int | None
    ) -> "ProviderRecovery":
        if failure not in RECOVERY_FAILURES:
            raise ProviderRecoveryError("provider recovery failure is invalid")
        if failure in DORMANT_RECOVERY_FAILURES:
            return ProviderRecovery.failed(
                connection=self.connection,
                adapter=self.adapter,
                scope=self.scope,
                generation=self.generation,
                failure=failure,
                now=now,
                retry_after=retry_after,
            )
        if failure in DEFERRED_RECOVERY_FAILURES:
            if retry_after is None or not _valid_failure_delay(failure, retry_after):
                raise ProviderRecoveryError("provider retry delay is invalid")
            return self.defer(now=now, retry_after=retry_after)
        return self.retry(now=now, retry_after=retry_after)

    def with_generation(self, generation: int, *, now: int = 0) -> "ProviderRecovery":
        if (
            type(generation) is not int
            or generation < self.generation
            or type(now) is not int
            or not 0 <= now <= MAX_TIMESTAMP
        ):
            raise ProviderRecoveryError("provider recovery generation is invalid")
        if self.state == "dormant" and generation > self.generation:
            return ProviderRecovery(
                self.connection, self.adapter, self.scope, generation, "waiting", 0, now
            )
        return ProviderRecovery(
            self.connection,
            self.adapter,
            self.scope,
            generation,
            self.state,
            self.attempt,
            self.next_eligible_at,
        )


__all__ = [
    "DEFERRED_RECOVERY_FAILURES",
    "DORMANT_RECOVERY_FAILURES",
    "MAX_RECOVERY_ATTEMPT",
    "MAX_RECOVERY_DELAY",
    "MAX_TIMESTAMP",
    "ProviderRecovery",
    "ProviderRecoveryError",
    "ProviderRecoveryJob",
    "RECOVERY_FAILURES",
    "REFUSED_CHECK_INTERVAL",
    "REFUSED_RECOVERY_FAILURES",
    "TRANSIENT_RECOVERY_FAILURES",
]
