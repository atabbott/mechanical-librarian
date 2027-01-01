"""Owner-managed reviewer authority, status, and exact-one-engine dispatch."""

from __future__ import annotations

import calendar
import hashlib
import time
from collections import deque
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from functools import lru_cache
from importlib.resources import files
from threading import RLock
from typing import (
    Annotated,
    Final,
    Literal,
    Protocol,
    cast,
    runtime_checkable,
)

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr

from mechanical_librarian.application.cover_taste_check import TASTE_CHECK_PICKS
from mechanical_librarian.application.cover_taste_contract import (
    AdmittedTasteBuildRequest,
    TasteBuildReply,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeReply,
)
from mechanical_librarian.application.reviewer_answers import ReviewerAnswerTask
from mechanical_librarian.application.reviewer_contracts import (
    CREDIT_REFUSALS,
    OpenRouterAccountStatus,
    OpenRouterPublicFailure,
    OpenRouterReviewerError,
    QuestionCharge,
    ReviewerDispatch,
    ReviewerStatus,
    ReviewerStatusReason,
    lab_profile,
    openrouter_cover_profile,
    openrouter_profile,
    openrouter_taste_judge_profile,
    openrouter_taste_profile,
)
from mechanical_librarian.application.reviewer_model_families import (
    FAMILY_ENGINES,
    FamilyPrices,
    LongPromptPrices,
    TileImageTokens,
    UnknownImageTokens,
    family_entry,
    model_families,
)
from mechanical_librarian.application.reviewer_spending_estimates import (
    ModelPrices,
    Waiting,
    catalogue,
    estimate,
    fits,
    lab_prices,
    per_question,
    stand_in,
)
from mechanical_librarian.domain.reviewer_access import (
    _OPENROUTER_MODEL_ID,
    AnthropicTaskSelection,
    CoverModelMetadata,
    DescriptionModelMetadata,
    LabEngine,
    LabTaskSelection,
    ModelFamily,
    OpenAITaskSelection,
    OpenRouterTaskSelection,
    ReviewerAccessDocument,
    ReviewerEngine,
    ReviewerTask,
    ReviewerTaskSelection,
)
from mechanical_librarian.domain.reviewer_cost import (
    REVIEWER_COST_EVIDENCE_SCHEMA,
    ReviewerCostEstimate,
    ReviewerCostEvidence,
)
from mechanical_librarian.domain.validation import credential

ReviewerAccessViewSchemaVersion = Literal["reviewer-access-view-v8"]
REVIEWER_ACCESS_VIEW_SCHEMA: Final[ReviewerAccessViewSchemaVersion] = (
    "reviewer-access-view-v8"
)
ReviewerLabAccessViewSchemaVersion = Literal["reviewer-lab-access-view-v2"]
REVIEWER_LAB_ACCESS_VIEW_SCHEMA: Final[ReviewerLabAccessViewSchemaVersion] = (
    "reviewer-lab-access-view-v2"
)
_TASKS: Final[tuple[ReviewerTask, ...]] = (
    "cover_observation",
    "description_rewrite",
    "cover_taste_build",
    "cover_taste_judge",
)
# Each task's saved catalogue metadata, which only an OpenRouter selection of
# exactly that model may carry.
_METADATA: Final[dict[ReviewerTask, str]] = {
    "cover_observation": "cover_metadata",
    "description_rewrite": "description_metadata",
    "cover_taste_build": "taste_metadata",
    "cover_taste_judge": "judge_metadata",
}
# The measured default for taste profile builds (#1372 R5).
TASTE_RECOMMENDED_MODEL: Final = "anthropic/claude-sonnet-5.5"
# The measured default for every other task (ADR-0062's comparison).
OPENROUTER_RECOMMENDED_MODEL: Final = "openai/gpt-6-luna"
# The family measured for each task, by the same model through OpenRouter
# (ADR-0109 s3); an unmeasured pair is never recommended.
LAB_RECOMMENDATIONS: Final[dict[ReviewerTask, ModelFamily]] = {
    "cover_observation": "gpt_luna",
    "description_rewrite": "gpt_luna",
    "cover_taste_build": "claude_sonnet",
    "cover_taste_judge": "gpt_luna",
}
# What setup's one key points all four tasks at: a lab's preset family, or
# OpenRouter's measured model for each task.
_SETUP_FAMILIES: Final[dict[LabEngine, ModelFamily]] = {
    "anthropic": "claude_sonnet",
    "openai": "gpt_luna",
}


_OPENAI_KEY_MARK: Final = "T3BlbkFJ"


def recognised_engine(api_key: str) -> ReviewerEngine | None:
    """The service a pasted key is for, from its prefix alone (setup only)."""
    if api_key.startswith("sk-ant-"):
        return "anthropic"
    if api_key.startswith("sk-or-"):
        return "openrouter"
    # Other services issue `sk-` keys too, so a bare `sk-` is not enough to
    # send a key to OpenAI. Every OpenAI key format (project, service
    # account, admin and the older user keys) carries `T3BlbkFJ`, the
    # base64 of "OpenAI".
    if api_key.startswith("sk-") and _OPENAI_KEY_MARK in api_key:
        return "openai"
    return None


ReviewerAccessFailure = Literal[
    "not_configured",
    "key_unrecognised",
    "credential_unavailable",
    "access_changed",
    OpenRouterPublicFailure,
    "reviewer_access_invalid",
    # A question refused unsent at its task's daily limit (#2773).
    "daily_limit",
    # A service paused after 3 questions in a row whose cost it did not
    # confirm, a question refused unsent at the monthly limit, and one held
    # while a monthly limit is set and no read may ask (ADR-0120).
    "unconfirmed_charges",
    "spending_limit",
    "spending_held",
]


class ReviewerAccessApplicationError(RuntimeError):
    """Value-free owner-facing reviewer-access refusal."""

    def __init__(
        self,
        code: ReviewerAccessFailure,
        identity: tuple[int, str, str, bytes] | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.identity = identity


class ReviewerAccessRepositoryError(RuntimeError):
    """Value-free persistence contract failure."""


class ReviewerAccessBusyError(ReviewerAccessRepositoryError):
    """Another connection held the database, and nothing changed (#2968)."""


CreditRefusal = Literal["quota_exhausted", "spend_limit_reached"]
# Why a service is paused: it refused for credit, or, while a monthly limit
# is set, did not confirm what 3 different questions in a row cost (ADR-0120
# decision 10).
HoldReason = CreditRefusal | Literal["unconfirmed_charges"]


@dataclass(frozen=True, slots=True)
class ReviewerHold:
    """A service paused for every task after it refused for credit or a
    spending limit (#2279), or left its charges unconfirmed: how many checks
    it has refused, and when the next question may go through."""

    engine: ReviewerEngine
    reason: HoldReason
    refusals: int
    next_check_at: int


# The tasks whose requests are counted toward a daily limit just before each
# is sent (#2773, ADR-0120): every reviewer task.
LimitedTask = ReviewerTask
# Why a question is refused unsent as it would be sent: held while a monthly
# limit is set and no read may ask, its task's daily limit, the pause of its
# service while the check is not due (#2279), or the monthly limit
# (ADR-0120).
QuestionRefusal = Literal[
    "spending_held",
    "daily_limit",
    "quota_exhausted",
    "spend_limit_reached",
    "unconfirmed_charges",
    "spending_limit",
]


@dataclass(frozen=True, slots=True)
class OpenedQuestion:
    """A question counted with its charge open, and whether it took its
    paused service's check (ADR-0120)."""

    charge_id: int
    checked: bool


@dataclass(frozen=True, slots=True)
class SpendingLimit:
    """The monthly limit in whole US dollars, None for none, and its revision,
    0 before any was set (ADR-0120)."""

    limit: int | None
    revision: int


@dataclass(frozen=True, slots=True)
class SpendingMonth:
    """The UTC month's figures, in nanodollars, and where the limit stands
    (ADR-0120): what the month used, settled and open; what of it the services
    did not confirm; the questions to a model that lists no price; the first
    refusal for not fitting and the largest question refused as more than the
    whole limit, each under this month and limit revision; while preparation
    is busy and has sent one, its read's questions and cost; and the task,
    service and model of each last lookup that listed no usable price."""

    limit: SpendingLimit
    month: str
    used: int
    unconfirmed_questions: int
    unconfirmed: int
    unpriced_questions: int
    reached_at: int | None
    too_large: int | None
    left_out: int
    read: tuple[int, int] | None
    unpriced: frozenset[tuple[LimitedTask, ReviewerEngine, str]]


# A question's task, service and model, as the month's totals and the
# largest worst case are kept (ADR-0120).
type SpendingKey = tuple[LimitedTask, ReviewerEngine, str]
# How a weighing settles the group: it waits, everything goes out, or all
# but what a release without a press leaves out (ADR-0120 S9).
type SpendingRelease = Literal["none", "all", "fitting"]


@dataclass(frozen=True, slots=True)
class SpendingGroup:
    """The questions held for a read's end or left out at the monthly
    limit, as one background wake finds them (ADR-0120 S8 and S9).

    ``members`` and ``excluded`` count covers and descriptions: those a
    release without a press asks, and those it leaves out, refused at the
    limit since the last such release. ``evaluated`` is the month, limit
    revision and limit last weighed; ``ended`` whether a read ended at this
    wake; ``answer`` the owner's answer while it is valid, and ``pressed``
    whether it was the press. ``settled`` holds each task, service and
    model's counted amount and priced questions over every month, and
    ``bounds`` each largest worst case opened, for the estimate; ``marker``
    what the store reads, at a few rows, to tell whether any of it moved."""

    limit: SpendingLimit
    month: str
    used: int
    evaluated: tuple[str, int, int | None] | None
    ended: bool
    busy: bool
    asking: bool
    members: tuple[int, int]
    excluded: tuple[int, int]
    held: int
    reached: bool
    answer: Literal["ask", "without"] | None
    pressed: bool
    works: int
    settled: dict[SpendingKey, tuple[int, int]]
    bounds: dict[SpendingKey, int | None]
    marker: tuple[object, ...]

    @property
    def token(self) -> tuple[object, ...]:
        """What a release re-reads in its own transaction: it releases only
        while the limit, the month and the group are as they were weighed."""
        return (self.limit.revision, self.month, self.members, self.excluded)


@dataclass(frozen=True, slots=True)
class ReviewerDailyLimit:
    """A limited task's day that refused a request: how many it sent, and
    when the first was refused (#2773)."""

    task: LimitedTask
    requests: int
    reached_at: int


class ReviewerAccessRepository(Protocol):
    def read(self) -> tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]: ...

    def snapshot(self) -> tuple[ReviewerAccessDocument, dict[ReviewerEngine, str]]: ...

    def revision_is_current(self, revision: int) -> bool: ...

    def replace(
        self,
        document: ReviewerAccessDocument,
        expected_revision: int,
        secret: tuple[ReviewerEngine, str] | None = None,
        clear: ReviewerEngine | None = None,
    ) -> tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]: ...

    def count_reviewer_request(self, task: ReviewerAnswerTask) -> None: ...
    # The pauses (#2279), each bound to the access revision it was refused
    # at: one at any other revision is no pause.
    def holds(self) -> tuple[ReviewerHold, ...]: ...

    def cover_check_at(
        self,
        revision: int,
        engine: ReviewerEngine,
        now: int,
        libraries: Collection[tuple[str, str]] | None,
    ) -> int | None: ...

    def record_refusal(
        self,
        engine: ReviewerEngine,
        reason: CreditRefusal,
        revision: int,
        now: int,
        *,
        checked: bool,
    ) -> None: ...

    def release_hold(
        self,
        engine: ReviewerEngine,
        revision: int,
        now: int,
        *,
        confirmed: bool = True,
    ) -> bool: ...

    # The daily limits (#2773), per task and UTC day, in the ledger.
    def at_limit(self, task: LimitedTask, now: int, limit: int) -> bool: ...

    def limits_reached(self, now: int) -> tuple[ReviewerDailyLimit, ...]: ...

    def resume_limited_descriptions(self, now: int) -> bool: ...

    # What each question costs (ADR-0120), in the ledger.
    def open_question(
        self,
        task: LimitedTask,
        engine: ReviewerEngine,
        model: str,
        revision: int,
        now: int,
        limit: int,
        worst_case: int | None,
        *,
        early: bool,
        exempt: bool = False,
    ) -> OpenedQuestion | QuestionRefusal: ...

    def settle_question(
        self,
        charge_id: int,
        cost: int | None,
        *,
        question: str | None = None,
        now: int | None = None,
        checked: bool = False,
    ) -> bool | None: ...

    def release_question(self, charge_id: int) -> None: ...

    def settle_open_charges(self) -> None: ...

    # The monthly limit (ADR-0120), in the ledger, and where it stands.
    def spending_limit(self) -> SpendingLimit: ...

    def set_spending_limit(
        self, limit: int | None, expected_revision: int, now: int
    ) -> SpendingMonth: ...

    def spending_held(self, task: LimitedTask) -> bool: ...

    def spending_used_up(self, now: int) -> bool: ...

    def spending_month(self, now: int) -> SpendingMonth: ...

    # Asking first (ADR-0120 S8 and S9), derived beside the ledger answer.
    def spending_wake(self, now: int, weighed: object) -> SpendingGroup | None: ...

    def spending_group(self, now: int) -> SpendingGroup: ...

    def settle_spending_group(
        self, now: int, token: tuple[object, ...], release: SpendingRelease
    ) -> tuple[object, ...] | None: ...

    def press_spending(
        self, expected_revision: int, now: int
    ) -> tuple[SpendingMonth, tuple[object, ...]]: ...

    def answer_spending(self, answer: Literal["ask", "without"], now: int) -> None: ...


