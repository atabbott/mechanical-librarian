"""Prepare a description adviser outside write transactions, then bind its result."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol, cast

from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewerError,
    ContainedReviewRequest,
    ContainedReviewResult,
)
from mechanical_librarian.application.failure_diagnostics import (
    emit_reviewer_answer_fault,
)
from mechanical_librarian.application.review_pipeline import wait_out_contention
from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessApplicationError,
    ReviewerAccessOperations,
)
from mechanical_librarian.application.reviewer_answers import (
    ReviewerAnswerStore,
    reviewer_answer_key,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterReviewerError,
    earlier_reviewers,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_WORDINGS,
    DescriptionAdviceBinding,
    DescriptionAdviceCandidate,
    DescriptionAdviceFailure,
    DescriptionAdviceInput,
    DescriptionAdviceOutput,
    DescriptionAdviceSettings,
    DescriptionPreferences,
    DescriptionRetry,
    description_digest,
    description_document,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.review_case import ReviewCase

if TYPE_CHECKING:
    from mechanical_librarian.application.configuration import ReviewWebConfiguration
    from mechanical_librarian.application.review_pipeline import (
        PipelineAction,
        ReviewPipelineRepository,
    )


class DescriptionAdviceRepository(Protocol):
    """Attempt callbacks read staged case state on this same worker repository.

    The callback must not acquire an owner/access gate or read another store.
    Local request and passive profile checks belong to the repository transaction.
    Each step raises ``ReviewPipelineContention`` when another connection holds
    the database and nothing changed.
    """

    def begin_attempt(
        self,
        request_identity: str,
        binding: DescriptionAdviceBinding,
        engine: str,
        model: str,
        now: int,
        case_current: Callable[[], bool],
        *,
        retry: bool = False,
        reuse_only: bool = False,
    ) -> (
        tuple[str, DescriptionAdviceCandidate | None, DescriptionRetry | None] | None
    ): ...

    def start(
        self, attempt_id: str, now: int, case_current: Callable[[], bool]
    ) -> bool: ...

    def finish(
        self,
        attempt_id: str,
        candidate: DescriptionAdviceCandidate | None,
        now: int,
        case_current: Callable[[], bool],
        *,
        failure: DescriptionAdviceFailure | None = None,
    ) -> bool: ...

    def consume_pending_if_unconfigured(self, review_case_id: str) -> None: ...

    def discard_pending(self, review_case_id: str) -> None: ...


class DescriptionAdviceStore(DescriptionAdviceRepository, Protocol):
    """The advice store as the pipeline's description stages use it."""

    def bind_settings(self, settings: DescriptionAdviceSettings) -> None: ...

    def current_settings(self) -> DescriptionAdviceSettings: ...

    def read(self, review_case_id: str) -> dict[str, object] | None: ...

    def admit(
        self,
        candidate_id: str,
        expected_binding: DescriptionAdviceBinding,
        origin: str,
        idempotency_digest: str,
        now: int,
    ) -> object: ...


class DescriptionPreparationRepository(Protocol):
    """The review pipeline's repository, as its description stages read it.

    The pipeline hands each stage callback back exactly the repository the
    composition root created, so this names capabilities that object carries.
    """

    def get(self, report_id: str) -> str: ...

    def read_staged_description_preparation(
        self, action: PipelineAction
    ) -> tuple[str, str]: ...

    def description_advice_store(self) -> DescriptionAdviceStore: ...


def description_requests(
    report: MetadataReport, preferences: DescriptionPreferences
) -> tuple[ContainedReviewRequest, ...]:
    """The advice request `report` asks under these cleanup choices, then the
    same question as each earlier release worded it, newest first. Raises
    `ValueError` where the report offers nothing to advise."""
    document = description_document(
        DescriptionAdviceInput.from_report(report, preferences).model_dump()
    )
    return tuple(
        ContainedReviewRequest(wording.instruction, document, wording.output_schema)
        for wording in DESCRIPTION_WORDINGS
    )


