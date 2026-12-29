"""Run one requested taste profile build outside every write transaction.

The preparation runner calls `wake` after each wake. A build is persisted as
`requested` first and marked `running` by the transaction that starts it; its
request is counted with its charge just before it is sent (ADR-0120), and the
model is called with no transaction open (#1372 S9, Q7).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, cast

from mechanical_librarian.application.cover_taste_check import (
    TASTE_CHECK_ANSWERS,
    TasteCheckOutcome,
    TasteCheckPick,
    taste_check_outcome,
    taste_check_picks,
)
from mechanical_librarian.application.cover_taste_contract import (
    TasteChargeUnknownError,
    TasteContractError,
    admit_taste_build_request,
)
from mechanical_librarian.application.cover_taste_inputs import (
    TasteDecisionSource,
    assemble_taste_inputs,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    TasteVerdict,
    admit_taste_verdict,
)
from mechanical_librarian.application.cover_taste_switching import (
    TASTE_PROTECTIONS,
    CoverTasteSwitchingRepository,
    TastePreviewWalk,
    taste_preview,
)
from mechanical_librarian.application.review_web import ReviewWebError
from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessApplicationError,
    ReviewerAccessOperations,
)
from mechanical_librarian.domain.cover_qualification_policy import (
    taste_replacement_record,
)
from mechanical_librarian.domain.cover_taste import (
    TASTE_FIRST_BUILD_DECISIONS,
    CoverTasteError,
    TasteBuildFailure,
    TasteEditAction,
    TasteProfile,
    TasteRule,
    TasteSection,
)

if TYPE_CHECKING:
    from mechanical_librarian.application.cover_taste_judge import (
        CoverTasteJudgeRepository,
    )

# The cadence reads the eligible count, so it runs at most once a minute even
# though the runner wakes every second.
_SCHEDULE_SECONDS = 60


class CoverTasteRepository(Protocol):
    def schedule(
        self, now: int, configured: bool, daily_limit: int, preparing: bool = False
    ) -> bool: ...

    def request_retry(
        self, build_id: str, now: int, daily_limit: int
    ) -> str | None: ...

    def pending(self) -> str | None: ...

    def asked_by_owner(self, build_id: str) -> bool: ...

    def refusal(self, now: int, daily_limit: int) -> TasteBuildFailure | None: ...

    def claim(
        self, build_id: str, now: int, model: str, daily_limit: int
    ) -> TasteBuildFailure | None: ...

    def fail(
        self,
        build_id: str,
        now: int,
        failure: TasteBuildFailure,
        *,
        stop_day: bool = False,
    ) -> None: ...

    def succeed(
        self,
        build_id: str,
        now: int,
        built: TasteProfile,
        record: dict[str, object],
        *,
        failure: TasteBuildFailure,
        stop_day: bool = False,
    ) -> int | TasteBuildFailure | None: ...

    def kept(self) -> tuple[tuple[TasteRule, ...], tuple[str, ...]]: ...

    def edit(
        self,
        version: int,
        action: TasteEditAction,
        number: int | None,
        section: TasteSection | None,
        text: str | None,
        now: int,
    ) -> int | None: ...

    def decisions(self) -> tuple[TasteDecisionSource, ...]: ...

    def interrupt_recovered(self, now: int) -> None: ...

    def read(self) -> dict[str, object]: ...

    def judge_read(self, now: int, daily_limit: int) -> dict[str, object]: ...

    def request_judge_retry(self, version: int, now: int) -> bool: ...

    def preview(self, protection: str) -> TastePreviewWalk: ...


class CoverTasteRetryError(RuntimeError):
    """A retry names a build that is not the latest failed one."""


class CoverTasteRepositoryOwner(Protocol):
    def cover_taste_store(self) -> CoverTasteRepository: ...

    def cover_taste_judge_store(self) -> CoverTasteJudgeRepository: ...

    def cover_taste_switching_store(self) -> CoverTasteSwitchingRepository: ...

    def close(self) -> None: ...


class CoverTasteRepositoryLease:
    """The background lane's repository: opened on its first wake and closed
    once, after the lane has drained, so no runtime generation leaks one."""

    def __init__(self, factory: Callable[[], CoverTasteRepositoryOwner]) -> None:
        self._factory = factory
        self._lock = threading.Lock()
        self._owner: CoverTasteRepositoryOwner | None = None
        self._closed = False

    def _opened(self) -> CoverTasteRepositoryOwner:
        with self._lock:
            if self._closed:
                raise RuntimeError("the taste repository is closed")
            if self._owner is None:
                self._owner = self._factory()
            return self._owner

    def store(self) -> CoverTasteRepository:
        return self._opened().cover_taste_store()

    def judge_store(self) -> CoverTasteJudgeRepository:
        return self._opened().cover_taste_judge_store()

    def switching_store(self) -> CoverTasteSwitchingRepository:
        return self._opened().cover_taste_switching_store()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            owner, self._owner = self._owner, None
        if owner is not None:
            owner.close()


class CoverTasteBuildService:
    def __init__(
        self,
        repository: Callable[[], CoverTasteRepository],
        access: ReviewerAccessOperations,
        read_preview: Callable[[str], bytes],
        *,
        daily_limit: int,
        judge_daily_limit: int = 5_000,
        clock: Callable[[], int] = lambda: int(time.time()),
    ) -> None:
        self._repository = repository
        self._access = access
        self._read_preview = read_preview
        self._daily_limit = daily_limit
        self._judge_daily_limit = judge_daily_limit
        self._clock = clock
        self._scheduled_at: int | None = None
        self._recovered = False

    def read(self) -> dict[str, object]:
        """The stored build and version facts, whether the task is configured,
        and the daily limit the owner reads; then the same of the judge that
        suggests switches, and the suggestions the owner confirmed."""
        repository = self._repository()
        judge = repository.judge_read(self._clock(), self._judge_daily_limit)
        return {
            **repository.read(),
            "configured": self._access.current_taste_build_model() is not None,
            "daily_limit": self._daily_limit,
            "confirmed": judge.pop("confirmed"),
            "automatic_available": taste_replacement_record() is not None,
            "judge": {
                **judge,
                "configured": self._access.current_taste_judge_model() is not None,
                "daily_limit": self._judge_daily_limit,
            },
        }

    def preview(self, protection: str) -> dict[str, object]:
        """What Switching Automatic would switch under `protection`, from
        what the judge has stored (K7); raises `ReviewWebError` with no
        profile."""
        if protection not in TASTE_PROTECTIONS:
            raise ReviewWebError("request")
        return taste_preview(self._repository().preview(protection))

    def retry_judge(self, version: int) -> None:
        """Ask again for each work whose check failed under `version`, the
        version in use; each counts against the judge's ceiling when sent."""
        if not self._repository().request_judge_retry(version, self._clock()):
            raise CoverTasteRetryError("taste profile version is not in use")

    def retry(self, build_id: str) -> None:
        """Request the owner's Try again; it counts against the ceiling when sent."""
        if (
            self._repository().request_retry(build_id, self._clock(), self._daily_limit)
            is None
        ):
            raise CoverTasteRetryError("taste build is not retryable")

    def edit(
        self,
        version: int,
        action: TasteEditAction,
        number: int | None,
        section: TasteSection | None,
        text: str | None,
    ) -> None:
        """Save one owner edit as a new version at once; raises `TasteEditError`."""
        self._repository().edit(version, action, number, section, text, self._clock())

    def wake(
        self,
        now: int,
        changed: Callable[[], object] = lambda: None,
        preparing: bool = False,
    ) -> bool:
        """Schedule and run due builds; only the preparation runner calls it,
        and says while books are waiting that it is `preparing`.

        `changed` tells an open Covers → Taste profile to read again. It is
        called before a build runs, so the view shows it in flight and polls,
        and again when the build has ended, even one that raised. Returns
        whether a build was scheduled or ran.
        """
        repository = self._repository()
        if not self._recovered:
            # Builds run only inside `wake`, so a build still running before
            # this process's first wake was left by an earlier process.
            repository.interrupt_recovered(now)
            self._recovered = True
        scheduled = False
        if self._scheduled_at is None or now - self._scheduled_at >= _SCHEDULE_SECONDS:
            self._scheduled_at = now
            scheduled = repository.schedule(
                now,
                self._access.current_taste_build_model() is not None,
                self._daily_limit,
                preparing,
            )
        build_id = repository.pending()
        if scheduled or build_id is not None:
            changed()
        if build_id is not None:
            try:
                self._run(repository, build_id)
            finally:
                changed()
        return scheduled or build_id is not None

    def _run(self, repository: CoverTasteRepository, build_id: str) -> None:
        try:
            owner = repository.asked_by_owner(build_id)
            model, profile, client = self._access.open_taste_build(owner=owner)
        except ReviewerAccessApplicationError as error:
            _end(
                repository,
                build_id,
                self._clock(),
                "unconfigured"
                if error.code in {"not_configured", "credential_unavailable"}
                else "unavailable",
            )
            return
        except Exception:
            # Nothing was sent; a build left `requested` would rerun every wake.
            _end(repository, build_id, self._clock(), "unavailable")
            raise
        # What a lost write ends the build as: before `claim` nothing was sent
        # or counted; after it, the request may be counted and charged.
        failure: TasteBuildFailure = "unavailable"
        stop_day = False
        try:
            kept, removed = repository.kept()
            decisions = repository.decisions()
            inputs = assemble_taste_inputs(
                decisions, self._read_preview, kept=kept, left_out=removed
            )
            # Dropped previews can leave fewer decisions than a build is due
            # on; no profile was measured from fewer picks (ADR-0095), so
            # such a build ends before anything is sent or counted.
            if (
                inputs is not None
                and cast(int, inputs.record["included"]) < TASTE_FIRST_BUILD_DECISIONS
            ):
                inputs = None
            request = (
                None
                if inputs is None
                else admit_taste_build_request(inputs.packet_document, inputs.images)
            )
            if inputs is None or request is None:
                repository.fail(build_id, self._clock(), "unavailable")
                return
            picks = taste_check_picks(decisions, self._read_preview)
            refusal = self._check_refusal(repository, picks, owner)
            if refusal is not None:
                repository.fail(build_id, self._clock(), refusal)
                return
            picks = picks[: self._judge_daily_limit]
            if repository.claim(build_id, self._clock(), model, self._daily_limit):
                return
            # From here a request may have reached the provider (#1372 S9).
            failure = "unknown_charge"
            stop_day = True
            try:
                reply = client.run_taste_build(profile, request)
            except TasteChargeUnknownError:
                repository.fail(
                    build_id, self._clock(), "unknown_charge", stop_day=True
                )
                return
            except ReviewerAccessApplicationError as error:
                # Refused as its charge opened, so nothing was sent: at the
                # ceiling, or while another question is its paused
                # service's check (#2817).
                failure = "ceiling" if error.code == "daily_limit" else "unavailable"
                stop_day = False
                repository.fail(build_id, self._clock(), failure)
                return
            except Exception:  # noqa: BLE001 - every other outcome sent no profile
                failure = "unavailable"
                stop_day = False
                repository.fail(build_id, self._clock(), "unavailable")
                return
            # A reply arrived; without usage its charge is unknown (S9).
            if reply.usage_reported:
                failure = "unavailable"
                stop_day = False
            try:
                admitted = (
                    None
                    if reply.result is None
                    else TasteProfile.from_output(reply.result)
                )
            except CoverTasteError:
                admitted = None
            if admitted is None:
                # An unusable reply is `invalid_output`; one without usage
                # stops the day as `unknown_charge` instead (S7, S9).
                if reply.usage_reported:
                    failure = "invalid_output"
                repository.fail(build_id, self._clock(), failure, stop_day=stop_day)
                return
            try:
                # No rule of its own beside the owner's: the merge decides.
                agrees = (
                    not admitted.rules
                    or self._checked(admitted, picks, owner) == "agrees"
                )
            except TasteChargeUnknownError:
                # Ended here, so a write refused once is tried once more below.
                failure, stop_day, agrees = "unknown_charge", True, False
            except ReviewerAccessApplicationError as error:
                # A question was refused unsent, so the rest would be too.
                agrees = False
                if not stop_day and error.code == "daily_limit":
                    failure = "ceiling"
            if not agrees:
                # The profile goes against most of the owner's picks, or too
                # few answers came to tell, so the version in use stays.
                repository.fail(build_id, self._clock(), failure, stop_day=stop_day)
                return
            # The merge with the owner's rules happens as the version is
            # written; one over a bound ends the build as the unusable reply
            # above would (S7).
            repository.succeed(
                build_id,
                self._clock(),
                admitted,
                inputs.record,
                failure="invalid_output" if reply.usage_reported else "unknown_charge",
                stop_day=stop_day,
            )
        except TasteContractError:
            # The sealed inputs failed admission before anything was claimed.
            _end(repository, build_id, self._clock(), "unavailable")
        except Exception:
            # A failed write or an unexpected fault never leaves the build
            # `requested` (rerun every wake) or `running` (shown as writing
            # until a restart): it ends once, best effort.
            _end(repository, build_id, self._clock(), failure, stop_day=stop_day)
            raise
        finally:
            client.close()

    def _check_refusal(
        self,
        repository: CoverTasteRepository,
        picks: tuple[TasteCheckPick, ...],
        owner: bool,
    ) -> TasteBuildFailure | None:
        """Why the check of a new profile on `picks` could not be asked today,
        read before the profile is paid for: the judge's day is stopped or has
        no room for its questions, its limit allows fewer than the check
        needs, or its service is paused or out of reach."""
        if not picks:
            return None
        questions = min(len(picks), self._judge_daily_limit)
        if questions < min(len(picks), TASTE_CHECK_ANSWERS):
            return "ceiling"
        room = self._judge_daily_limit - questions + 1
        stopped = repository.judge_read(self._clock(), room)["stopped"]
        if stopped is not None:
            return cast("TasteBuildFailure", stopped)
        try:
            *_, client = self._access.open_taste_judge(
                cleared=True, check=True, owner=owner
            )
        except ReviewerAccessApplicationError:
            return "unavailable"
        client.close()
        return None

    def _checked(
        self, profile: TasteProfile, picks: tuple[TasteCheckPick, ...], owner: bool
    ) -> TasteCheckOutcome:
        """Whether the judge, reading only the new rules, ends on the covers
        the owner chose; raises when a question's charge is unknown, or when
        one is refused before it is sent."""
        verdicts: list[TasteVerdict | None] = []
        for pick in picks:
            client = None
            try:
                request = pick.request(profile)
                _engine, _model, posture, client = self._access.open_taste_judge(
                    cleared=True, check=True, owner=owner
                )
                reply = client.run_taste_judge(posture, request)
                if not reply.usage_reported:
                    # Its charge is unknown, as a build's would be (S9).
                    raise TasteChargeUnknownError
                verdicts.append(admit_taste_verdict(request, reply.text))
            except (TasteChargeUnknownError, ReviewerAccessApplicationError):
                raise
            except Exception:  # noqa: BLE001 - every other outcome answered nothing
                verdicts.append(None)
            finally:
                if client is not None:
                    client.close()
            if len(picks) - verdicts.count(None) < TASTE_CHECK_ANSWERS <= len(picks):
                return "unanswered"
        return taste_check_outcome(picks, verdicts)


def _end(
    repository: CoverTasteRepository,
    build_id: str,
    now: int,
    failure: TasteBuildFailure,
    *,
    stop_day: bool = False,
) -> None:
    """End a build as `failure`; a second fault leaves it for restart recovery."""
    try:
        repository.fail(build_id, now, failure, stop_day=stop_day)
    except Exception:  # noqa: BLE001 - the original fault is the one raised
        pass


__all__ = ["CoverTasteBuildService", "CoverTasteRepository", "CoverTasteRetryError"]