class OpenRouterClient(Protocol):
    def run_description(
        self,
        profile: bytes,
        instruction: bytes,
        packet: bytes,
        schema: bytes,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str: ...

    def probe(self) -> OpenRouterAccountStatus: ...

    def probe_description(self) -> OpenRouterAccountStatus: ...

    def run(
        self,
        profile: bytes,
        instruction: bytes,
        packet: bytes,
        schema: bytes,
        images: tuple[tuple[str, str, bytes], ...],
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str: ...

    def close(self) -> None: ...


class LabClient(Protocol):
    """One lab adapter for one pinned model (ADR-0109 s4)."""

    def check(self) -> None: ...

    def run(
        self,
        profile: bytes,
        instruction: bytes,
        packet: bytes,
        schema: bytes,
        images: tuple[tuple[str, str, bytes], ...],
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str: ...

    def run_description(
        self,
        profile: bytes,
        instruction: bytes,
        packet: bytes,
        schema: bytes,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str: ...

    def close(self) -> None: ...


@runtime_checkable
class TasteBuildClient(Protocol):
    """What a taste build needs from the selected engine's client (#1372)."""

    def run_taste_build(
        self,
        profile: bytes,
        request: AdmittedTasteBuildRequest,
        *,
        charge: QuestionCharge,
    ) -> TasteBuildReply: ...

    def close(self) -> None: ...


@runtime_checkable
class TasteJudgeClient(Protocol):
    """What a taste judgement needs from the selected engine's client (#1372 PR 4)."""

    def run_taste_judge(
        self,
        profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> TasteJudgeReply: ...

    def close(self) -> None: ...


def question_digest(
    task: ReviewerTask,
    instruction: bytes,
    packet: bytes,
    schema: bytes,
    images: tuple[bytes, ...],
) -> str:
    """What makes two questions the same, for a run of unconfirmed charges
    (ADR-0120 decision 10): its task, instruction, packet and schema, and
    each image's digest, never kept with a charge."""
    digest = hashlib.sha256()
    for part in (
        task.encode("ascii"),
        instruction,
        packet,
        schema,
        *(hashlib.sha256(image).digest() for image in images),
    ):
        digest.update(len(part).to_bytes(8, "big"))
        digest.update(part)
    return digest.hexdigest()


class _QuestionCharge:
    """One question's charge, bound to its task, identity and whether it may
    go early (ADR-0120). Opened once; settled or released at most once,
    never raising. Whether it took a paused service's check, and whether the
    service confirmed its cost, are read when the answer is recorded; its
    ``question`` digest, set before it is asked, goes with its settlement."""

    def __init__(
        self,
        identity: tuple[int, str, str, bytes],
        opening: Callable[[int | None, bool], OpenedQuestion | QuestionRefusal],
        closing: Callable[[int, int | None, bool, str | None, bool], bool | None],
        *,
        exempt: bool,
    ) -> None:
        self._identity = identity
        # Not held by a monthly limit: the owner's own question, a taste
        # build or a judgement the application cleared (ADR-0120 S11).
        self.exempt = exempt
        self._opening = opening
        self._closing = closing
        self._charge_id: int | None = None
        self._opened = False
        self.checked = False
        self.question: str | None = None
        self.confirmed: bool | None = None

    def open(self, worst_case: int | None) -> None:
        if self._opened:
            raise ReviewerAccessApplicationError(
                "reviewer_access_invalid", self._identity
            )
        self._opened = True
        try:
            opened = self._opening(worst_case, self.exempt)
        except Exception:
            raise ReviewerAccessApplicationError(
                "reviewer_access_invalid", self._identity
            ) from None
        if not isinstance(opened, OpenedQuestion):
            raise ReviewerAccessApplicationError(opened, self._identity)
        self._charge_id, self.checked = opened.charge_id, opened.checked

    def settle(self, cost: int | None) -> None:
        # The store's own reading, made once as it settles; unknown when
        # the settlement failed, and never counted as confirmed.
        if self._charge_id is not None:
            self.confirmed = self._close(cost, settled=True) is True
        else:
            self._close(cost, settled=True)

    def release(self) -> None:
        self._close(None, settled=False)

    def _close(self, cost: int | None, *, settled: bool) -> bool | None:
        charge_id, self._charge_id = self._charge_id, None
        if charge_id is None:
            return None
        return self._closing(charge_id, cost, settled, self.question, self.checked)


class TasteQuestion:
    """One opened taste client, whose credit refusal pauses its service and
    whose answer ends the pause, as any question's does (#2817). Its charge
    counts it toward its task's daily limit as it is sent (ADR-0120)."""

    def __init__(
        self,
        client: TasteBuildClient | TasteJudgeClient,
        charge: _QuestionCharge,
        settled: Callable[[_QuestionCharge, Callable[[], object]], object],
    ) -> None:
        self._client = client
        self._charge = charge
        self._settled = settled

    def run_taste_build(
        self, profile: bytes, request: AdmittedTasteBuildRequest
    ) -> TasteBuildReply:
        client = cast("TasteBuildClient", self._client)
        self._charge.question = _admitted_digest("cover_taste_build", request)
        return cast(
            "TasteBuildReply",
            self._settled(
                self._charge,
                lambda: client.run_taste_build(profile, request, charge=self._charge),
            ),
        )

    def run_taste_judge(
        self,
        profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        sent: Callable[[], object] | None = None,
        owner: bool = False,
    ) -> TasteJudgeReply:
        """The judgement; the owner's own Try again is never held by a
        monthly limit (ADR-0120 S11)."""
        client = cast("TasteJudgeClient", self._client)
        self._charge.question = _admitted_digest("cover_taste_judge", request)
        self._charge.exempt = self._charge.exempt or owner
        return cast(
            "TasteJudgeReply",
            self._settled(
                self._charge,
                lambda: client.run_taste_judge(
                    profile, request, charge=self._charge, sent=sent
                ),
            ),
        )

    def close(self) -> None:
        self._client.close()


def _admitted_digest(
    task: ReviewerTask,
    request: AdmittedTasteBuildRequest | AdmittedTasteJudgeRequest,
) -> str:
    return question_digest(
        task,
        request.instruction.encode("utf-8"),
        request.packet_document.encode("utf-8"),
        request.output_schema.encode("utf-8"),
        tuple(image for _reference, image in request.images),
    )


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


# A catalogue model id in the browser's openRouterModel grammar. The views
# below are built per read and never stored, so the pattern binds only the
# response; the persisted selection keeps the domain's own OpenRouterModelId.
_OpenRouterModel = Annotated[StrictStr, Field(pattern=_OPENROUTER_MODEL_ID.pattern)]


class ReviewerEngineStatus(_Closed):
    engine: Literal["openrouter"]
    state: ReviewerStatus
    reason: ReviewerStatusReason | None = None
    model: StrictStr | None = None
    tier: Literal["free", "paid"] | None = None


class OpenRouterRecommendation(_Closed):
    model: _OpenRouterModel
    tier: Literal["free", "paid"]
    qualified: Literal[False] = False
    evidence: Literal["catalogue_capability_only"] = "catalogue_capability_only"
    requests_per_minute: Annotated[StrictInt, Field(ge=1)] | None = None
    requests_per_day: StrictStr | None = None


class ReviewerCostView(_Closed):
    """The measured cost rows the page shows.

    The packaged evidence document's version stays with the document, so a
    move of it changes nothing the browser reads (#1847).
    """

    models: tuple[ReviewerCostEstimate, ...] = Field(max_length=100)


def _cost_evidence() -> ReviewerCostView:
    payload = (
        files("mechanical_librarian")
        .joinpath(f"resources/{REVIEWER_COST_EVIDENCE_SCHEMA}.json")
        .read_bytes()
    )
    if len(payload) > 262144:
        raise ValueError("reviewer cost evidence is oversized")
    evidence = ReviewerCostEvidence.model_validate_json(payload)
    return ReviewerCostView(models=evidence.models)


@lru_cache(maxsize=1)
def _evidence() -> tuple[ReviewerCostEstimate, ...]:
    """The release's measured rows, read once for the estimates."""
    return _cost_evidence().models


class ReviewerAccessView(_Closed):
    schema_version: ReviewerAccessViewSchemaVersion = REVIEWER_ACCESS_VIEW_SCHEMA
    cost_evidence: ReviewerCostView = Field(default_factory=_cost_evidence)
    revision: StrictInt
    # A stored Codex selection reads as no selection (ADR-0109).
    mapping: OpenRouterTaskSelection | None
    description_mapping: OpenRouterTaskSelection | None = None
    description_metadata: DescriptionModelMetadata | None = None
    cover_metadata: CoverModelMetadata | None = None
    taste_mapping: OpenRouterTaskSelection | None = None
    taste_metadata: CoverModelMetadata | None = None
    taste_daily_requests: Annotated[StrictInt, Field(ge=1, le=100)] = 8
    taste_recommendations: tuple[_OpenRouterModel, ...] = (TASTE_RECOMMENDED_MODEL,)
    judge_mapping: OpenRouterTaskSelection | None = None
    judge_metadata: CoverModelMetadata | None = None
    judge_daily_requests: Annotated[StrictInt, Field(ge=1, le=50_000)] = 5_000
    # The daily limits on cover comparisons and description rewrites (#2773).
    cover_daily_requests: Annotated[StrictInt, Field(ge=1, le=50_000)] = 5_000
    description_daily_requests: Annotated[StrictInt, Field(ge=1, le=50_000)] = 5_000
    # The measured judge (#1372 issue contract Q4, settled R5): the cover
    # reviewer's measured model.
    judge_recommendations: tuple[_OpenRouterModel, ...] = (
        OPENROUTER_RECOMMENDED_MODEL,
    )
    description: ReviewerEngineStatus | None = None
    openrouter_key_configured: StrictBool
    openrouter: ReviewerEngineStatus
    recommendations: tuple[_OpenRouterModel, ...] = (OPENROUTER_RECOMMENDED_MODEL,)
    candidates: tuple[OpenRouterRecommendation, ...] = (
        OpenRouterRecommendation(
            model="dots-studio/dots-3-note-preview:free",
            tier="free",
            requests_per_minute=20,
            requests_per_day="50 before $10 lifetime purchases; 1000 after",
        ),
    )
    free_tier_caveat: StrictStr = (
        "OpenRouter limits free models to 20 requests a minute and 50 a day, "
        "or 1,000 a day once you have bought $10 of credits."
    )
    data_use_caveat: StrictStr = (
        "Cover requests go only to OpenRouter providers that do not collect request "
        "data. Those providers may still keep requests for a time, so read their data "
        "policies before you choose a model."
    )


class LabFamilyView(_Closed):
    """One family of the pinned table, as the owner chooses from it."""

    family: ModelFamily
    engine: LabEngine
    model: StrictStr
    prices: FamilyPrices
    # The day the table's prices were last checked (ADR-0120 decision 7).
    prices_checked: Annotated[StrictStr, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    long_prompt: LongPromptPrices | None
    image_tokens: TileImageTokens | UnknownImageTokens = Field(discriminator="kind")


class LabKeysView(_Closed):
    anthropic: StrictBool
    openai: StrictBool
    openrouter: StrictBool


class LabMappingsView(_Closed):
    """Each task's lab selection; a task off or on OpenRouter reads null."""

    cover_observation: LabTaskSelection | None
    description_rewrite: LabTaskSelection | None
    cover_taste_build: LabTaskSelection | None
    cover_taste_judge: LabTaskSelection | None


class LabRecommendationsView(_Closed):
    """Each task's measured family, or null when none is measured."""

    cover_observation: ModelFamily | None
    description_rewrite: ModelFamily | None
    cover_taste_build: ModelFamily | None
    cover_taste_judge: ModelFamily | None


class ReviewerLabAccessView(_Closed):
    """Direct lab access, read without any network call (ADR-0109)."""

    schema_version: ReviewerLabAccessViewSchemaVersion = REVIEWER_LAB_ACCESS_VIEW_SCHEMA
    revision: StrictInt
    keys_configured: LabKeysView
    mappings: LabMappingsView
    families: tuple[LabFamilyView, ...] = Field(max_length=6)
    recommendations: LabRecommendationsView = LabRecommendationsView(
        **LAB_RECOMMENDATIONS
    )


_Amount = Annotated[StrictInt, Field(ge=0, le=2**53 - 1)]


class SpendingUnconfirmedView(_Closed):
    """The month's questions whose cost the service did not confirm, each
    counted at its worst case, and their amount."""

    questions: _Amount
    amount: _Amount


class SpendingReachedView(_Closed):
    """Where the monthly limit stopped questions this month: when the first
    did not fit (null when only a question larger than the whole limit was
    refused), the UTC month start they resume at, how many wait, and the
    largest worst case refused as more than the whole limit."""

    at: _Amount | None
    resumes_at: _Amount
    left_out: _Amount
    too_large: _Amount | None


class SpendingReadView(_Closed):
    """The questions the read under way has sent, and what they cost."""

    questions: _Amount
    cost: _Amount


class SpendingWaitingView(_Closed):
    """The questions that wait for the press or a changed limit (ADR-0120
    decision 13): covers and descriptions, whether all were left out at the
    limit rather than held for a read's end, their estimate and whether it
    fits, as the background wake weighs them, and the owner's answer
    'without' while it holds them."""

    cover_observation: _Amount
    description_rewrite: _Amount
    at_limit: StrictBool
    estimate: _Amount | None
    fits: StrictBool
    answer: Literal["without"] | None


class SpendingEstimateView(_Closed):
    """A model's rough number at a click (decision 12): the works, each
    asked once, one question's estimate and the whole."""

    task: Literal["cover_observation", "description_rewrite"]
    engine: ReviewerEngine
    model: Annotated[StrictStr, Field(min_length=1, max_length=256)]
    works: _Amount
    per_question: _Amount | None
    estimate: _Amount | None


def _bounded(amount: int | None) -> int | None:
    """An amount a view can carry; above the wire's bound, no estimate."""
    return None if amount is None or amount > 2**53 - 1 else amount


def _estimate_row(
    task: Literal["cover_observation", "description_rewrite"],
    engine: ReviewerEngine,
    model: str,
    prices: ModelPrices | None,
    group: SpendingGroup,
) -> SpendingEstimateView:
    """One model's estimate for every work, each asked once (decision 12)."""
    each = _bounded(
        per_question(
            task, prices, group.settled.get((task, engine, model)), _evidence()
        )
    )
    return SpendingEstimateView(
        task=task,
        engine=engine,
        model=model,
        works=group.works,
        per_question=each,
        estimate=None if each is None else _bounded(each * group.works),
    )


class TestedDescriptionModel(DescriptionModelMetadata):
    """A tested description model's prices and capability, and its estimate
    for every work, so choosing it asks first like any other (ADR-0120)."""

    estimate: SpendingEstimateView | None = None


class SpendingTasteView(_Closed):
    """One taste profile build's estimate, and whether the last cover
    suggestion due was held for the monthly limit (decision 16)."""

    build: _Amount | None
    suggestions_held: StrictBool


class ReviewerSpendingView(_Closed):
    """The reviewer's month in nanodollars and its limit in whole dollars,
    read with the owner session only (ADR-0120)."""

    revision: _Amount
    limit: Annotated[StrictInt, Field(ge=1, le=10_000)] | None
    month: Annotated[StrictStr, Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]
    used: _Amount
    left: _Amount | None
    unconfirmed: SpendingUnconfirmedView
    unpriced_questions: _Amount
    # The tasks whose selected model lists no usable price, so they are not
    # asked while a limit is set (the settled no-price reading).
    unpriced_tasks: list[ReviewerTask]
    reached: SpendingReachedView | None
    read: SpendingReadView | None
    waiting: SpendingWaitingView | None
    estimates: list[SpendingEstimateView] = Field(max_length=32)
    taste: SpendingTasteView


def _next_month(now: int) -> int:
    """The UTC start of the month after ``now``."""
    day = time.gmtime(now)
    year, month = (
        (day.tm_year + 1, 1) if day.tm_mon == 12 else (day.tm_year, day.tm_mon + 1)
    )
    return calendar.timegm((year, month, 1, 0, 0, 0, 0, 0, 0))


def _spending_view(
    month: SpendingMonth,
    now: int,
    document: ReviewerAccessDocument,
    asking: tuple[
        SpendingWaitingView | None, list[SpendingEstimateView], SpendingTasteView
    ],
) -> ReviewerSpendingView:
    limit = month.limit.limit
    # Its last lookup listed no usable price, or the catalogue prices saved
    # with the selection do not (ADR-0120 decision 8).
    unpriced = [
        task
        for task in _TASKS
        if (selection := _openrouter(getattr(document, task))) is not None
        and (
            (task, "openrouter", selection.model) in month.unpriced
            or (
                (saved := getattr(document, _METADATA[task])) is not None
                and None in (saved.prompt_price, saved.completion_price)
            )
        )
    ]
    return ReviewerSpendingView(
        revision=month.limit.revision,
        limit=limit,
        month=month.month,
        used=month.used,
        left=None if limit is None else max(limit * 1_000_000_000 - month.used, 0),
        unconfirmed=SpendingUnconfirmedView(
            questions=month.unconfirmed_questions, amount=month.unconfirmed
        ),
        unpriced_questions=month.unpriced_questions,
        unpriced_tasks=unpriced,
        reached=(
            None
            if month.reached_at is None and month.too_large is None
            else SpendingReachedView(
                at=month.reached_at,
                resumes_at=_next_month(now),
                left_out=month.left_out,
                too_large=month.too_large,
            )
        ),
        read=(
            None
            if month.read is None
            else SpendingReadView(questions=month.read[0], cost=month.read[1])
        ),
        waiting=asking[0],
        estimates=asking[1],
        taste=asking[2],
    )


def _task_model(
    document: ReviewerAccessDocument, task: ReviewerTask
) -> tuple[ReviewerEngine, str, ModelPrices | None] | None:
    """The service, model and prices a task is asked on, if it is set."""
    lab = _lab(getattr(document, task))
    if lab is not None:
        model = family_entry(lab.family).model
        return lab.engine, model, lab_prices(lab.engine, model)
    selection = _openrouter(getattr(document, task))
    if selection is None:
        return None
    saved = getattr(document, _METADATA[task])
    return (
        "openrouter",
        selection.model,
        None
        if saved is None
        else catalogue(saved.prompt_price, saved.completion_price),
    )


def _waiting(
    group: SpendingGroup,
    document: ReviewerAccessDocument,
    counts: dict[ReviewerTask, int],
) -> list[Waiting]:
    """Each task's waiting questions with its estimate and dearest question:
    the largest worst case opened on its model, else the stand-in; none for
    a task that is not set (ADR-0120 S12)."""
    waiting = []
    for task, questions in counts.items():
        chosen = _task_model(document, task)
        if chosen is None:
            waiting.append(Waiting(questions, None, None))
            continue
        engine, model, prices = chosen
        key = (task, engine, model)
        waiting.append(
            Waiting(
                questions,
                per_question(task, prices, group.settled.get(key), _evidence()),
                group.bounds[key]
                if key in group.bounds
                else stand_in(task, engine, model, prices),
            )
        )
    return waiting


def _profile_estimate(
    group: SpendingGroup, document: ReviewerAccessDocument
) -> int | None:
    """One taste profile with its check on the owner's picks, which the
    profile's own model answers while no suggestion model is chosen."""
    if document.cover_taste_judge is None:
        document = document.model_copy(
            update={
                "cover_taste_judge": document.cover_taste_build,
                "judge_metadata": document.taste_metadata,
            }
        )
    build, check = (
        waiting.per_question
        for waiting in _waiting(
            group, document, {"cover_taste_build": 1, "cover_taste_judge": 1}
        )
    )
    return None if build is None or check is None else build + TASTE_CHECK_PICKS * check


def _weigh(
    group: SpendingGroup, document: ReviewerAccessDocument
) -> SpendingRelease | None:
    """How an idle wake settles the group (ADR-0120 S9), weighed when
    something it rests on moved: a read's end, a new month or another limit,
    or a change to the group; None when nothing is written."""
    current = (group.month, group.limit.revision)
    changed = group.evaluated is None or group.evaluated[:2] != current
    if not (any(group.members) or any(group.excluded)):
        return "none" if changed else None
    if group.limit.limit is None:
        return "all"
    wait: SpendingRelease | None = "none" if changed else None
    if not any(group.members) and not (group.answer == "ask" and group.pressed):
        # Only questions refused since the last release wait: not that way.
        return wait
    if (
        not group.ended
        and group.evaluated is not None
        and group.evaluated[0] == group.month
        and group.evaluated[1] != group.limit.revision
        and (group.evaluated[2] is None or group.limit.limit <= group.evaluated[2])
    ):
        # A lowered, repeated or newly set limit releases nothing by itself;
        # a read that ends under it is weighed as any read's end.
        return wait
    left = group.limit.limit * 1_000_000_000 - group.used
    # The limit is reached, or used up, this month (decision 2): no churn.
    if group.reached or left <= 0 or group.answer == "without":
        return wait
    if group.answer == "ask" and group.pressed:
        return "all"
    counts: dict[ReviewerTask, int] = {
        "cover_observation": group.members[0],
        "description_rewrite": group.members[1],
    }
    return "fitting" if fits(_waiting(group, document, counts), left) else wait


OpenRouterFactory = Callable[[str, str], OpenRouterClient]
# (engine, key, pinned model ID) -> one lab adapter.
LabFactory = Callable[[LabEngine, str, str], LabClient]


def _lab(selection: ReviewerTaskSelection | None) -> LabTaskSelection | None:
    return (
        selection
        if isinstance(selection, AnthropicTaskSelection | OpenAITaskSelection)
        else None
    )


def _lab_selection(engine: LabEngine, family: ModelFamily) -> LabTaskSelection:
    """The family's selection; the model admits the pair again."""
    return (
        AnthropicTaskSelection.model_validate({"engine": "anthropic", "family": family})
        if engine == "anthropic"
        else OpenAITaskSelection.model_validate({"engine": "openai", "family": family})
    )


def _openrouter(
    selection: ReviewerTaskSelection | None,
) -> OpenRouterTaskSelection | None:
    """A task's OpenRouter selection; a lab's is not one (ADR-0109)."""
    return selection if isinstance(selection, OpenRouterTaskSelection) else None


class ReviewerAccessOperations:
    """The one application authority shared by setup, Settings, and dispatch."""

    def __init__(
        self,
        repository: ReviewerAccessRepository,
        *,
        openrouter_factory: OpenRouterFactory,
        lab_factory: LabFactory | None = None,
        taste_daily_requests: int = 8,
        judge_daily_requests: int = 5_000,
        cover_daily_requests: int = 5_000,
        description_daily_requests: int = 5_000,
        clock: Callable[[], float] = time.time,
    ) -> None:
        # The pause pace's and the daily limits' clock (#2279, #2773), the
        # one preparation reads.
        self._clock = clock
        self._taste_daily_requests = taste_daily_requests
        self._judge_daily_requests = judge_daily_requests
        self._daily_requests: dict[LimitedTask, int] = {
            "cover_observation": cover_daily_requests,
            "description_rewrite": description_daily_requests,
            "cover_taste_build": taste_daily_requests,
            "cover_taste_judge": judge_daily_requests,
        }
        # The marker of the group last weighed, and whether the last cover
        # suggestion due was held (ADR-0120 S8 and decision 16): in memory,
        # so the first idle wake after a start weighs once.
        self._weighed: object = None
        self._suggestions_held = False
        # The limit's revision a read ended under, until the group it left
        # is settled; and each charge whose closing met a held database, its
        # row still open, so its id is not another question's (#2968).
        self._read_ended: int | None = None
        self._unclosed: deque[Callable[[], object]] = deque()
        # The owner's presses since the start, so a held suggestion goes out
        # at the next wake after one.
        self._presses = 0
        self._command_lock = RLock()
        self._changed: Callable[[], None] = lambda: None
        self._repository = repository
        self._openrouter_factory = openrouter_factory
        self._lab_factory = lab_factory
        self._serialized: Callable[[Callable[[], object]], object] = lambda call: call()

    def attach_changes(self, changed: Callable[[], None]) -> None:
        self._changed = changed

    def _notify_changed(self) -> None:
        """Invalidate dependents after a committed write, best effort.

        The hook runs after the reviewer-access commit. A refusal or fault in
        it cannot undo that commit, so it never turns the saved write into a
        reported failure; the committed write remains authoritative.
        """
        try:
            self._changed()
        except Exception:  # noqa: BLE001 - post-commit invalidation is best effort
            return

    def attach_serialization(
        self, serialized: Callable[[Callable[[], object]], object]
    ) -> None:
        self._serialized = serialized

    def counting(self, task: ReviewerAnswerTask) -> Callable[[], None]:
        """Count one question for the upgrade notice once it is sent (#2189).

        The count is its own short write, made outside the owner gate as the
        question goes out. It is advisory: a fault in it never fails the
        answer it counts, and the attempt's own recording reports a database
        that is out.
        """

        def count() -> None:
            try:
                self._repository.count_reviewer_request(task)
            except Exception:  # noqa: BLE001 - an advisory count never fails an answer
                return

        return count

    def _replace_document(
        self,
        document: ReviewerAccessDocument,
        expected_revision: int,
        secret: tuple[ReviewerEngine, str] | None = None,
        clear: ReviewerEngine | None = None,
    ) -> tuple[ReviewerAccessDocument, bool]:
        """Serialize mapping publishers with credential-changing commands;
        the answer says whether the OpenRouter key is saved."""
        with self._command_lock:
            saved, engines = cast(
                "tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]",
                self._serialized(
                    lambda: self._repository.replace(
                        document, expected_revision, secret, clear
                    )
                ),
            )
        return saved, "openrouter" in engines

    def _keys(self) -> tuple[ReviewerAccessDocument, dict[ReviewerEngine, str]]:
        """The document and every key, from one snapshot."""
        return cast(
            "tuple[ReviewerAccessDocument, dict[ReviewerEngine, str]]",
            self._serialized(self._repository.snapshot),
        )

    def _snapshot(self) -> tuple[ReviewerAccessDocument, str | None]:
        document, keys = self._keys()
        return document, keys.get("openrouter")

    def _require_revision(self, revision: int) -> None:
        if not self.revision_is_current(revision):
            raise ReviewerAccessApplicationError("access_changed")

    @staticmethod
    def _require_expected(
        document: ReviewerAccessDocument, expected_revision: int
    ) -> None:
        """Refuse a stale tab before its key is sent anywhere; the write
        still refuses a revision that changes during the check."""
        if document.revision != expected_revision:
            raise ReviewerAccessApplicationError("access_changed")

    def read(self) -> ReviewerAccessView:
        return self._view()

    def refresh_openrouter(
        self, task: ReviewerTask = "cover_observation"
    ) -> ReviewerAccessView:
        return self._refresh_openrouter(task)

    def _refresh_openrouter(
        self, task: ReviewerTask = "cover_observation"
    ) -> ReviewerAccessView:
        document, key = self._snapshot()
        configured = key is not None
        selection = _openrouter(getattr(document, task))
        if not configured or selection is None:
            return self._view(document=document, configured=configured)
        assert key is not None
        committed = False
        try:
            account = self._probe_openrouter(key, selection.model, task)
            if task == "description_rewrite":
                metadata = DescriptionModelMetadata.model_validate(
                    {
                        "model": selection.model,
                        "observed_at": account.observed_at,
                        "prompt_price": account.prompt_price,
                        "completion_price": account.completion_price,
                        "request_price": account.request_price,
                    }
                )
                document = ReviewerAccessDocument.model_validate(
                    {
                        **document.model_dump(),
                        "revision": document.revision + 1,
                        "description_metadata": metadata,
                    }
                )
                self._replace_document(document, document.revision - 1)
                committed = True
                self._notify_changed()
            else:
                self._require_revision(document.revision)
                document = ReviewerAccessDocument.model_validate(
                    {
                        **document.model_dump(),
                        "revision": document.revision + 1,
                        "cover_metadata": _cover_metadata(account),
                    }
                )
                self._replace_document(document, document.revision - 1)
                committed = True
                self._notify_changed()
        except (OpenRouterReviewerError, ValueError) as error:
            status = (
                _openrouter_failure_status(selection.model, error)
                if isinstance(error, OpenRouterReviewerError)
                else ReviewerEngineStatus(
                    engine="openrouter",
                    state="model_unavailable",
                    reason="model_unavailable",
                    model=selection.model,
                )
            )
            if task == "description_rewrite":
                document = ReviewerAccessDocument.model_validate(
                    {
                        **document.model_dump(),
                        "revision": document.revision + 1,
                        "description_metadata": None,
                    }
                )
                self._replace_document(document, document.revision - 1)
                committed = True
                self._notify_changed()
        else:
            # Built outside the catch: a failure here follows the commit, so it
            # must not be recorded as an unavailable model or committed again.
            status = ReviewerEngineStatus(
                engine="openrouter",
                state="usable",
                model=account.model,
                tier=account.tier,
            )
        return self._view(
            document=document,
            configured=configured,
            openrouter=status if task == "cover_observation" else None,
            description=status if task == "description_rewrite" else None,
            committed=committed,
        )

    def _view(
        self,
        *,
        document: ReviewerAccessDocument | None = None,
        configured: bool | None = None,
        openrouter: ReviewerEngineStatus | None = None,
        description: ReviewerEngineStatus | None = None,
        committed: bool = False,
    ) -> ReviewerAccessView:
        """Project access state; `committed` marks a document a write just saved.

        The write's optimistic concurrency was enforced inside `replace`, so a
        committed document is answered as saved without re-checking currency:
        a later commit by another session only makes this view older, and the
        next write's expected revision refuses it correctly.
        """
        if document is None or configured is None:
            document, key = self._snapshot()
            configured = key is not None
        selection = _openrouter(document.cover_observation)
        described = _openrouter(document.description_rewrite)
        openrouter_status = openrouter or ReviewerEngineStatus(
            engine="openrouter", state="unconfigured"
        )
        if openrouter is None and configured and selection is not None:
            openrouter_status = ReviewerEngineStatus(
                engine="openrouter", state="configured", model=selection.model
            )
        elif openrouter is None and configured:
            openrouter_status = ReviewerEngineStatus(
                engine="openrouter", state="configured", reason="not_selected"
            )
        if not committed:
            self._require_revision(document.revision)
        return ReviewerAccessView(
            revision=document.revision,
            mapping=selection,
            description_mapping=described,
            description_metadata=document.description_metadata,
            cover_metadata=document.cover_metadata,
            taste_mapping=_openrouter(document.cover_taste_build),
            taste_metadata=document.taste_metadata,
            taste_daily_requests=self._taste_daily_requests,
            judge_mapping=_openrouter(document.cover_taste_judge),
            judge_metadata=document.judge_metadata,
            judge_daily_requests=self._judge_daily_requests,
            cover_daily_requests=self._daily_requests["cover_observation"],
            description_daily_requests=self._daily_requests["description_rewrite"],
            description=(
                description
                or (
                    ReviewerEngineStatus(
                        engine="openrouter",
                        state=(
                            "unconfigured"
                            if not configured
                            else "configured"
                            if document.description_metadata is not None
                            else "model_unavailable"
                        ),
                        reason=(
                            "model_unavailable"
                            if configured and document.description_metadata is None
                            else None
                        ),
                        model=described.model,
                    )
                    if described is not None
                    else None
                )
            ),
            openrouter_key_configured=configured,
            openrouter=openrouter_status,
        )

    def configure_openrouter(
        self,
        *,
        expected_revision: int,
        api_key: str,
        model: str | None,
        task: ReviewerTask = "cover_observation",
    ) -> ReviewerAccessView:
        if model is None:
            return self._replace_openrouter_key(
                expected_revision=expected_revision, api_key=api_key
            )
        return self._configure_openrouter(
            expected_revision=expected_revision, api_key=api_key, model=model, task=task
        )

    def _replace_openrouter_key(
        self, *, expected_revision: int, api_key: str
    ) -> ReviewerAccessView:
        """Check and save only the OpenRouter key, keeping every choice. The
        probe is of the model a task already uses, else the measured one. An
        empty key checks the saved one again, which ends a pause (#2279)."""
        document, saved_key = self._snapshot()
        api_key = api_key or saved_key or ""
        if not credential(api_key):
            raise ReviewerAccessApplicationError("reviewer_access_invalid")
        self._require_expected(document, expected_revision)
        task, model = next(
            (
                (name, selection.model)
                for name, selection in (
                    (name, _openrouter(getattr(document, name))) for name in _TASKS
                )
                if selection is not None
            ),
            ("cover_observation", OPENROUTER_RECOMMENDED_MODEL),
        )
        try:
            self._probe_openrouter(api_key, model, task)
        except OpenRouterReviewerError as error:
            raise ReviewerAccessApplicationError(
                _public_openrouter_failure(error)
            ) from None
        replacement = ReviewerAccessDocument.model_validate(
            {**document.model_dump(), "revision": expected_revision + 1}
        )
        document, configured = self._replace_document(
            replacement, expected_revision, secret=("openrouter", api_key)
        )
        self._notify_changed()
        return self._view(document=document, configured=configured, committed=True)

    def test_description_model(
        self, api_key: str, model: str
    ) -> TestedDescriptionModel:
        """Observe price and capability before selecting a description task,
        with the model's estimate for every work."""

        def test() -> TestedDescriptionModel:
            document, saved_key = self._snapshot()
            key = api_key or saved_key or ""
            if not credential(key):
                raise ValueError("invalid reviewer credential")
            try:
                account = self._probe_openrouter(key, model, "description_rewrite")
                if (
                    account.observed_at is None
                    or account.prompt_price is None
                    or account.completion_price is None
                ):
                    raise ReviewerAccessApplicationError("model_unavailable")
                self._require_revision(document.revision)
                now = int(self._clock())
                group = cast(
                    "SpendingGroup",
                    self._serialized(lambda: self._repository.spending_group(now)),
                )
                return TestedDescriptionModel.model_validate(
                    {
                        "model": model,
                        "observed_at": account.observed_at,
                        "prompt_price": account.prompt_price,
                        "completion_price": account.completion_price,
                        "request_price": account.request_price,
                        "estimate": _estimate_row(
                            "description_rewrite",
                            "openrouter",
                            model,
                            catalogue(account.prompt_price, account.completion_price),
                            group,
                        ),
                    }
                )
            except OpenRouterReviewerError as error:
                raise ReviewerAccessApplicationError(
                    _public_openrouter_failure(error)
                ) from None

        return test()

    def test_taste_model(
        self,
        api_key: str,
        model: str,
        task: Literal["cover_taste_build", "cover_taste_judge"] = "cover_taste_build",
    ) -> CoverModelMetadata:
        """Observe image input, structured output and prices before selecting."""
        document, saved_key = self._snapshot()
        key = api_key or saved_key or ""
        if not credential(key):
            raise ValueError("invalid reviewer credential")
        try:
            account = self._probe_openrouter(key, model, task)
        except OpenRouterReviewerError as error:
            raise ReviewerAccessApplicationError(
                _public_openrouter_failure(error)
            ) from None
        self._require_revision(document.revision)
        return _cover_metadata(account)

    def current_taste_build_model(self) -> str | None:
        return self._current_taste_model("cover_taste_build")

    def current_taste_judge_model(self) -> str | None:
        return self._current_taste_model("cover_taste_judge")

    def _current_taste_model(
        self, task: Literal["cover_taste_build", "cover_taste_judge"]
    ) -> str | None:
        """The task's selected model, without any transport: OpenRouter needs
        its key saved."""
        document, keys = self._keys()
        lab = _lab(getattr(document, task))
        if lab is not None:
            return family_entry(lab.family).model if lab.engine in keys else None
        selection = _openrouter(getattr(document, task))
        return (
            None if selection is None or "openrouter" not in keys else selection.model
        )

    def open_taste_build(
        self, *, owner: bool = False
    ) -> tuple[str, bytes, TasteQuestion]:
        """One question for one taste build, opened at the current access
        revision. The owner's Try again is let through a pause at once: no
        other question may be left to end it (#2817). A build is never held,
        only limited (ADR-0120 decision 16)."""
        _engine, model, profile, question = self._open_taste(
            "cover_taste_build", owner, exempt=True
        )
        return model, profile, question

    def open_taste_judge(
        self, *, cleared: bool = False, check: bool = False, owner: bool = False
    ) -> tuple[ReviewerEngine, str, bytes, TasteQuestion]:
        """One question for one taste judgement, with the engine it runs on;
        not held when the application ``cleared`` it (ADR-0120 S11). A
        ``check`` of a new profile runs on the profile's own model while no
        suggestion model is chosen, so no profile goes unchecked, and is let
        through a pause for the ``owner``'s Try again as its build is."""
        return self._open_taste("cover_taste_judge", owner, exempt=cleared, check=check)

    def _open_taste(
        self,
        task: Literal["cover_taste_build", "cover_taste_judge"],
        early: bool = False,
        *,
        exempt: bool,
        check: bool = False,
    ) -> tuple[ReviewerEngine, str, bytes, TasteQuestion]:
        document, keys = self._keys()
        chosen = getattr(document, task)
        if chosen is None and check:
            chosen = document.cover_taste_build
        lab = _lab(chosen)
        if lab is not None:
            engine: ReviewerEngine = lab.engine
            model = family_entry(lab.family).model
            profile = lab_profile(lab.engine, model, task)
        else:
            selection = _openrouter(chosen)
            if selection is None:
                raise ReviewerAccessApplicationError("not_configured")
            engine, model = "openrouter", selection.model
            profile = (
                openrouter_taste_profile
                if task == "cover_taste_build"
                else openrouter_taste_judge_profile
            )(model)
        key = keys.get(engine)
        if key is None:
            raise ReviewerAccessApplicationError("credential_unavailable")
        identity = (document.revision, engine, model, profile)
        self._admit(engine, identity, early)
        try:
            client = (
                self._openrouter_factory(key, model)
                if lab is None
                else self._lab_client(lab.engine, key, model)
            )
        except Exception:
            raise ReviewerAccessApplicationError("unreachable") from None
        if not isinstance(
            client,
            TasteBuildClient if task == "cover_taste_build" else TasteJudgeClient,
        ):
            client.close()
            raise ReviewerAccessApplicationError("unreachable")
        if not self._repository.revision_is_current(document.revision):
            client.close()
            raise ReviewerAccessApplicationError("access_changed")
        return (
            engine,
            model,
            profile,
            TasteQuestion(
                client,
                self._charge(task, identity, early, exempt=exempt),
                lambda charge, ask: self._settled(identity, charge, ask),
            ),
        )

    def _lab_client(self, engine: LabEngine, key: str, model: str) -> LabClient:
        if self._lab_factory is None:
            raise RuntimeError("no lab adapter")
        return self._lab_factory(engine, key, model)

    def read_labs(self) -> ReviewerLabAccessView:
        """The labs' keys, mappings and the family table; no network call."""
        document, keys = self._keys()
        return self._lab_view(document, frozenset(keys))

    def _lab_view(
        self, document: ReviewerAccessDocument, engines: frozenset[ReviewerEngine]
    ) -> ReviewerLabAccessView:
        return ReviewerLabAccessView(
            revision=document.revision,
            keys_configured=LabKeysView(
                anthropic="anthropic" in engines,
                openai="openai" in engines,
                openrouter="openrouter" in engines,
            ),
            mappings=LabMappingsView(
                **{task: _lab(getattr(document, task)) for task in _TASKS}
            ),
            families=tuple(
                LabFamilyView(
                    family=entry.family,
                    engine=entry.engine,
                    model=entry.model,
                    # The view keeps its own shape: Settings shows no
                    # price for stored input (ADR-0120).
                    prices=FamilyPrices.model_validate(
                        entry.prices.model_dump(exclude={"stored_input"})
                    ),
                    prices_checked=entry.prices_checked,
                    long_prompt=(
                        None
                        if entry.long_prompt is None
                        else LongPromptPrices.model_validate(
                            entry.long_prompt.model_dump(exclude={"stored_input"})
                        )
                    ),
                    image_tokens=entry.image_tokens,
                )
                for entry in model_families().families
            ),
        )

    def configure_lab(
        self,
        engine: LabEngine,
        expected_revision: int,
        api_key: str,
        family: ModelFamily | None = None,
        task: ReviewerTask | None = None,
    ) -> ReviewerLabAccessView:
        """Check the key with one model lookup for the family's model, then
        save the task's selection and the key together (ADR-0109 s5). An
        empty key reuses the engine's saved one. Without a family and task
        it saves only the key, checked on the family a task already uses on
        this engine, else the engine's setup family."""
        if engine not in _SETUP_FAMILIES or (family is None) != (task is None):
            raise ReviewerAccessApplicationError("reviewer_access_invalid")
        if family is not None and (
            FAMILY_ENGINES.get(family) != engine or task not in _TASKS
        ):
            raise ReviewerAccessApplicationError("reviewer_access_invalid")
        document, keys = self._keys()
        api_key = api_key or keys.get(engine, "")
        if not credential(api_key):
            raise ReviewerAccessApplicationError("reviewer_access_invalid")
        self._require_expected(document, expected_revision)
        checked: ModelFamily = _SETUP_FAMILIES[engine]
        for lab in (_lab(getattr(document, name)) for name in reversed(_TASKS)):
            if lab is not None and lab.engine == engine:
                checked = lab.family
        self._check_lab(engine, api_key, family or checked)
        update: dict[str, object] = {}
        if family is not None and task is not None:
            update = {task: _lab_selection(engine, family), _METADATA[task]: None}
        replacement = ReviewerAccessDocument.model_validate(
            {**document.model_dump(), "revision": expected_revision + 1, **update}
        )
        return self._save_labs(replacement, expected_revision, (engine, api_key))

    def _check_lab(self, engine: LabEngine, api_key: str, family: ModelFamily) -> None:
        """One model lookup for the family's pinned model (ADR-0109 s4)."""
        try:
            client = self._lab_client(engine, api_key, family_entry(family).model)
        except OpenRouterReviewerError as error:
            raise ReviewerAccessApplicationError(
                _public_openrouter_failure(error)
            ) from None
        except Exception:
            raise ReviewerAccessApplicationError("unreachable") from None
        try:
            client.check()
        except OpenRouterReviewerError as error:
            raise ReviewerAccessApplicationError(
                _public_openrouter_failure(error)
            ) from None
        finally:
            client.close()

    def _save_labs(
        self,
        replacement: ReviewerAccessDocument,
        expected_revision: int,
        secret: tuple[ReviewerEngine, str] | None = None,
        clear: ReviewerEngine | None = None,
    ) -> ReviewerLabAccessView:
        with self._command_lock:
            saved, engines = cast(
                "tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]",
                self._serialized(
                    lambda: self._repository.replace(
                        replacement, expected_revision, secret, clear
                    )
                ),
            )
        self._notify_changed()
        return self._lab_view(saved, engines)

    def configure_setup(
        self, *, expected_revision: int, api_key: str
    ) -> ReviewerLabAccessView:
        """Setup's one key: recognise its service from the prefix, check it,
        then point all four tasks at that service's presets in one write.

        A key no prefix names is refused before any network call, and so is
        a stale revision; nothing is written on any refusal."""
        engine = recognised_engine(api_key)
        if engine is None:
            raise ReviewerAccessApplicationError("key_unrecognised")
        if not credential(api_key):
            raise ReviewerAccessApplicationError("reviewer_access_invalid")
        document, _keys = self._keys()
        self._require_expected(document, expected_revision)
        if engine == "openrouter":
            update = self._probe_setup_openrouter(api_key)
        else:
            family = _SETUP_FAMILIES[engine]
            self._check_lab(engine, api_key, family)
            selection = _lab_selection(engine, family)
            update = {task: selection for task in _TASKS} | {
                metadata: None for metadata in _METADATA.values()
            }
        replacement = ReviewerAccessDocument.model_validate(
            {**document.model_dump(), "revision": expected_revision + 1, **update}
        )
        return self._save_labs(replacement, expected_revision, (engine, api_key))

    def _probe_setup_openrouter(self, api_key: str) -> dict[str, object]:
        """Probe each preset model as its task's own write would, and return
        the four selections with the prices each probe observed."""
        try:
            cover = self._probe_openrouter(api_key, OPENROUTER_RECOMMENDED_MODEL)
            described = self._probe_openrouter(
                api_key, OPENROUTER_RECOMMENDED_MODEL, "description_rewrite"
            )
            taste = self._probe_openrouter(
                api_key, TASTE_RECOMMENDED_MODEL, "cover_taste_build"
            )
        except OpenRouterReviewerError as error:
            raise ReviewerAccessApplicationError(
                _public_openrouter_failure(error)
            ) from None
        if (
            described.observed_at is None
            or described.prompt_price is None
            or described.completion_price is None
        ):
            raise ReviewerAccessApplicationError("model_unavailable")
        luna = OpenRouterTaskSelection(
            engine="openrouter", model=OPENROUTER_RECOMMENDED_MODEL
        )
        return {
            "cover_observation": luna,
            "cover_metadata": _cover_metadata(cover),
            "description_rewrite": luna,
            "description_metadata": DescriptionModelMetadata.model_validate(
                {
                    "model": OPENROUTER_RECOMMENDED_MODEL,
                    "observed_at": described.observed_at,
                    "prompt_price": described.prompt_price,
                    "completion_price": described.completion_price,
                    "request_price": described.request_price,
                }
            ),
            "cover_taste_build": OpenRouterTaskSelection(
                engine="openrouter", model=TASTE_RECOMMENDED_MODEL
            ),
            "taste_metadata": _cover_metadata(taste),
            "cover_taste_judge": luna,
            "judge_metadata": _cover_metadata(cover),
        }

    def setup_reviewer_state(self) -> tuple[int, bool]:
        """The revision and whether any task has a selection, from one
        snapshot; setup finishes its AI step as configured only then."""
        document, _keys = self._keys()
        return document.revision, any(
            getattr(document, task) is not None for task in _TASKS
        )

    def clear_lab(
        self, engine: LabEngine, expected_revision: int
    ) -> ReviewerLabAccessView:
        """Forget the engine's key and turn off every task on it."""
        if engine not in {"anthropic", "openai"}:
            raise ReviewerAccessApplicationError("reviewer_access_invalid")
        document, _keys = self._keys()
        replacement = ReviewerAccessDocument.model_validate(
            {
                **document.model_dump(),
                "revision": expected_revision + 1,
                **{
                    task: None
                    for task in _TASKS
                    if getattr(getattr(document, task), "engine", None) == engine
                },
            }
        )
        return self._save_labs(replacement, expected_revision, clear=engine)

    def _configure_openrouter(
        self,
        *,
        expected_revision: int,
        api_key: str,
        model: str,
        task: ReviewerTask = "cover_observation",
    ) -> ReviewerAccessView:
        document, saved_key = self._snapshot()
        # An empty key reuses the saved one, for every task.
        api_key = api_key or saved_key or ""
        if not credential(api_key):
            raise ReviewerAccessApplicationError("reviewer_access_invalid")
        try:
            account = self._probe_openrouter(api_key, model, task)
        except OpenRouterReviewerError as error:
            raise ReviewerAccessApplicationError(
                _public_openrouter_failure(error)
            ) from None
        if task == "description_rewrite" and (
            account.observed_at is None
            or account.prompt_price is None
            or account.completion_price is None
        ):
            raise ReviewerAccessApplicationError("model_unavailable")
        replacement = ReviewerAccessDocument.model_validate(
            {
                **document.model_dump(),
                "revision": expected_revision + 1,
                task: OpenRouterTaskSelection(engine="openrouter", model=model),
                "cover_metadata": (
                    _cover_metadata(account)
                    if task == "cover_observation"
                    else document.cover_metadata
                ),
                "taste_metadata": (
                    _cover_metadata(account)
                    if task == "cover_taste_build"
                    else document.taste_metadata
                ),
                "judge_metadata": (
                    _cover_metadata(account)
                    if task == "cover_taste_judge"
                    else document.judge_metadata
                ),
                "description_metadata": (
                    DescriptionModelMetadata.model_validate(
                        {
                            "model": model,
                            "observed_at": account.observed_at,
                            "prompt_price": account.prompt_price,
                            "completion_price": account.completion_price,
                            "request_price": account.request_price,
                        }
                    )
                    if task == "description_rewrite"
                    else document.description_metadata
                ),
            }
        )
        document, configured = self._replace_document(
            replacement, expected_revision, secret=("openrouter", api_key)
        )
        self._notify_changed()
        status = ReviewerEngineStatus(
            engine="openrouter", state="usable", model=account.model, tier=account.tier
        )
        return self._view(
            document=document,
            configured=configured,
            openrouter=status if task == "cover_observation" else None,
            description=status if task == "description_rewrite" else None,
            committed=True,
        )

    def select_none(
        self, *, expected_revision: int, task: ReviewerTask = "cover_observation"
    ) -> ReviewerAccessView:
        document, configured = self._replace_selection(expected_revision, None, task)
        return self._view(document=document, configured=configured, committed=True)

    def clear_openrouter(self, *, expected_revision: int) -> ReviewerAccessView:
        return self._clear_openrouter(expected_revision=expected_revision)

    def _clear_openrouter(self, *, expected_revision: int) -> ReviewerAccessView:
        document, _key = self._snapshot()
        selection = document.cover_observation
        if isinstance(selection, OpenRouterTaskSelection):
            selection = None
        replacement = ReviewerAccessDocument.model_validate(
            {
                **document.model_dump(),
                "revision": expected_revision + 1,
                "cover_observation": selection,
                "cover_metadata": None,
                "description_metadata": None,
                "cover_taste_build": (
                    None
                    if isinstance(document.cover_taste_build, OpenRouterTaskSelection)
                    else document.cover_taste_build
                ),
                "taste_metadata": None,
                "cover_taste_judge": (
                    None
                    if isinstance(document.cover_taste_judge, OpenRouterTaskSelection)
                    else document.cover_taste_judge
                ),
                "judge_metadata": None,
                "description_rewrite": (
                    None
                    if isinstance(document.description_rewrite, OpenRouterTaskSelection)
                    else document.description_rewrite
                ),
            }
        )
        document, configured = self._replace_document(
            replacement, expected_revision, clear="openrouter"
        )
        self._notify_changed()
        return self._view(document=document, configured=configured, committed=True)

    def dispatch_cover_observation(self, *, owner: bool = False) -> ReviewerDispatch:
        """The cover question; the owner's own Retry is never held, only
        limited (ADR-0120 decision 16)."""
        return self._dispatch_cover_observation(owner=owner)

    def _dispatch_cover_observation(
        self,
        task: ReviewerTask = "cover_observation",
        expected: tuple[int, str, str, bytes] | None = None,
        *,
        owner: bool = False,
    ) -> ReviewerDispatch:
        document, keys = self._keys()
        lab = _lab(getattr(document, task))
        if lab is not None:
            return self._lab_dispatch(
                document.revision, keys, lab, task, expected, owner=owner
            )
        selection = _openrouter(getattr(document, task))
        key = keys.get("openrouter")
        if selection is None:
            raise ReviewerAccessApplicationError("not_configured")
        identity = (
            document.revision,
            "openrouter",
            selection.model,
            (
                openrouter_cover_profile(selection.model)
                if task == "cover_observation"
                else openrouter_profile(selection.model)
            ),
        )
        if key is None:
            raise ReviewerAccessApplicationError("credential_unavailable", identity)
        if task == "description_rewrite" and (
            document.description_metadata is None
            or document.description_metadata.model != selection.model
        ):
            raise ReviewerAccessApplicationError("model_unavailable", identity)
        self._admit("openrouter", identity)
        try:
            dispatch = self._openrouter_dispatch(
                document.revision, key, selection.model, task, owner=owner
            )
        except Exception:
            raise ReviewerAccessApplicationError("unreachable", identity) from None
        self._hand_out(identity, dispatch.close, expected)
        return dispatch

    def _lab_dispatch(
        self,
        revision: int,
        keys: dict[ReviewerEngine, str],
        selection: LabTaskSelection,
        task: ReviewerTask,
        expected: tuple[int, str, str, bytes] | None,
        *,
        owner: bool,
    ) -> ReviewerDispatch:
        """One lab request for the task, on the family's pinned model, with
        the mapping and key from the caller's one snapshot; the owner's own
        question is never held."""
        model = family_entry(selection.family).model
        profile = lab_profile(selection.engine, model, task)
        identity = (revision, selection.engine, model, profile)
        key = keys.get(selection.engine)
        if key is None:
            raise ReviewerAccessApplicationError("credential_unavailable", identity)
        self._admit(selection.engine, identity)
        try:
            client = self._lab_client(selection.engine, key, model)
        except Exception:
            raise ReviewerAccessApplicationError("unreachable", identity) from None

        def run(
            profile: bytes,
            instruction: bytes,
            packet: bytes,
            schema: bytes,
            images: tuple[tuple[str, str, bytes], ...],
            /,
            *,
            sent: Callable[[], object] | None = None,
        ) -> str:
            try:
                return self._answer(
                    task,
                    identity,
                    question_digest(
                        task,
                        instruction,
                        packet,
                        schema,
                        tuple(image for _name, _kind, image in images),
                    ),
                    lambda charge: (
                        client.run_description(
                            profile,
                            instruction,
                            packet,
                            schema,
                            charge=charge,
                            sent=sent,
                        )
                        if task == "description_rewrite"
                        else client.run(
                            profile,
                            instruction,
                            packet,
                            schema,
                            images,
                            charge=charge,
                            sent=sent,
                        )
                    ),
                    exempt=owner,
                )
            finally:
                client.close()

        self._hand_out(identity, client.close, expected)
        return ReviewerDispatch(
            revision,
            selection.engine,
            model,
            profile,
            run,
            client.close,
            self.counting(cast("ReviewerAnswerTask", task)),
        )

    def dispatch_description_rewrite(
        self,
        expected: tuple[int, str, str, bytes] | None = None,
        *,
        owner: bool = False,
    ) -> ReviewerDispatch:
        """The description question, refused unless it is still asked of
        ``expected``, the identity its request was prepared for; the owner's
        own Retry is never held, only limited (ADR-0120 decision 16)."""
        return self._dispatch_cover_observation(
            "description_rewrite", expected, owner=owner
        )

    def current_description_rewrite_identity(
        self,
    ) -> tuple[int, str, str, bytes] | None:
        return self._current_cover_observation_identity("description_rewrite")

    def current_cover_observation_identity(
        self,
    ) -> tuple[int, str, str, bytes] | None:
        """Return non-secret replay identity without constructing an engine."""
        return self._current_cover_observation_identity()

    def _current_cover_observation_identity(
        self,
        task: ReviewerTask = "cover_observation",
    ) -> tuple[int, str, str, bytes] | None:
        document, _key = self._snapshot()
        lab = _lab(getattr(document, task))
        if lab is not None:
            model = family_entry(lab.family).model
            self._require_revision(document.revision)
            return (
                document.revision,
                lab.engine,
                model,
                lab_profile(lab.engine, model, task),
            )
        selection = _openrouter(getattr(document, task))
        if selection is None:
            return None
        self._require_revision(document.revision)
        return (
            document.revision,
            "openrouter",
            selection.model,
            (
                openrouter_cover_profile(selection.model)
                if task == "cover_observation"
                else openrouter_profile(selection.model)
            ),
        )

    def cover_observation_ready(self) -> tuple[int, ReviewerEngine] | None:
        """The access revision and the service it runs on while a cover
        reviewer is selected with its key saved, else None (#2289).
        Preparation asks a failed cover answer again only while it is ready,
        of that service, whichever service gave the answer: while that
        service is paused (#2279), only its due check."""
        document, keys = self._keys()
        engine = _cover_engine(document, keys)
        return None if engine is None else (document.revision, engine)

    # --- Pauses (#2279) ---------------------------------------------------------

    def _hold(self, engine: ReviewerEngine) -> ReviewerHold | None:
        holds = cast(
            "tuple[ReviewerHold, ...]", self._serialized(self._repository.holds)
        )
        return next((hold for hold in holds if hold.engine == engine), None)

    def _admit(
        self,
        engine: ReviewerEngine,
        identity: tuple[int, str, str, bytes],
        early: bool = False,
    ) -> HoldReason | None:
        """Why the service is paused, while its check is due; None while it
        is not paused. Before its check is due the question is refused
        without being sent, and nothing is built for it, unless it may go
        ``early``."""
        hold = self._hold(engine)
        if hold is None:
            return None
        if hold.next_check_at > int(self._clock()) and not early:
            raise ReviewerAccessApplicationError(hold.reason, identity)
        return hold.reason

    def _hand_out(
        self,
        identity: tuple[int, str, str, bytes],
        close: Callable[[], None],
        expected: tuple[int, str, str, bytes] | None,
    ) -> None:
        """Hand out a question that is built: refused, and closed, if access
        changed or it is not the question ``expected``. A store that fails
        meanwhile closes it too. Its daily count and a paused service's
        check are taken with its charge, as it is sent (ADR-0120)."""
        try:
            current = self._repository.revision_is_current(identity[0])
        except BaseException:
            close()
            raise
        if not current or (expected is not None and identity != expected):
            close()
            raise ReviewerAccessApplicationError("access_changed", identity)

    def _charge(
        self,
        task: LimitedTask,
        identity: tuple[int, str, str, bytes],
        early: bool = False,
        *,
        exempt: bool = False,
    ) -> _QuestionCharge:
        """The question's charge: opened in one ledger transaction with its
        daily count and its paused service's check, on this clock; closed
        best effort, since the answer's outcome stands, and again at the
        next question or background wake when it met a held database."""
        revision, engine, model = identity[0], identity[1], identity[2]

        def opening(
            worst_case: int | None, exempt: bool
        ) -> OpenedQuestion | QuestionRefusal:
            # Every question passes here, and a taste question only here.
            self._close_left_open()
            return cast(
                "OpenedQuestion | QuestionRefusal",
                self._serialized(
                    lambda: self._repository.open_question(
                        task,
                        cast("ReviewerEngine", engine),
                        model,
                        revision,
                        int(self._clock()),
                        self._daily_requests[task],
                        worst_case,
                        early=early,
                        exempt=exempt,
                    )
                ),
            )

        def closing(
            charge_id: int,
            cost: int | None,
            settled: bool,
            question: str | None,
            checked: bool,
        ) -> bool | None:
            def close() -> bool | None:
                if settled:
                    return self._repository.settle_question(
                        charge_id,
                        cost,
                        question=question,
                        now=int(self._clock()),
                        checked=checked,
                    )
                self._repository.release_question(charge_id)
                return None

            try:
                return cast("bool | None", self._serialized(close))
            except ReviewerAccessBusyError:
                self._unclosed.append(close)
            except Exception:  # noqa: BLE001 - the question's outcome stands
                pass
            return None

        return _QuestionCharge(identity, opening, closing, exempt=exempt)

    def _answer(
        self,
        task: LimitedTask,
        identity: tuple[int, str, str, bytes],
        question: str,
        ask: Callable[[QuestionCharge], str],
        *,
        exempt: bool,
    ) -> str:
        """One question's answer. Held while a monthly limit is set and no
        read may ask, unless ``exempt``; at its task's daily limit, or with
        the monthly limit already used up, it is refused before any lookup;
        its charge counts it just before it is sent (#2773, ADR-0120)."""
        self._close_left_open()
        now = int(self._clock())
        try:
            held = not exempt and cast(
                "bool",
                self._serialized(lambda: self._repository.spending_held(task)),
            )
            capped = not held and cast(
                "bool",
                self._serialized(
                    lambda: self._repository.at_limit(
                        task, now, self._daily_requests[task]
                    )
                ),
            )
            used_up = not capped and cast(
                "bool",
                self._serialized(lambda: self._repository.spending_used_up(now)),
            )
        except Exception:
            raise ReviewerAccessApplicationError(
                "reviewer_access_invalid", identity
            ) from None
        if held:
            raise ReviewerAccessApplicationError("spending_held", identity)
        if capped:
            raise ReviewerAccessApplicationError("daily_limit", identity)
        if used_up:
            raise ReviewerAccessApplicationError("spending_limit", identity)
        charge = self._charge(task, identity, exempt=exempt)
        charge.question = question
        return self._settled(identity, charge, lambda: ask(charge))

    def _settled[Answer](
        self,
        identity: tuple[int, str, str, bytes],
        charge: _QuestionCharge,
        ask: Callable[[], Answer],
    ) -> Answer:
        """One sent question's answer. A credit refusal pauses the service
        (or, for its check, paces it on), and any answer ends its pause. One
        refused unsent as its charge opens records nothing.
        Recording a pause is best effort and never replaces the question's
        own outcome."""
        revision, engine = identity[0], cast("ReviewerEngine", identity[1])
        try:
            answer = ask()
        except OpenRouterReviewerError as error:
            if error.code in CREDIT_REFUSALS:
                reason = cast("CreditRefusal", error.code)
                self._best_effort(
                    lambda: self._repository.record_refusal(
                        engine,
                        reason,
                        revision,
                        int(self._clock()),
                        checked=charge.checked,
                    )
                )
            raise
        self._best_effort(
            lambda: self._repository.release_hold(
                engine,
                revision,
                int(self._clock()),
                confirmed=charge.confirmed is not False,
            )
        )
        return answer

    def _best_effort[Result](self, write: Callable[[], Result]) -> Result | None:
        try:
            return cast("Result", self._serialized(write))
        except Exception:  # noqa: BLE001 - the question's outcome stands
            return None

    def _close_left_open(self) -> None:
        """Close each charge whose closing met a held database, as it was
        reported, so the month stops counting the most it could cost (#2968).
        Held again, the rest wait for the next question or wake."""
        for _ in range(len(self._unclosed)):
            try:
                close = self._unclosed.popleft()
            except IndexError:
                return
            try:
                self._serialized(close)
            except ReviewerAccessBusyError:
                self._unclosed.append(close)
                return
            except Exception:  # noqa: BLE001 - left for the next start
                pass

    def paused_services(
        self, libraries: Collection[tuple[str, str]] | None = None
    ) -> tuple[dict[str, object], ...]:
        """Each paused service, why, and when its next question goes through:
        none for a service that asks about no cover, or whose failed cover
        answers no projection will reach, which only its next question or a
        check of its key ends. ``libraries``, the (connection, library) pairs
        Settings lists, leaves out the answers of a removed library."""
        document, keys = self._keys()
        holds = cast(
            "tuple[ReviewerHold, ...]", self._serialized(self._repository.holds)
        )
        covers = _cover_engine(document, keys)
        check_at = (
            cast(
                "int | None",
                self._serialized(
                    lambda: self._repository.cover_check_at(
                        document.revision, covers, int(self._clock()), libraries
                    )
                ),
            )
            if covers is not None and any(hold.engine == covers for hold in holds)
            else None
        )
        # While the cover limit refused a question today no failed cover is
        # due, so the check goes out at the next UTC midnight at the
        # earliest (#2773).
        now = int(self._clock())
        capped = check_at is not None and any(
            value.task == "cover_observation"
            for value in cast(
                "tuple[ReviewerDailyLimit, ...]",
                self._serialized(lambda: self._repository.limits_reached(now)),
            )
        )
        earliest = (now // 86_400 + 1) * 86_400 if capped else 0
        return tuple(
            {
                "service": hold.engine,
                "reason": hold.reason,
                "next_check_at": (
                    max(check_at, earliest)
                    if hold.engine == covers and check_at is not None
                    else None
                ),
            }
            for hold in holds
        )

    # --- Daily limits (#2773) ---------------------------------------------------

    def daily_limits(self) -> tuple[dict[str, object], ...]:
        """Each limited task at its daily limit today, and the UTC midnight
        its questions resume at. A limit the owner has raised since a request
        was refused is not shown, and neither is that of a task with no
        reviewer chosen: nothing it left out is asked for again."""
        now = int(self._clock())
        document, _keys = self._keys()
        reached = cast(
            "tuple[ReviewerDailyLimit, ...]",
            self._serialized(lambda: self._repository.limits_reached(now)),
        )
        return tuple(
            {
                "task": value.task,
                "limit": self._daily_requests[value.task],
                "reached_at": value.reached_at,
                "resumes_at": (now // 86_400 + 1) * 86_400,
            }
            for value in reached
            if value.requests >= self._daily_requests[value.task]
            and getattr(document, value.task) is not None
        )

    def resume_after_daily_limits(self) -> bool:
        """After a day the description limit refused requests on, ask once
        more each description it left without advice; whether it did. Read
        on the clock the limit was reached on."""
        now = int(self._clock())
        return cast(
            "bool",
            self._serialized(lambda: self._repository.resume_limited_descriptions(now)),
        )

    # --- The monthly limit (ADR-0120) ------------------------------------------

    def spending(self) -> ReviewerSpendingView:
        """The month's figures and where the limit stands, on this clock."""
        now = int(self._clock())
        return self._spending_view(
            now,
            lambda: self._repository.spending_month(now),
        )

    def _spending_view(
        self, now: int, month: Callable[[], SpendingMonth]
    ) -> ReviewerSpendingView:
        """The view over ``month``, read after the access document, with
        what waits and the estimates (ADR-0120 decisions 11 to 13)."""
        document, engines = cast(
            "tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]",
            self._serialized(self._repository.read),
        )
        figures = cast("SpendingMonth", self._serialized(month))
        group = cast(
            "SpendingGroup",
            self._serialized(lambda: self._repository.spending_group(now)),
        )
        return _spending_view(
            figures, now, document, self._asking(group, document, engines)
        )

    def _asking(
        self,
        group: SpendingGroup,
        document: ReviewerAccessDocument,
        engines: frozenset[ReviewerEngine],
    ) -> tuple[
        SpendingWaitingView | None, list[SpendingEstimateView], SpendingTasteView
    ]:
        counts: dict[ReviewerTask, int] = {
            "cover_observation": group.members[0],
            "description_rewrite": group.members[1],
        }
        waiting_questions = _waiting(group, document, counts)
        left = (
            None
            if group.limit.limit is None
            else max(group.limit.limit * 1_000_000_000 - group.used, 0)
        )
        waiting = (
            None
            if left is None or not sum(counts.values())
            else SpendingWaitingView(
                cover_observation=counts["cover_observation"],
                description_rewrite=counts["description_rewrite"],
                at_limit=not group.held,
                estimate=_bounded(estimate(waiting_questions)),
                fits=fits(waiting_questions, left),
                answer="without" if group.answer == "without" else None,
            )
        )
        rows: list[SpendingEstimateView] = []
        for task in ("cover_observation", "description_rewrite"):
            chosen: list[tuple[ReviewerEngine, str, ModelPrices | None]] = [
                (entry.engine, entry.model, lab_prices(entry.engine, entry.model))
                for entry in model_families().families
                if entry.engine in engines
            ]
            selection = _task_model(document, task)
            if selection is not None and selection[0] == "openrouter":
                chosen.append(selection)
            rows.extend(
                _estimate_row(task, service, model, prices, group)
                for service, model, prices in chosen
            )
        build = _profile_estimate(group, document)
        return (
            waiting,
            rows,
            SpendingTasteView(
                build=_bounded(build),
                # Said only while it can be true: a suggestions model is set
                # and the owner's press does not already let them out.
                suggestions_held=self._suggestions_held
                and document.cover_taste_judge is not None
                and not (group.answer == "ask" and group.pressed),
            ),
        )

    def set_monthly_limit(
        self, limit: int | None, expected_revision: int
    ) -> ReviewerSpendingView:
        """Set, change or remove the limit, refused on a moved revision. It
        changes nothing else; the group is weighed at once under the new
        limit, best effort, as the next wake does (decisions 1 and 15).
        Once saved, the answer is the month as it committed, or as that
        weighing left it."""
        now = int(self._clock())
        saved = cast(
            "SpendingMonth",
            self._serialized(
                lambda: self._repository.set_spending_limit(
                    limit, expected_revision, now
                )
            ),
        )

        def month() -> SpendingMonth:
            if self._best_effort(self.resume_after_spending):
                return (
                    self._best_effort(lambda: self._repository.spending_month(now))
                    or saved
                )
            return saved

        return self._spending_view(now, month)

    def ask_until_the_limit(self, expected_revision: int) -> ReviewerSpendingView:
        """The owner's press: every waiting question goes out, until the
        limit, refused on a moved limit revision (ADR-0120 decision 13)."""
        now = int(self._clock())
        # The press weighs and releases the group: the wake after it
        # weighs it again only once something it rests on moves.
        pressed, self._weighed = cast(
            "tuple[SpendingMonth, tuple[object, ...]]",
            self._serialized(
                lambda: self._repository.press_spending(expected_revision, now)
            ),
        )
        self._presses += 1
        self._notify_changed()
        return self._spending_view(now, lambda: pressed)

    def no_suggestions_due(self) -> None:
        """The judge found no suggestion to ask: none waits for the limit."""
        self._suggestions_held = False

    @property
    def presses(self) -> int:
        """The owner's presses in this process, counted once each commits."""
        return self._presses

    def answer_spending(self, answer: Literal["ask", "without"] | None) -> None:
        """The owner's answer at a click, once its work is queued: 'ask'
        lets the read ask, 'without' holds its questions until the month or
        the limit changes; none leaves it a read nobody confirmed."""
        if answer is not None:
            now = int(self._clock())
            self._serialized(lambda: self._repository.answer_spending(answer, now))

    def suggestions_cleared(self, due: int) -> bool:
        """Whether the cover suggestions due may be asked at this wake: no
        limit, an open window, the press, or their estimate fits; else they
        wait, and the taste page says so (ADR-0120 decision 16). Unread, they
        are held, the safe side."""
        now = int(self._clock())
        try:
            document, _engines = cast(
                "tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]",
                self._serialized(self._repository.read),
            )
            group = cast(
                "SpendingGroup",
                self._serialized(lambda: self._repository.spending_group(now)),
            )
        except ReviewerAccessRepositoryError:
            return False
        limit = group.limit.limit
        cleared = (
            limit is None
            or group.asking
            or (group.answer == "ask" and group.pressed)
            or (
                not group.reached
                and group.answer != "without"
                and fits(
                    _waiting(group, document, {"cover_taste_judge": due}),
                    limit * 1_000_000_000 - group.used,
                )
            )
        )
        self._suggestions_held = not cleared
        return cleared

    def resume_after_spending(self) -> bool:
        """At each background wake: where a read begins or ends, and the
        group weighed when it ended, the month or the limit moved, or it
        changed since it was last weighed; whether it was released."""
        self._close_left_open()
        now = int(self._clock())
        group = cast(
            "SpendingGroup | None",
            self._serialized(
                lambda: self._repository.spending_wake(now, self._weighed)
            ),
        )
        if group is None:
            return False
        if group.ended:
            self._read_ended = group.limit.revision
        elif self._read_ended == group.limit.revision:
            # That read's group is not settled yet: weighed as at its end.
            group = replace(group, ended=True)
        # Until it is settled, the next wake weighs it again.
        self._weighed = None
        document, _engines = cast(
            "tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]",
            self._serialized(self._repository.read),
        )
        release = _weigh(group, document)
        if release is None:
            # Weighed again only once something it rests on moves.
            self._weighed, self._read_ended = group.marker, None
            return False
        # Settled, what the group then rests on; moved, the next wake
        # weighs it again.
        self._weighed = self._serialized(
            lambda: self._repository.settle_spending_group(now, group.token, release)
        )
        if self._weighed is None:
            return False
        self._read_ended = None
        return release != "none"

    def revision_is_current(self, revision: int) -> bool:
        return cast(
            "bool",
            self._serialized(lambda: self._repository.revision_is_current(revision)),
        )

    def _replace_selection(
        self,
        expected_revision: int,
        selection: ReviewerTaskSelection | None,
        task: ReviewerTask = "cover_observation",
    ) -> tuple[ReviewerAccessDocument, bool]:
        document, _key = self._snapshot()
        replacement = ReviewerAccessDocument.model_validate(
            {
                **document.model_dump(),
                "revision": expected_revision + 1,
                task: selection,
                "cover_metadata": (
                    None if task == "cover_observation" else document.cover_metadata
                ),
                "description_metadata": (
                    None
                    if task == "description_rewrite"
                    else document.description_metadata
                ),
                "taste_metadata": (
                    None if task == "cover_taste_build" else document.taste_metadata
                ),
                "judge_metadata": (
                    None if task == "cover_taste_judge" else document.judge_metadata
                ),
            }
        )
        result = self._replace_document(replacement, expected_revision)
        self._notify_changed()
        return result

    def _probe_openrouter(
        self, key: str, model: str, task: ReviewerTask = "cover_observation"
    ) -> OpenRouterAccountStatus:
        client = self._openrouter_factory(key, model)
        try:
            return (
                client.probe_description()
                if task == "description_rewrite"
                else client.probe()
            )
        finally:
            client.close()

    def _openrouter_dispatch(
        self,
        revision: int,
        key: str,
        model: str,
        task: ReviewerTask = "cover_observation",
        *,
        owner: bool = False,
    ) -> ReviewerDispatch:
        client = self._openrouter_factory(key, model)
        identity = (
            revision,
            "openrouter",
            model,
            (
                openrouter_cover_profile(model)
                if task == "cover_observation"
                else openrouter_profile(model)
            ),
        )

        def run(
            profile: bytes,
            instruction: bytes,
            packet: bytes,
            schema: bytes,
            images: tuple[tuple[str, str, bytes], ...],
            /,
            *,
            sent: Callable[[], object] | None = None,
        ) -> str:
            try:
                return self._answer(
                    task,
                    identity,
                    question_digest(
                        task,
                        instruction,
                        packet,
                        schema,
                        tuple(image for _name, _kind, image in images),
                    ),
                    lambda charge: (
                        client.run_description(
                            profile,
                            instruction,
                            packet,
                            schema,
                            charge=charge,
                            sent=sent,
                        )
                        if task == "description_rewrite"
                        else client.run(
                            profile,
                            instruction,
                            packet,
                            schema,
                            images,
                            charge=charge,
                            sent=sent,
                        )
                    ),
                    exempt=owner,
                )
            finally:
                client.close()

        return ReviewerDispatch(
            revision,
            "openrouter",
            model,
            identity[3],
            run,
            client.close,
            self.counting(cast("ReviewerAnswerTask", task)),
        )


def resuming_after_reviewer_limits(
    access: ReviewerAccessOperations,
    wake: Callable[[int, Callable[[], object], bool], bool],
) -> Callable[[int, Callable[[], object], bool], bool]:
    """Preparation's background wake, first asking once more the
    descriptions a passed day's limit left without advice (#2773), then
    where a read begins or ends and the questions the monthly limit held or
    left out, weighed as asking first says (ADR-0120 S8 and S9). Each
    resume is retried at the next wake when it fails, and never holds up
    the work after it."""

    def resuming(now: int, changed: Callable[[], object], preparing: bool) -> bool:
        try:
            if access.resume_after_daily_limits():
                changed()
        except Exception:  # noqa: BLE001 - retried at the next wake
            pass
        try:
            if access.resume_after_spending():
                changed()
        except Exception:  # noqa: BLE001 - retried at the next wake
            pass
        return wake(now, changed, preparing)

    return resuming


def _cover_engine(
    document: ReviewerAccessDocument, keys: dict[ReviewerEngine, str]
) -> ReviewerEngine | None:
    """The service the cover reviewer runs on, while its key is saved."""
    lab = _lab(document.cover_observation)
    if lab is not None:
        engine: ReviewerEngine = lab.engine
    elif _openrouter(document.cover_observation) is not None:
        engine = "openrouter"
    else:
        return None
    return engine if engine in keys else None


def _openrouter_failure_status(
    model: str, error: OpenRouterReviewerError
) -> ReviewerEngineStatus:
    if error.code == "transport":
        state: ReviewerStatus = "unreachable"
        reason: ReviewerStatusReason = "unreachable"
    elif error.code in {"profile_mismatch", "malformed_request"}:
        state = "malformed_response"
        reason = "malformed_response"
    else:
        # The two adapter-only invocation failures were normalized above; the
        # remaining closed provider grammar is exactly the public status subset.
        state = cast("ReviewerStatus", error.code)
        reason = cast("ReviewerStatusReason", error.code)
    return ReviewerEngineStatus(
        engine="openrouter", state=state, reason=reason, model=model
    )


def _public_openrouter_failure(error: OpenRouterReviewerError) -> ReviewerAccessFailure:
    if error.code in {"transport", "unreachable"}:
        return "unreachable"
    if error.code in {"profile_mismatch", "malformed_request"}:
        return "malformed_response"
    return cast("ReviewerAccessFailure", error.code)


__all__ = [
    "CreditRefusal",
    "LimitedTask",
    "OpenedQuestion",
    "QuestionRefusal",
    "ReviewerDailyLimit",
    "ReviewerHold",
    "ReviewerSpendingView",
    "SpendingLimit",
    "SpendingMonth",
    "question_digest",
    "ReviewerAccessApplicationError",
    "ReviewerAccessOperations",
    "ReviewerAccessFailure",
    "LabClient",
    "LabFactory",
    "ReviewerAccessBusyError",
    "ReviewerAccessRepositoryError",
    "ReviewerAccessView",
    "ReviewerDispatch",
    "ReviewerLabAccessView",
    "ReviewerEngineStatus",
    "recognised_engine",
    "resuming_after_reviewer_limits",
    "OpenRouterRecommendation",
    "TasteJudgeClient",
]


def _cover_metadata(account: OpenRouterAccountStatus) -> CoverModelMetadata:
    return CoverModelMetadata.model_validate(
        {
            "model": account.model,
            "observed_at": account.observed_at,
            "prompt_price": account.prompt_price,
            "completion_price": account.completion_price,
            "image_price": account.image_price,
            "request_price": account.request_price,
        }
    )