def admit_description_reply(
    request: ContainedReviewRequest, document: object
) -> DescriptionAdviceOutput:
    """Admit a description adviser's reply to `request`, or refuse it.

    The reply must be a canonical JSON envelope of at most 65,536 bytes that
    names this request's digest beside its result. A refusal raises
    `ValueError` (a pydantic `ValidationError` among them) or
    `ContainedReviewerError`.
    """
    if type(document) is not str or len(document.encode("utf-8")) > 65536:
        raise ValueError("description result too large")
    result = ContainedReviewResult(
        document, hashlib.sha256(document.encode("utf-8")).hexdigest()
    )
    envelope = json.loads(result.document)
    if (
        type(envelope) is not dict
        or set(envelope) != {"request_sha256", "result"}
        or envelope["request_sha256"] != request.digest
    ):
        raise ValueError("description result binding mismatch")
    return DescriptionAdviceOutput.model_validate(envelope["result"])


def description_rewrite_answer_key(
    request: ContainedReviewRequest, engine: str, model: str, profile: bytes
) -> str:
    """The kept-answer key of one rewrite (ADR-0112): the request's digest,
    which binds the source texts, cleanup choices, instruction and schema,
    and the reviewer. The settings revision is not in it: any reviewer save
    moves that."""
    return reviewer_answer_key(
        "description_rewrite", {"request": request.digest}, engine, model, profile
    )


class DescriptionAdviceService:
    def __init__(
        self,
        repository: DescriptionAdviceRepository,
        access: ReviewerAccessOperations,
        settings: Callable[[], DescriptionAdviceSettings],
        clock: Callable[[], int],
        *,
        answers: ReviewerAnswerStore | None = None,
    ) -> None:
        self._repository = repository
        self._access = access
        self._settings = settings
        self._clock = clock
        self._answers = answers

    def prepare(
        self,
        report: MetadataReport,
        binding: DescriptionAdviceBinding,
        case_current: Callable[[], bool],
        *,
        retry: bool = False,
        reuse_only: bool = False,
    ) -> DescriptionAdviceCandidate | None:
        """Prepare the case's description advice.

        With `reuse_only`, as a Book matching check projects (#1355), an
        earlier attempt or candidate for the same request is reused and no new
        attempt starts, so no model request is made; a pending request is left
        in place and the library's next scan is asked for, whose ordinary
        preparation serves it (#2062). A report with nothing to advise
        removes the case's pending request, which nothing could serve.

        With an answer store, an answer kept for the same question and the
        owner's choice of reviewer is admitted as a live reply would be and no
        request is sent, whichever release asked it (ADR-0112); a refused one
        is deleted. The candidate names the wording and model that wrote it.
        The owner's Retry always asks, and its answer replaces the kept one;
        an attempt the product repeats itself uses the kept one.

        Each recorded step waits while another connection holds the database:
        an attempt left started would answer nothing until a restart (#2968).
        """
        identity = self._access.current_description_rewrite_identity()
        if identity is None:
            self._repository.consume_pending_if_unconfigured(binding.review_case_id)
            return None
        settings = self._settings()
        preferences = settings.cleanup()
        try:
            requests = description_requests(report, preferences)
        except ValueError:
            self._repository.discard_pending(binding.review_case_id)
            return None
        request = requests[0]
        revision, engine, model, profile = identity
        request_identity = description_digest(
            {
                "request": request.digest,
                "access_revision": revision,
                "engine": engine,
                "model": model,
                "profile": hashlib.sha256(profile).hexdigest(),
            }
        )

        attempt = wait_out_contention(
            lambda: self._repository.begin_attempt(
                request_identity,
                binding,
                engine,
                model,
                self._clock(),
                case_current,
                retry=retry and not reuse_only,
                reuse_only=reuse_only,
            )
        )
        if attempt is None:
            return None
        attempt_id, reused, retried = attempt
        if reused is not None:
            return reused
        if not wait_out_contention(
            lambda: self._repository.start(attempt_id, self._clock(), case_current)
        ):
            return None

        def admitted_candidate(
            document: object,
            asked: ContainedReviewRequest = request,
            wrote: tuple[str, bytes] = (model, profile),
        ) -> DescriptionAdviceCandidate:
            return DescriptionAdviceCandidate.create(
                attempt_id=attempt_id,
                request_identity=request_identity,
                request_digest=asked.digest,
                instruction_digest=hashlib.sha256(
                    asked.instruction.encode()
                ).hexdigest(),
                schema_digest=hashlib.sha256(asked.output_schema.encode()).hexdigest(),
                preferences_digest=description_digest(preferences.model_dump()),
                profile_digest=hashlib.sha256(wrote[1]).hexdigest(),
                engine=engine,
                model=wrote[0],
                access_revision=revision,
                output=admit_description_reply(asked, document),
                created_at=self._clock(),
            )

        def kept_candidate(
            answers: ReviewerAnswerStore,
        ) -> DescriptionAdviceCandidate | None:
            for asked in requests:
                for wrote in (
                    (model, profile),
                    *earlier_reviewers("description_rewrite", engine, model),
                ):
                    key = description_rewrite_answer_key(asked, engine, *wrote)
                    kept = answers.get("description_rewrite", key)
                    if kept is None:
                        continue
                    try:
                        return admitted_candidate(kept, asked, wrote)
                    except (ValueError, ContainedReviewerError):
                        answers.discard("description_rewrite", key, kept)
                        emit_reviewer_answer_fault(
                            "description_rewrite", "answer_refused"
                        )
            return None

        candidate = (
            None
            if self._answers is None or retried == "owner"
            else kept_candidate(self._answers)
        )
        failure: DescriptionAdviceFailure | None = (
            None if candidate is not None else "unavailable"
        )
        try:
            if candidate is None:
                # Refused, as access changed, unless it is still the
                # question this request was prepared for. The owner's own
                # Retry is never held by a monthly limit (ADR-0120).
                dispatch = self._access.dispatch_description_rewrite(
                    identity, owner=retried == "owner"
                )
                try:
                    # A question with no kept answer is counted for the
                    # upgrade notice once it is sent, whatever then becomes
                    # of this attempt; the owner's Try again is not (#2189),
                    # though one the product asks again itself is (#2833).
                    document = dispatch.runner(
                        profile,
                        request.instruction.encode(),
                        request.input_document.encode(),
                        request.output_schema.encode(),
                        (),
                        sent=None if retried == "owner" else dispatch.count,
                    )
                finally:
                    dispatch.close()
                failure = "invalid_output"
                candidate = admitted_candidate(document)
                if self._answers is not None:
                    self._answers.put(
                        "description_rewrite",
                        description_rewrite_answer_key(request, engine, model, profile),
                        document,
                    )
                failure = None
        except ContainedReviewerError as error:
            failure = (
                "invalid_output"
                if error.code in {"malformed_output", "response_format"}
                else "unavailable"
            )
        except OpenRouterReviewerError as error:
            # Only an unreadable answer is invalid output. An oversized answer,
            # an exhausted deadline and a data-policy or image-count refusal
            # are the provider being unavailable, within the persisted set.
            failure = (
                "invalid_output"
                if error.code == "malformed_response"
                else "unavailable"
            )
        except ReviewerAccessApplicationError as error:
            # Refused unsent, so never counted (#2189). At its daily limit
            # (#2773), at or held by the monthly limit, or while its service
            # is paused for charges it did not confirm (ADR-0120), it says so:
            # it is asked once more by itself, and there is nothing to check
            # in Settings (#2798).
            if error.code in {
                "daily_limit",
                "spending_limit",
                "spending_held",
                "unconfirmed_charges",
            }:
                failure = error.code
        except Exception:
            # Only the bounded phase/error identity enters history, never raw errors.
            candidate = None
        admitted = wait_out_contention(
            lambda: self._repository.finish(
                attempt_id,
                candidate,
                self._clock(),
                case_current,
                failure=failure,
            )
        )
        return candidate if admitted else None


def prepare_staged_description(
    pipeline_repository: ReviewPipelineRepository,
    action: PipelineAction,
    *,
    reviewer_access: ReviewerAccessOperations,
    review: ReviewWebConfiguration,
    reuse_only: bool = False,
    answers: ReviewerAnswerStore | None = None,
) -> None:
    """Prepare a staged review case's description advice, if it needs one.

    With `reuse_only` (a Book matching check, #1355) no new attempt starts,
    and the library's next scan is asked for to serve a pending request
    (#2062). A case with nothing to advise has its pending request removed.
    """
    if action.review_case_id is None:
        return
    repository = cast("DescriptionPreparationRepository", pipeline_repository)
    if action.report_id is not None:
        bound_report = MetadataReport.from_json(repository.get(action.report_id))
        if bound_report.audio is not None and not admitted_audiobook_identity(
            bound_report
        ):
            repository.description_advice_store().discard_pending(action.review_case_id)
            return
    identity = reviewer_access.current_description_rewrite_identity()
    if identity is None:
        repository.description_advice_store().consume_pending_if_unconfigured(
            action.review_case_id
        )
        return
    snapshot = repository.read_staged_description_preparation(action)
    case = ReviewCase.from_json(snapshot[0])
    report = MetadataReport.from_json(snapshot[1])
    settings = DescriptionAdviceSettings(
        remove_marketing=review.description_remove_marketing,
        remove_sales_boasts=review.description_remove_sales_boasts,
        remove_praise=review.description_remove_praise,
        automatic_application=review.description_automatic_application,
    )
    binding = DescriptionAdviceBinding(
        review_case_id=case.review_case_id,
        report_id=case.report_id,
        proposal_set_id=case.proposal_set_id,
        target_fingerprint=case.target_fingerprint,
        policy_generation=action.policy_generation or 1,
        access_revision=identity[0],
        preferences_digest=description_digest(settings.model_dump()),
    )

    def current() -> bool:
        try:
            return repository.read_staged_description_preparation(action) == snapshot
        except (ValueError, RuntimeError):
            return False

    repository.description_advice_store().bind_settings(settings)
    DescriptionAdviceService(
        repository.description_advice_store(),
        reviewer_access,
        repository.description_advice_store().current_settings,
        lambda: int(time.time()),
        answers=answers,
    ).prepare(
        report,
        binding,
        current,
        reuse_only=reuse_only,
    )


def admit_staged_description(
    pipeline_repository: ReviewPipelineRepository, action: PipelineAction
) -> None:
    """Admit a staged review case's description candidate by automatic policy."""
    if action.review_case_id is None:
        return
    repository = cast("DescriptionPreparationRepository", pipeline_repository)
    if action.report_id is not None:
        bound_report = MetadataReport.from_json(repository.get(action.report_id))
        if bound_report.audio is not None and not admitted_audiobook_identity(
            bound_report
        ):
            return
    store = repository.description_advice_store()
    advice = store.read(action.review_case_id)
    if advice is None or advice["candidate"] is None:
        return
    candidate = cast("dict[str, object]", advice["candidate"])
    binding = DescriptionAdviceBinding.model_validate(advice["binding"])
    try:
        store.admit(
            str(candidate["candidate_id"]),
            binding,
            "automatic_policy",
            description_digest(
                {
                    "candidate": candidate["candidate_id"],
                    "binding": binding.digest,
                    "origin": "automatic_policy",
                }
            ),
            int(time.time()),
        )
    except ValueError:
        # Parked, owner-final and stale results retain their immutable text.
        return
