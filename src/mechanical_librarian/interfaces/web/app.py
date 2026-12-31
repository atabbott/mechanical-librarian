"""FastAPI adapter for exact-current review and one human decision command."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import stat
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractContextManager, asynccontextmanager, suppress
from contextvars import ContextVar
from ipaddress import IPv6Address, IPv6Network, ip_address
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Final,
    Literal,
    Self,
    TypeAlias,
    TypedDict,
    TypeVar,
    cast,
    get_args,
)
from urllib.parse import quote, urlencode, urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from fastapi import (
    Body,
    Cookie,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    Security,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.security import APIKeyCookie
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    StrictInt,
    StrictStr,
    TypeAdapter,
    ValidationError,
    create_model,
    model_validator,
)
from starlette.concurrency import run_in_threadpool
from starlette.types import Message, Receive, Scope, Send

from mechanical_librarian._version import REPOSITORY, release_tag, source_commit
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.contained_reviewer_contract import (
    CoverUnavailableReason,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousFieldActivitySchemaVersion,
)
from mechanical_librarian.application.cover_taste_switching import (
    PREVIEW_CHECKED,
    PREVIEW_SWITCHES,
    ReviewTastePreviewSchemaVersion,
)
from mechanical_librarian.application.duplicate_works import (
    ReviewDuplicatesSchemaVersion,
)
from mechanical_librarian.application.field_effects import GuardedApplicationError
from mechanical_librarian.application.file_health import (
    FILE_HEALTH_KINDS,
    FILE_HEALTH_PAGE_SIZE,
    MAX_FILE_HEALTH_AUTHORS,
    ReviewFileHealthSchemaVersion,
)
from mechanical_librarian.application.genre_answers import (
    GenreAnswerApplicationSchemaVersion,
    GenreAnswerRefused,
    GenreAnswerRequest,
)
from mechanical_librarian.application.genre_lists import (
    GenreListChangeRequest,
    GenreListChangeSchemaVersion,
    GenreListRefused,
    ReviewGenreListSchemaVersion,
    ReviewGenreSearchSchemaVersion,
    ReviewGenreUnknownSchemaVersion,
    ReviewGenreWorksSchemaVersion,
)
from mechanical_librarian.application.live_updates import (
    LiveUpdateCapacityError,
    LiveUpdateSubscription,
)
from mechanical_librarian.application.metadata_policy import (
    MetadataPolicyApplicationError,
    PolicyTransition,
    PreviewOutcomeSampleSchemaVersion,
)
from mechanical_librarian.application.name_variants import (
    ReviewNameVariantsSchemaVersion,
)
from mechanical_librarian.application.operations import OperationsError
from mechanical_librarian.application.review_application import (
    REVIEW_PREPARATION_SCHEMA,
    ReviewApplication,
    ReviewApplicationError,
    ReviewPreparationSchemaVersion,
)
from mechanical_librarian.application.review_covers import (
    SHOW_VERSIONS_LIMIT,
    ReviewCoverCalibrationSchemaVersion,
    ReviewCoversSchemaVersion,
)
from mechanical_librarian.application.review_web import (
    AutomaticWithheldCondition,
    HumanDecisionAckSchemaVersion,
    OwnerCredential,
    OwnerLinkHistoryEventSchemaVersion,
    OwnerVerifierStore,
    ReviewAttentionSchemaVersion,
    ReviewCaseDetailSchemaVersion,
    ReviewCaseEvidenceSchemaVersion,
    ReviewCaseHistorySchemaVersion,
    ReviewLibrarySchemaVersion,
    ReviewReportDetailSchemaVersion,
    ReviewWebError,
)
from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessApplicationError,
    ReviewerAccessOperations,
    ReviewerAccessRepositoryError,
    ReviewerAccessView,
    ReviewerLabAccessView,
    ReviewerSpendingView,
    TestedDescriptionModel,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterPublicFailure,
)
from mechanical_librarian.application.write_plan import PLAN_SOURCE_LABELS
from mechanical_librarian.domain.audio_health import MAX_HEALTH_OBSERVATIONS
from mechanical_librarian.domain.audio_inspection import (
    MAX_SIDECAR_NAME_CHARACTERS,
    SIDECAR_FIELDS,
    AudioSidecarRefusal,
)
from mechanical_librarian.domain.audiobook_corroboration import tight_runtime_distance
from mechanical_librarian.domain.cover_taste import (
    MAX_TASTE_RULE_CODE_POINTS,
    MAX_TASTE_RULE_NUMBER,
    MAX_TASTE_RULES,
    TASTE_FIRST_BUILD_DECISIONS,
    TASTE_JUDGE_MAX_RULES,
    TasteBuildFailure,
    TasteEditRefusal,
    TasteProvenance,
    TasteSection,
)
from mechanical_librarian.domain.description_advice import (
    AuthoredDescriptionDecision,
    DescriptionAdviceBinding,
    DescriptionAdviceCandidate,
)
from mechanical_librarian.domain.duplicate_works import DEFAULT_DUPLICATE_LEVEL
from mechanical_librarian.domain.field_effect import (
    SUPPORTED_DESTINATIONS,
    FieldEffectError,
    valid_activity_transition_id,
)
from mechanical_librarian.domain.human_decision import HumanDecisionEventSchemaVersion
from mechanical_librarian.domain.library_visit import ListingPositions
from mechanical_librarian.domain.metadata_policy import MetadataPolicyError
from mechanical_librarian.domain.metadata_report import MAX_AUDIO_SIDECARS
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
    ProviderAdapter,
    SecretWrite,
    SettingsView,
)
from mechanical_librarian.domain.review_field_classification import (
    ReviewFieldClassificationCause,
    ReviewFieldState,
)
from mechanical_librarian.domain.reviewer_access import (
    AnthropicFamily,
    CoverModelMetadata,
    LabEngine,
    OpenAIFamily,
    OpenRouterModelId,
)
from mechanical_librarian.domain.search_fold import search_fold
from mechanical_librarian.domain.upgrade_notice import (
    RESET_WORD_CHARACTERS_MAX,
    RESET_WORDS_MAX,
    UPGRADE_NOTICE_SCHEMA,
    ChangedOption,
    UpgradeNoticeSchemaVersion,
)
from mechanical_librarian.domain.value_flags import ValueFlagDestination, ValueFlagRule
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from mechanical_librarian.interfaces.web import (
    file_census,
    find_this_book,
    identifier_import,
    live_stream,
    review_frontend,
)
from mechanical_librarian.interfaces.web.react_assets import (
    ReactAssetBundle,
    ReactAssetError,
    ReactAssetLoader,
    ReactAssetRecovery,
)

_CASE_ID = re.compile(r"^review_case_[0-9a-f]{64}$")
# Sign-in returns only to a workspace page on this origin: a fixed first path
# segment and a query of URL-safe characters, never a scheme, host or "//"
# (#1371).
_RETURN_PATH = re.compile(
    r"/(?:library|settings|policy|activity|review/[A-Za-z0-9_-]{1,128})"
    r"(?:\?[A-Za-z0-9._~%!$&'()*+,;=:@/?-]{0,2048})?"
)
_DEFAULT_RETURN_PATH = "/library"
_RETIRED_ATTENTION_PATH = "/library?lens=all&attention=open"


def _return_path(value: str | None) -> str | None:
    if value is None or _RETURN_PATH.fullmatch(value) is None:
        return None
    return value


def _sign_in_location(request: Request) -> str:
    query = request.url.query
    requested = request.url.path + (f"?{query}" if query else "")
    if _return_path(requested) in (None, _DEFAULT_RETURN_PATH):
        return "/login"
    return "/login?next=" + quote(requested, safe="")


_COOKIE_NAME = "ml_session"
# Per request, `trust_boundary` installs a fresh cell and `_require_session`
# marks it once the request has authenticated an owner session. The cell is
# mutable because sync handlers and dependencies run in a copied context, where
# setting the variable itself would never reach the middleware (ADR-0091).
_OWNER_SESSION_AUTHENTICATED: ContextVar[list[bool] | None] = ContextVar(
    "owner_session_authenticated", default=None
)
_IMMUTABLE_CACHE = "private, max-age=31536000, immutable"
_REACT_ASSET_MEDIA_TYPES = {
    "script": "text/javascript",
    "style": "text/css",
    "font": "font/woff2",
}
_ShellResponse: TypeAlias = HTMLResponse | RedirectResponse

# The rule these were chosen by:
#
#   409 — the current recorded state refuses this effect; a decision changes it.
#   503 — the machinery could not answer; time or repair changes it.
#
# A suspended capability, a revoked authority and a withdrawn consent are
# permanent refusals an owner resolves and a retry never does, which is what
# RFC 9110 gives 409 for, so they sit with the state gates that already meant
# exactly that. `persistence` is the machinery failing to answer and stays 503.
# 403 was rejected: it would read plan-level consent as session-level auth.
#
# The rule decides these; it has not been applied to the whole guarded
# vocabulary, and saying otherwise would be the confident half-truth this set
# exists to remove. What is settled, and what is not:
#
#   Not reachable here. `authority_binding` and `claimed` look state-shaped but
#   no callable `field_effect_call` wraps can raise them -- the first is a
#   planning code and planning runs on the scheduler, the second belongs to
#   `abandon`, which no route calls. Their status is not a live question.
#   The `_stale` reasons (`dependency`, `target_changed`, ...) are not errors at
#   all: they are recorded on a 200 response, never raised.
#
#   Settled since (#2579). `manual_hold`, where nothing is held, and
#   `not_ready`, where nothing is prepared, are refused by the state the request
#   met, so both are 409.
#
#   Reachable and open. `enable`/`revoke` raise `consent` for malformed input,
#   where 409 asserts a state conflict about an argument the caller simply got
#   wrong. The `invalid_*` family answers 503 though it is client-shaped.
#   Neither was reclassified here: each needs a decision this change did not
#   take.
# (#678)
_FIELD_EFFECT_STATE_CONFLICT = frozenset(
    {
        "authority",
        "capability",
        "claim_conflict",
        "consent",
        "draining",
        "manual_hold",
        "not_ready",
        "not_retryable",
        "paused",
        "transition_conflict",
    }
)

_Result = TypeVar("_Result")
_SessionDependency: TypeAlias = Callable[[Request, str | None], str]


# The scope key a streamed body sets when it ends by an exception (#1336).
_ABORTED_BODY: Final = "mechanical_librarian.aborted_body"


class AbortedResponseBody(Exception):
    """A streamed body ended by an exception, so its response is not completed.

    The message names only the type of the original error, never a value.
    """


async def _marking_aborted(
    scope: Scope, content: AsyncIterator[bytes]
) -> AsyncIterator[bytes]:
    """Relay a route's body, marking the request before an exception leaves it.

    The middleware below shares this scope; ``_unless_aborted`` reads the mark
    once the relayed body has ended. A cancellation or a body closed early, as
    an abandoned download is, is not a fault and leaves no mark.
    """
    try:
        async for chunk in content:
            yield chunk
    except Exception as error:
        scope[_ABORTED_BODY] = type(error).__name__
        raise


async def _unless_aborted(
    scope: Scope, relayed: AsyncIterator[Any]
) -> AsyncIterator[Any]:
    """Re-yield a relayed body, then raise if the route marked it aborted.

    ``BaseHTTPMiddleware`` ends its relayed body normally when the inner app
    raises, and would then send the final frame. Raising here, before that
    frame, leaves the response unfinished, so the server closes the connection
    and a short file is never received as a complete one.
    """
    async for chunk in relayed:
        yield chunk
    aborted = scope.get(_ABORTED_BODY)
    if aborted is not None:
        raise AbortedResponseBody(f"response body aborted by {aborted}")


def _withhold_aborted_end(scope: Scope, response: Response) -> None:
    """Make a relayed response raise, not complete, when its route aborted it.

    For an ``@app.middleware("http")`` function, after ``call_next``: the
    relayed body then ends through ``_unless_aborted``.
    """
    relayed = getattr(response, "body_iterator", None)
    if relayed is not None:
        # Starlette's relay type is private, so the attribute is set by name.
        setattr(response, "body_iterator", _unless_aborted(scope, relayed))  # noqa: B010


class _ReleasingStreamingResponse(StreamingResponse):
    """Stop a streamed body's producer however the response ends (#1336).

    ``stop`` only sets a flag, so it runs even when an enclosing cancel scope
    skips every await; the producer then ends its read and releases its reader
    from its own thread.
    """

    def __init__(
        self,
        content: AsyncIterator[bytes],
        release: Callable[[], None],
        *,
        media_type: str,
        headers: dict[str, str],
    ) -> None:
        super().__init__(content, media_type=media_type, headers=headers)
        self._stop = release

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._stop()


class _LiveUpdateStreamingResponse(StreamingResponse):
    """Release a reserved reader even when the response never reaches its body."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        subscription: LiveUpdateSubscription,
        *,
        media_type: str,
        headers: dict[str, str],
    ) -> None:
        super().__init__(content, media_type=media_type, headers=headers)
        self._subscription = subscription

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._subscription.close()


class _LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    password: StrictStr = Field(min_length=1, max_length=1024)


class _PasswordChangeRequest(BaseModel):
    # No minimum on the new password or its confirmation: every rule failure
    # reaches the service and answers `invalid_password`.
    model_config = ConfigDict(extra="forbid", strict=True)
    current_password: StrictStr = Field(min_length=1, max_length=1024)
    new_password: StrictStr = Field(max_length=1024)
    confirmation: StrictStr = Field(max_length=1024)


REVIEW_SESSION_SCHEMA: Final = "review-session-v1"
# v3: the suggestion model's state and the suggestions confirmed (#1372 PR 4b).
# v4: whether switching by taste has its qualification record (#1372 PR 5).
# v5: whether an upgrade left earlier picks out of the count (#2039).
ReviewTasteProfileSchemaVersion = Literal["review-taste-profile-v5"]
REVIEW_TASTE_PROFILE_SCHEMA: Final[ReviewTasteProfileSchemaVersion] = (
    "review-taste-profile-v5"
)
MetadataPolicyNotebookSchemaVersion = Literal["metadata-policy-notebook-v2"]
METADATA_POLICY_NOTEBOOK_SCHEMA: Final[MetadataPolicyNotebookSchemaVersion] = (
    "metadata-policy-notebook-v2"
)
# v2: whether any per-work rows are left to retry (`items_present`, #2039).
# Not the transition id's hash input, which stays at its v1 label.
MetadataPolicyTransitionSchemaVersion = Literal["metadata-policy-transition-v2"]
METADATA_POLICY_TRANSITION_SCHEMA: Final[MetadataPolicyTransitionSchemaVersion] = (
    "metadata-policy-transition-v2"
)
# v2: embeds metadata-policy-transition-v2 (#2039).
MetadataPolicyActivationSchemaVersion = Literal["metadata-policy-activation-v2"]
METADATA_POLICY_ACTIVATION_SCHEMA: Final[MetadataPolicyActivationSchemaVersion] = (
    "metadata-policy-activation-v2"
)


class _ClosedModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _StoredDocumentCopy(_ClosedModel):
    """The browser's copy of a stored document, without its storage version.

    A stored document's `schema_version` guards the store, not the page: the
    bundle identity header already ties every page to this build. Projections
    hand a stored document as it was read, so its version is dropped here, and
    a storage version move changes neither this API nor the browser's fixtures
    (#1847). Response models only: a request is never silently trimmed.
    """

    @model_validator(mode="before")
    @classmethod
    def _without_storage_version(cls, value: object) -> object:
        if isinstance(value, dict) and "schema_version" in value:
            return {key: item for key, item in value.items() if key != "schema_version"}
        return value


_Model = TypeVar("_Model", bound=BaseModel)


def _browser_copy(
    model: type[BaseModel], base: type[_Model], **overrides: Any
) -> type[_Model]:
    """`model`'s fields under `base`, without `schema_version`, under its name.

    Derived rather than restated, so the browser's copy cannot drift from the
    domain model; the name keeps the OpenAPI component the browser decodes.
    """
    fields: dict[str, Any] = {
        name: (field.annotation, field)
        for name, field in model.model_fields.items()
        if name != "schema_version"
    }
    fields.update(overrides)
    return create_model(model.__name__, __base__=base, __module__=__name__, **fields)


def _stored_settings(body: BaseModel) -> OwnerSettingsDocument:
    """The owner settings document a browser body stands for."""

    return OwnerSettingsDocument.model_validate(
        {**body.model_dump(), "schema_version": OWNER_SETTINGS_SCHEMA}
    )


class _OwnerSettingsBody(_ClosedModel):
    """Owner settings as the browser reads and writes them.

    The storage version is the server's to add; the domain document's own
    checks run here, so a bad body is refused as the request it is.
    """

    @model_validator(mode="after")
    def _valid_document(self) -> Self:
        try:
            _stored_settings(self)
        except ValueError as error:
            # Pydantic's own error, re-raised as a value error this model owns.
            raise ValueError("invalid owner settings") from error
        return self


class _RunningBuild(_ClosedModel):
    """What Settings says is running: `version` only for a tagged release."""

    version: str | None
    commit: str | None
    source_url: str
    licence_url: str


if TYPE_CHECKING:
    # The checker reads each copy as its domain model, which has every field
    # the copy has but the Settings view's `running`, which `_settings_response`
    # adds as a plain dictionary.
    _OwnerSettingsDocumentCopy = OwnerSettingsDocument
    _SettingsViewCopy = SettingsView
    _DescriptionCandidateCopy = DescriptionAdviceCandidate
    _DescriptionDecisionCopy = AuthoredDescriptionDecision
else:
    _OwnerSettingsDocumentCopy = _browser_copy(
        OwnerSettingsDocument, _OwnerSettingsBody
    )
    _SettingsViewCopy = _browser_copy(
        SettingsView,
        _ClosedModel,
        document=(_OwnerSettingsDocumentCopy, ...),
        running=(_RunningBuild, ...),
    )
    _DescriptionCandidateCopy = _browser_copy(
        DescriptionAdviceCandidate, _StoredDocumentCopy
    )
    _DescriptionDecisionCopy = _browser_copy(
        AuthoredDescriptionDecision, _StoredDocumentCopy
    )


def _running_build() -> _RunningBuild:
    """The release this process runs, else its commit, and that source's address."""
    tag = release_tag()
    commit = source_commit()
    source = tag or commit or "main"
    return _RunningBuild(
        version=None if tag is None else tag.removeprefix("v"),
        commit=commit,
        source_url=f"{REPOSITORY}/tree/{source}",
        licence_url=f"{REPOSITORY}/blob/{source}/LICENSE",
    )


def _settings_response(view: object) -> dict[str, object]:
    """A Settings view for the browser: the document without its version, and
    the build that is running (#2910)."""
    return {
        **cast(SettingsView, view).model_dump(exclude={"document": {"schema_version"}}),
        "running": _running_build(),
    }


# Closed vocabularies the response models below state, so the generated
# browser decoders refuse what `http.ts` refuses (#1670). Each restates its
# producer's set rather than importing it: these models validate strictly,
# which would demand enum members where the projections hand strings.
# `tests/unit/test_response_schema_tightening.py` pins each to its producer.
_TargetDestination: TypeAlias = Literal[
    "title",
    "subtitle",
    "authors",
    "narrators",
    "series",
    "genres",
    "publishedYear",
    "publishedDate",
    "publisher",
    "description",
    "isbn",
    "asin",
    "language",
    "explicit",
    "tags",
    "cover",
]
_MediaKind: TypeAlias = Literal[
    "epub", "azw3", "mobi", "m4b", "m4a", "mp3", "audio", "unknown"
]
_SuspensionReason: TypeAlias = Literal[
    "connection_unavailable",
    "insufficient_permission",
    "field_unavailable",
    "unexpected_effect_behavior",
]
_Count: TypeAlias = Annotated[int, Field(ge=0)]
# A history instant, bounded as the browser bounds a date (8.64e12 ms).
_Instant: TypeAlias = Annotated[int, Field(ge=0, le=8_640_000_000_000)]
_Item = TypeVar("_Item")


def _distinct(values: list[_Item]) -> list[_Item]:
    """Refuse a repeated value where the schema states `uniqueItems`."""
    if len(set(values)) != len(values):
        raise ValueError("response list repeats a value")
    return values


# A recording reference is not blank and holds no C0 control or DEL. Explicit
# classes, not `\s` or lookaround, so the rust-regex validator here and the
# browser's `u` RegExp read it alike; the second class excludes what JavaScript
# `trim` removes.
_RECORDING_REFERENCE = (
    r"^[^\x00-\x1f\x7f]*"
    r"[^\x00-\x20\x7f"
    "\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
    r"][^\x00-\x1f\x7f]*$"
)


class _SettingsWriteRequest(_ClosedModel):
    expected_revision: StrictInt = Field(ge=1)
    document: _OwnerSettingsDocumentCopy
    secrets: list[SecretWrite] = Field(max_length=32)


class _ProviderRecoveryRetryRequest(_ClosedModel):
    expected_generation: StrictInt = Field(ge=1)


class _AppearanceResponse(_ClosedModel):
    reduced_motion: Literal["follow_system", "always_reduced"]


class _ReviewerRevisionRequest(_ClosedModel):
    expected_revision: StrictInt = Field(ge=1)


class _SpendingLimitRequest(_ClosedModel):
    """The monthly limit in whole US dollars, or null for none, at the
    revision the owner saw (ADR-0120)."""

    limit: StrictInt | None = Field(ge=1, le=10_000)
    expected_revision: StrictInt = Field(ge=0, le=2**53 - 1)


class _SpendingAskRequest(_ClosedModel):
    """The press, Ask until the limit, at the limit revision the owner saw
    (ADR-0120 decision 13)."""

    expected_revision: StrictInt = Field(ge=0, le=2**53 - 1)


# The owner's answer at a click that starts paid work, when the estimate did
# not fit what is left; none is a read nobody confirmed (decision 12).
_SpendingAnswer = Literal["ask", "without"] | None

_ReviewerTaskName = Literal[
    "cover_observation", "description_rewrite", "cover_taste_build", "cover_taste_judge"
]


class _ReviewerSelectionRequest(_ReviewerRevisionRequest):
    task: _ReviewerTaskName = "cover_observation"
    spending: _SpendingAnswer = None
    # Turning a task off is the only selection made here; OpenRouter is chosen
    # with its key and model through its own route (ADR-0109).
    engine: None


class _OpenRouterModelRequest(_ReviewerRevisionRequest):
    task: _ReviewerTaskName = "cover_observation"
    api_key: SecretStr = Field(json_schema_extra={"writeOnly": True})
    model: OpenRouterModelId


class _OpenRouterWriteRequest(_ReviewerRevisionRequest):
    task: _ReviewerTaskName = "cover_observation"
    # Empty reuses the saved key; without a model only the key is saved.
    api_key: SecretStr = Field(json_schema_extra={"writeOnly": True})
    model: OpenRouterModelId | None = None
    spending: _SpendingAnswer = None


# A lab write names a family and task together, or neither to save only the
# key; the application refuses exactly one.
class _AnthropicWriteRequest(_ReviewerRevisionRequest):
    task: _ReviewerTaskName | None = None
    # Empty reuses the saved Anthropic key.
    api_key: SecretStr = Field(json_schema_extra={"writeOnly": True})
    family: AnthropicFamily | None = None
    spending: _SpendingAnswer = None


class _OpenAIWriteRequest(_ReviewerRevisionRequest):
    task: _ReviewerTaskName | None = None
    # Empty reuses the saved OpenAI key.
    api_key: SecretStr = Field(json_schema_extra={"writeOnly": True})
    family: OpenAIFamily | None = None
    spending: _SpendingAnswer = None


class _SeriesValue(_ClosedModel):
    name: str = Field(max_length=512)
    sequence: str | None = Field(max_length=512)


class _TargetField(_ClosedModel):
    destination: _TargetDestination
    state: Literal[
        "value", "missing", "null", "empty", "unloaded", "malformed", "oversized"
    ]
    value: str | bool | list[str] | list[_SeriesValue] | None
    # A description's formatted copy, which its card shows (#1995).
    formatted: Annotated[str, Field(max_length=16_384)] | None = None

    @model_validator(mode="after")
    def formatted_description(self) -> _TargetField:
        if self.formatted is not None and self.destination != "description":
            raise ValueError("only a description carries a formatted copy")
        return self


class _ProposedValue(_ClosedModel):
    kind: str = Field(max_length=64)
    value: (
        Annotated[str, Field(max_length=16_384)]
        | bool
        | Annotated[list[Annotated[str, Field(max_length=512)]], Field(max_length=128)]
        | Annotated[list[_SeriesValue], Field(max_length=128)]
    )


class _EmptyValue(_ClosedModel):
    """An owner's clear: it empties the field and carries no value (ADR-0105)."""

    kind: Literal["empty"]
    value: None


# What an owner decision may select: a proposed value, or the owner's clear.
# Automatic projections keep `_ProposedValue`, which has no empty kind.
_OwnerValue: TypeAlias = _EmptyValue | _ProposedValue


# Every owner decision outcome, `reject` as readable history and `pin` and
# `unpin` as standing instructions (ADR-0085, Amendment 2).
_HumanDecisionOutcome: TypeAlias = Literal[
    "accept", "keep_current", "reject", "owner_entered", "withdraw", "pin", "unpin"
]


# What an owner decision may go on to do. `settled` is only ever a carried
# decision's: it settles the field and plans nothing (ADR-0108).
_DecisionApplication: TypeAlias = Literal["apply", "recorded_only", "settled"]


class _DecisionProjection(_ClosedModel):
    actor: str
    application: _DecisionApplication
    application_reason: str | None = Field(default=None, max_length=256)
    decision_id: str
    destination: str
    occurred_at: int
    outcome: _HumanDecisionOutcome
    proposal_id: str
    review_case_id: str
    selected_value: _OwnerValue | None
    target_fingerprint: str


class _AutomaticDecisionProjectionBase(_ClosedModel):
    candidate_id: str | None
    decision_id: str
    destination: str
    occurred_at: int
    outcome: str
    proposal_id: str
    review_case_id: str
    selected_value: _ProposedValue | None
    target_fingerprint: str


class _AutomaticDecisionProjection(_AutomaticDecisionProjectionBase):
    destination: Literal[
        "title",
        "subtitle",
        "authors",
        "narrators",
        "series",
        "genres",
        "publishedYear",
        "publishedDate",
        "publisher",
        "description",
        "isbn",
        "asin",
        "language",
        "explicit",
        "tags",
    ]
    outcome: Literal["candidate", "keep_current", "ignore"]


class _CoverAutomaticDecisionProjection(_AutomaticDecisionProjectionBase):
    candidate_id: str
    destination: Literal["cover"]
    outcome: Literal["candidate"]
    supersedes_decision_id: str | None


class _AutomaticPauseRequest(_ClosedModel):
    paused: bool


class _AutomaticRecoveryRequest(_ClosedModel):
    category: StrictStr | None


class _AutomaticSuspendRequest(_ClosedModel):
    category: StrictStr | None = None
    reason: StrictStr = Field(min_length=1, max_length=256)


class _ActivityConsentGrant(_ClosedModel):
    library: StrictStr = Field(min_length=1, max_length=128)
    destinations: list[StrictStr] = Field(min_length=1, max_length=64)


class _ActivityConsentRequest(_ClosedModel):
    grants: list[_ActivityConsentGrant] = Field(min_length=1, max_length=64)


class _CoverIdentity(_ClosedModel):
    candidate_reference: str
    evidence_references: list[str]
    outcome: Literal[
        "verified_manifestation_match",
        "verified_work_match",
        "title_creator_work_match",
        "plausible_match",
        "unknown",
        "conflict",
    ]
    preview_reference: str
    reasons: list[str]


class _CoverObservation(_ClosedModel):
    candidate_reference: str
    composition: Literal["dense", "minimal", "unknown"]
    cover_text_language: Literal[
        "english", "non_english", "multiple", "no_visible_title", "unknown"
    ]
    explicit_imagery: Literal["absent", "suggestive", "explicit", "unknown"]
    format_branding: Literal["absent", "text_edition", "audiobook", "unknown"]
    medium: Literal["illustrated", "mixed", "photographic", "typographic", "unknown"]
    overlay_marking: Literal["absent", "present", "unknown"]
    placeholder: Literal["absent", "present", "unknown"]
    preview_sha256: str
    preview_variant: str
    promotional_text: Literal["absent", "present", "unknown"]
    reproduction: Literal["clean", "degraded", "unknown"]
    series_styling: Literal["standalone", "series_branded", "omnibus_or_set", "unknown"]
    thumbnail_legibility: Literal["legible", "illegible", "unknown"]
    tie_in_branding: Literal["absent", "present", "unknown"]


class _CoverCandidate(_ClosedModel):
    artifact_id: str
    # A retained candidate is the original an automatic switch replaced: the
    # owner's way back, with no identity, rank or reviewer evidence (#1363).
    # A larger copy is a larger original of the current cover's own picture,
    # which the packet does not review on its own (#1363, Codex P2).
    candidate_kind: Literal["candidate", "larger_copy", "retained"]
    deterministic_citations: list[str]
    deterministic_rank: int | None = Field(ge=0)
    deterministic_rank_key: list[int | str] | None = Field(min_length=7, max_length=7)
    # A retained original the decoder refused has no size or preview (#1362).
    height: _Count | None
    identity: _CoverIdentity | None
    incumbent: bool
    match_state: Literal["same_edition", "same_book", "match_not_confirmed"]
    # A proposed cover from the exactly matched book of an audiobook with no
    # admitted recording, or one whose source record has the book's title and
    # author at the chosen Book matching level; display only, its identity and
    # match state stay as stated (#1642, #1355).
    match_reason: (
        Literal[
            "matched_book",
            "title_and_author",
        ]
        | None
    )
    observation: _CoverObservation | None
    original_sha256: str
    ordinal: _Count
    preview_sha256: str | None
    reference: str
    selectable: bool
    manual_eligible: bool
    source_kinds: list[
        Literal[
            "abs",
            "epub",
            "hardcover",
            "open_library",
            "inventaire",
            "audible_catalog",
            "itunes_search",
            "retained",
        ]
    ]
    state: Literal["acceptable", "available", "excluded", "recommended"]
    transport_sha256: str | None
    width: _Count | None

    @model_validator(mode="after")
    def preview_only_missing_from_retained(self) -> _CoverCandidate:
        missing = {
            self.height is None,
            self.preview_sha256 is None,
            self.transport_sha256 is None,
            self.width is None,
        }
        if missing == {True, False} or (
            True in missing and self.candidate_kind != "retained"
        ):
            raise ValueError("cover candidate preview is incomplete")
        return self


class _CoverOmission(_ClosedModel):
    preview_bytes: int | None = None
    preview_sha256: str | None = None
    reason: str
    reference: str
    retained_reference: str | None = None


class _CoverIncumbent(_ClosedModel):
    reference: str | None
    state: Literal["absent", "available", "unavailable"]


class _CoverPolicyPreferences(_StoredDocumentCopy):
    avoid_promotional_text: bool
    avoid_tie_in_branding: bool
    current_protection: Literal["protected", "unprotected", "proposals_only"]
    prefer_edition: bool
    prefer_minimal_composition: bool


_CoverStageReason = Literal[
    "title_names_other_work",
    "current_contradicted",
    "unreadable",
    "wrong_shape",
    "below_floor",
    "edition_language",
    "sharper_copy",
    "edition_preference",
]


class _CoverStageGroup(_ClosedModel):
    members: list[str] = Field(min_length=2, max_length=14)
    representative: str


class _CoverStageExclusion(_ClosedModel):
    exclusion: Literal[
        "wrong_shape", "below_floor", "edition_language", "omnibus_volume"
    ]
    reference: str


class _CoverStage(_ClosedModel):
    choice: str | None
    edition_preferred: bool
    exclusions: list[_CoverStageExclusion] = Field(max_length=13)
    groups: list[_CoverStageGroup] = Field(max_length=13)
    issues: list[
        Literal[
            "title_names_other_work",
            "current_contradicted",
            "unreadable",
            "wrong_shape",
            "below_floor",
            "edition_language",
            "sharper_copy",
        ]
    ] = Field(max_length=7)
    # The edition language a reason names, only when that is an issue.
    language: str | None = Field(max_length=280)
    outcome: Literal["keep", "replace", "suggest", "hold", "fill", "empty"]
    reason: _CoverStageReason | None


class _CoverPolicyReport(_StoredDocumentCopy):
    acceptable_candidate_references: Annotated[
        list[str],
        Field(json_schema_extra={"uniqueItems": True}),
        AfterValidator(_distinct),
    ]
    actual_target_state: Literal["known_empty", "confirmed", "unknown"]
    cover_packet_reference: str
    identity_classifier_reference: str
    identity_report_sha256: str
    observation_report_sha256: str | None
    observation_taxonomy_reference: str
    owner_ready: bool
    policy_reference: str
    reasons: list[Annotated[str, Field(max_length=128)]] = Field(max_length=32)
    recommended_candidate_reference: str | None
    stage: _CoverStage
    status: Literal["recommended", "abstained"]


class _CoverTasteReason(_ClosedModel):
    number: StrictInt = Field(ge=1, le=MAX_TASTE_RULE_NUMBER)
    # The rule's section, so an avoided look reads as one (#1372 PR 4b).
    section: TasteSection
    # The rule as the verdict's profile version stored it, shown as text.
    text: StrictStr = Field(min_length=1, max_length=MAX_TASTE_RULE_CODE_POINTS)


class _CoverTasteSuggestion(_ClosedModel):
    """The cover the taste judge suggests and the rules it cited (J8)."""

    verdict_id: StrictStr = Field(pattern=r"^taste_verdict_[0-9a-f]{32}$")
    # The profile version the verdict was made under, and the one in use: a
    # suggestion from an older version is marked as such (Q4).
    version: StrictInt = Field(ge=1)
    version_in_use: StrictInt = Field(ge=1)
    candidate_reference: StrictStr = Field(min_length=1, max_length=512)
    strength: Literal["strong", "likely"]
    rules: list[_CoverTasteReason] = Field(min_length=1, max_length=3)


class _CoverConsiderationResponse(_StoredDocumentCopy):
    # Twelve reviewed previews, at most one larger copy of the current
    # picture and at most one retained original.
    candidates: list[_CoverCandidate] = Field(max_length=14)
    choice_contexts: list["_ChoiceContext"]
    consideration_id: str
    current: bool
    incumbent: _CoverIncumbent
    omissions: list[_CoverOmission]
    policy: _CoverPolicyReport | None
    policy_preferences: _CoverPolicyPreferences
    policy_reference: str
    provider_fetching: bool
    ready: bool
    reviewer_engine: Literal["codex", "anthropic", "openai", "openrouter"] | None
    reviewer_model: str | None = Field(max_length=256)
    reviewer_access_revision: StrictInt | None = Field(ge=0)
    # The daily and monthly limits' refusals, and a pause for charges the
    # service did not confirm, are never a provider's (#2773, ADR-0120).
    reviewer_failure_code: (
        OpenRouterPublicFailure
        | Literal[
            "daily_limit", "spending_limit", "spending_held", "unconfirmed_charges"
        ]
        | None
    ) = None
    reviewer_status: Literal["completed", "failed", "unavailable"]
    reviewer_unavailable_reason: CoverUnavailableReason | None
    supersedes_id: str | None
    target_fingerprint: str


class _SelectedDescriptionAdvice(_ClosedModel):
    candidate: _DescriptionCandidateCopy
    binding: DescriptionAdviceBinding
    current: bool
    # The advice's formatted copy and visible text, as it is shown and
    # written (#1995); both null where the reader refuses the text.
    formatted: Annotated[str, Field(max_length=16_384)] | None
    visible_text: Annotated[str, Field(max_length=16_384)] | None


class _DescriptionAdviceResponse(_ClosedModel):
    # The attempt's half is null where no advice ran on the case and the
    # owner's choice carries from an earlier reading (#2172).
    state: Literal["requested", "running", "succeeded", "failed", "interrupted"] | None
    failure: (
        Literal[
            "unavailable",
            "invalid_output",
            "daily_limit",
            "spending_limit",
            "spending_held",
            "unconfirmed_charges",
            "interrupted",
        ]
        | None
    )
    engine: Literal["anthropic", "openai", "openrouter"] | None
    model: str | None = Field(max_length=256)
    attempt_id: str | None = Field(pattern=r"^description_attempt_[0-9a-f]{32}$")
    current: bool
    candidate: _DescriptionCandidateCopy | None
    binding: DescriptionAdviceBinding
    selection: _DescriptionDecisionCopy | None
    selected_advice: _SelectedDescriptionAdvice | None
    application_outcome: Literal["verified", "no_change_required"] | None
    # The candidate's formatted copy, and whether its text can be written at
    # all: text the description reader refuses can't be chosen (#1995).
    formatted: Annotated[str, Field(max_length=16_384)] | None
    # The text that is written where the advice has no copy (#1995).
    visible_text: Annotated[str, Field(max_length=16_384)] | None
    readable: bool

    @model_validator(mode="after")
    def coherent_advice(self) -> _DescriptionAdviceResponse:
        if (self.selection is None) != (self.selected_advice is None):
            raise ValueError("description selection snapshot mismatch")
        if (
            self.selection is not None
            and self.selected_advice is not None
            and (
                self.selection.candidate_id
                != self.selected_advice.candidate.candidate_id
                or self.selection.binding != self.selected_advice.binding
            )
        ):
            raise ValueError("description selection snapshot mismatch")
        if self.application_outcome is not None and self.selection is None:
            raise ValueError("description outcome requires selection")
        attempt = (self.state, self.engine, self.model, self.attempt_id)
        if any(part is None for part in attempt) and any(
            part is not None for part in attempt
        ):
            raise ValueError("description attempt mismatch")
        if self.attempt_id is None and (
            self.failure is not None
            or self.candidate is not None
            or self.current
            or self.selection is None
        ):
            raise ValueError("description attempt mismatch")
        if self.candidate is not None and (
            self.candidate.attempt_id != self.attempt_id
            or self.candidate.engine != self.engine
            or self.candidate.model != self.model
        ):
            raise ValueError("description candidate attempt mismatch")
        return self


class _DescriptionSelectionRequest(_ClosedModel):
    candidate_id: str = Field(pattern=r"^description_candidate_[0-9a-f]{64}$")
    binding: DescriptionAdviceBinding


class _DescriptionRetryAcknowledgement(_ClosedModel):
    queued: Literal[True]


class _OwnerSuggestion(_ClosedModel):
    rule: Literal[
        "title_case", "strip_part", "split_author", "combined", "previous", "pinned"
    ]
    value: StrictStr = Field(min_length=1, max_length=512)


class _OwnerEntry(_ClosedModel):
    max_characters: Literal[512]
    suggestions: list[_OwnerSuggestion] = Field(max_length=6)


class _OwnerSubsetOption(_ClosedModel):
    value: StrictStr = Field(min_length=1, max_length=1024)
    current: StrictBool
    proposed: StrictBool
    previous: StrictBool


class _OwnerSubset(_ClosedModel):
    max_items: Literal[32]
    options: list[_OwnerSubsetOption] = Field(min_length=1, max_length=160)


class _OwnerNames(_ClosedModel):
    """Names entry, one per line in the owner's order (ADR-0105).

    It opens with the field's current names; `previous` is what the field
    held before its latest verified write, when that was a list of names.
    """

    max_items: Literal[32]
    max_characters: Literal[512]
    previous: list[Annotated[StrictStr, Field(min_length=1, max_length=512)]] | None = (
        Field(max_length=32)
    )


class _OwnerSeries(_ClosedModel):
    """Series entry: names, each with an optional number (#2110).

    It opens with the field's current series. `offered` is each series a source
    gives that the field does not list so; `previous` is what the field held
    before its latest verified write, and `pinned` what a changed pin keeps.
    """

    max_items: Literal[16]
    max_characters: Literal[512]
    max_number_bytes: Literal[128]
    offered: list[_SeriesValue] = Field(max_length=16)
    previous: list[_SeriesValue] | None = Field(max_length=16)
    pinned: list[_SeriesValue] | None = Field(max_length=16)


class _OwnerControl(_ClosedModel):
    """F59's owner controls for one field; each part is offered or null.

    `current` is the value owner entry compares with, raw: the case's value,
    or on the case that wrote the field, the written value (ADR-0105). `clear`
    says an empty value is accepted here.
    """

    entry: _OwnerEntry | None
    subset: _OwnerSubset | None
    names: _OwnerNames | None
    series: _OwnerSeries | None
    clear: StrictBool
    current: StrictStr | list[StrictStr] | list[_SeriesValue] | None
    withdraw: Literal["available", "in_progress", "written"] | None


class _FieldPin(_ClosedModel):
    """An owner pin: in force here, waiting to be read back, or changed."""

    state: Literal["in_force", "waiting", "changed"]
    value: _TargetField


class _PinControl(_ClosedModel):
    pin: Literal["available", "change_waiting"] | None
    unpin: StrictBool


class _AskedAgainEarlier(_ClosedModel):
    """The record's earlier answer a field is asked again over: what the
    owner did, the value (a keep's is the one its case showed; a decline has
    none) and the day, its root original's for a carried answer."""

    outcome: Literal["accept", "keep_current", "reject", "owner_entered"]
    value: _OwnerValue | None
    occurred_at: StrictInt = Field(ge=0)


class _AskedAgain(_ClosedModel):
    """Why the record's earlier answer is asked again (contract #2039 3.1)."""

    reason: Literal[
        "question_changed",
        "target_changed",
        "withdrawn",
        "resume_failed",
        "retired",
        "matching_changed",
        "other",
    ]
    earlier: _AskedAgainEarlier


class _FieldAskedAgain(_AskedAgain):
    """The case page's `asked_again`: a cover's also names the picture of the
    earlier choice, served by case at /api/v1/covers/earlier-choice, or null
    where there is none to serve (#2154, Q2 B)."""

    picture_url: (
        Annotated[
            str,
            Field(
                pattern=r"^/api/v1/covers/earlier-choice\?case=review_case_[0-9a-f]{64}$"
            ),
        ]
        | None
    )


class _ReviewField(_ClosedModel):
    classification: ReviewFieldState
    classification_cause: ReviewFieldClassificationCause
    classification_reason: str
    current: _TargetField
    # The current ISBN or ASIN is stored text that is not a valid one (#2429).
    current_not_valid: bool = False
    deterministic_disposition: Literal[
        "propose_change",
        "acceptable_choice",
        "unresolved_choice",
        "keep",
        "reject",
        "defer",
        "ineligible",
    ]
    destination: _TargetDestination
    # Exactly none or both, in this order. Each tuple validates leniently so
    # the projection's list is read as one; the model is strict otherwise.
    decision_actions: (
        Annotated[tuple[()], Field(strict=False)]
        | Annotated[
            tuple[Literal["keep_current"], Literal["accept"]], Field(strict=False)
        ]
    )
    editable: bool
    effect_capability: Literal["allowed", "unavailable", _SuspensionReason]
    human_decision: _DecisionProjection | None
    inventory_role: Literal["primary", "contextual"]
    automatic_decision: (
        _AutomaticDecisionProjection | _CoverAutomaticDecisionProjection | None
    )
    automatic_withheld_reason: str | None = Field(default=None, max_length=512)
    automatic_withheld_condition: AutomaticWithheldCondition | None
    earlier_automatic_value: _ProposedValue | None = None
    automatic_selection_sources: list[str]
    manual_hold: bool
    manual_return_requested: bool
    manual_return_failed: bool
    # The record's open Resume for the field failed, offered or not (ADR-0108).
    resume_failed: bool
    # Why the record's earlier answer is asked again, on a field asked for
    # that reason (ADR-0108; v17).
    asked_again: _FieldAskedAgain | None
    manual_required: bool
    needs_attention: bool
    navigation_role: Literal["attention", "inspect"]
    notices: list[str]
    owner_control: _OwnerControl | None
    # The case wrote this field itself (#1523).
    written_by_case: bool
    # The value the case read is a description a restore can't write (#1424).
    restore_unavailable: bool
    pin: _FieldPin | None
    # A refused pin waits only for the next scan: the change is written (#1984).
    change_written: bool
    pin_control: _PinControl | None
    # The owner's accept holds the value already written (ADR-0105).
    no_change_required: bool = False
    proposed_values: list[_ProposedValue]
    # Each proposed description's formatted copy, beside its value (#1995).
    proposed_formatted: list[Annotated[str, Field(max_length=16_384)] | None]
    choice_contexts: list["_FieldChoiceContext"]
    provenance: list[str]
    preservation_only: bool
    corroboration_sources: list[str]
    # The digest a choice on this field binds (#1355, S10).
    offer_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    proposal_id: str
    target_fingerprint: str
    uncertainty: list[str]
    current_cover_selection_id: str | None = None
    current_cover_selection_artifact_id: str | None = None
    cover_consideration: _CoverConsiderationResponse | None = None
    # The taste judge's pending suggestion for this comparison (#1372 PR 4b).
    cover_taste_suggestion: _CoverTasteSuggestion | None = None
    description_advice: _DescriptionAdviceResponse | None = None


_ClaimBasis = Literal[
    "opening_matter",
    "package_metadata",
    "target_metadata",
    "embedded_tag",
    "sidecar",
    "path",
    "prior_admission",
    "kindle_header",
]


class _EvidencePassage(_ClosedModel):
    """The words in the owner's file a value was read from, and where."""

    basis: _ClaimBasis
    text: str = Field(max_length=512)


class _ChoiceEvidence(_ClosedModel):
    language: str | None
    observation: str
    # Null when the file's words say no more than the value.
    passage: _EvidencePassage | None = None
    role: Literal["external_corroboration", "local_presence", "external_observation"]
    source: str


class _ChoiceContext(_ClosedModel):
    alternative_id: str | None
    evidence: list[_ChoiceEvidence]
    limitations: list[str]
    rationale: str
    recommendation: Literal["no_recommendation", "recommended"]
    recommendation_reason: str
    selection: Literal["current", "proposed"]


class _FieldChoiceContext(_ChoiceContext):
    # A choice Book matching offers names its basis; the copy stays in the
    # browser (#1355).
    match_basis: Literal["title_and_author"] | None


class _TargetIdentity(_ClosedModel):
    authors: list[Annotated[str, Field(max_length=512)]] = Field(max_length=128)
    connection: str = Field(max_length=512)
    item: str = Field(max_length=512)
    library: str = Field(max_length=512)
    library_display_name: str | None = Field(default=None, max_length=512)
    media_kind: _MediaKind
    title: str = Field(max_length=512)


class _RecordingIdentityBasis(_ClosedModel):
    basis: Literal["chapter_runtime_and_structure"]
    provider: StrictStr = Field(
        min_length=1, max_length=128, pattern=_RECORDING_REFERENCE
    )
    candidate: StrictStr = Field(
        min_length=1, max_length=128, pattern=_RECORDING_REFERENCE
    )

    @model_validator(mode="after")
    def canonical_references(self) -> Self:
        for value in (self.provider, self.candidate):
            if not value.strip() or any(
                ord(character) < 32 or ord(character) == 127 for character in value
            ):
                raise ValueError("recording identity reference is invalid")
        return self


class _AdmissionSearched(_ClosedModel):
    # The text an alternative route searched with (#1723): a title, the
    # companion's title and authors, or the ISBN the companion EPUB states.
    title: StrictStr | None = Field(max_length=512)
    authors: list[Annotated[StrictStr, Field(max_length=512)]] | None = Field(
        max_length=128
    )
    isbn: StrictStr | None = Field(pattern=r"^(?:[0-9]{13}|[0-9]{9}[0-9X])$")

    @model_validator(mode="after")
    def one_shape(self) -> Self:
        if (self.isbn is None) == (self.title is None) or (
            self.authors is not None and (self.title is None or not self.authors)
        ):
            raise ValueError("admission search is inconsistent")
        return self


class _RecordingAdmissionBasis(_ClosedModel):
    basis: Literal[
        "companion_isbn_work",
        "companion_work",
        "companion_title",
        "path_leaf",
        "title_tag",
    ]
    searched: _AdmissionSearched
    provider: StrictStr = Field(
        min_length=1, max_length=128, pattern=_RECORDING_REFERENCE
    )
    candidate: StrictStr = Field(
        min_length=1, max_length=128, pattern=_RECORDING_REFERENCE
    )

    @model_validator(mode="after")
    def consistent_search(self) -> Self:
        searched = self.searched
        if (self.basis == "companion_isbn_work") != (searched.isbn is not None) or (
            self.basis == "companion_work"
        ) != (searched.authors is not None):
            raise ValueError("admission search does not match its basis")
        for value in (self.provider, self.candidate):
            if not value.strip() or any(
                ord(character) < 32 or ord(character) == 127 for character in value
            ):
                raise ValueError("recording admission reference is invalid")
        return self


class _RecordingMatchBasis(_ClosedModel):
    """Why the sources admitted the recording (#1300): its source's running
    time beside the file's, the band they agree within, and the production
    that matched its title, with the series name a band rung removed."""

    provider: StrictStr = Field(
        min_length=1, max_length=128, pattern=_RECORDING_REFERENCE
    )
    candidate: StrictStr = Field(
        min_length=1, max_length=128, pattern=_RECORDING_REFERENCE
    )
    source: StrictStr = Field(min_length=1, max_length=64)
    file_seconds: StrictInt = Field(ge=0)
    provider_seconds: StrictInt = Field(ge=0)
    band_seconds: StrictInt = Field(ge=1, le=3600)
    whole_minutes: StrictBool
    title_match: (
        Literal[
            "band_parenthesized_series_name",
            "band_order_inverted_series_prefix",
            "band_initials_fold",
            "band_corroborated_title_relation",
            "local_audiobook_unabridged",
            "provider_associated_series_suffix",
            "author_prefix_then_underscores",
            "latin_combining_marks",
            "script_spelling",
        ]
        | None
    )
    series_name: StrictStr | None = Field(min_length=1, max_length=512)
    # The rung removed the series' number with its name; an inverted prefix
    # always carries one.
    series_numbered: StrictBool
    # The target's own Series already names it.
    series_kept: StrictBool

    @model_validator(mode="after")
    def agrees_inside_its_band(self) -> Self:
        exact = abs(self.file_seconds - self.provider_seconds) <= self.band_seconds
        series_production = self.title_match in {
            "band_parenthesized_series_name",
            "band_order_inverted_series_prefix",
        }
        if (
            exact == self.whole_minutes
            or tight_runtime_distance(
                self.file_seconds, self.provider_seconds, provider_minutes=True
            )
            > self.band_seconds
            or (self.series_name is not None) != series_production
            or (self.series_kept and self.series_name is None)
            or (self.series_numbered and self.series_name is None)
            or (
                self.title_match == "band_order_inverted_series_prefix"
                and not self.series_numbered
            )
        ):
            raise ValueError("recording match basis is inconsistent")
        for value in (self.provider, self.candidate):
            if not value.strip() or any(
                ord(character) < 32 or ord(character) == 127 for character in value
            ):
                raise ValueError("recording match reference is invalid")
        return self


_OwnerLinkProvider = Literal[
    "audible_catalog", "google_books", "hardcover", "inventaire", "open_library"
]
_OwnerLinkScope = Literal["work", "edition", "recording"]


class _PendingLink(_ClosedModel):
    """The current book link no preparation has read (#2219). A file link
    (#1478) names its ISBN or ASIN and no source or title."""

    identifier: str | None = Field(max_length=13)
    provider: _OwnerLinkProvider | None
    scope: _OwnerLinkScope
    title: str | None = Field(min_length=1, max_length=512)

    @model_validator(mode="after")
    def _names_its_book(self) -> Self:
        if (self.provider is None) != (self.title is None) or (
            self.scope == "work"
        ) != (self.identifier is None):
            raise ValueError("pending book link is inconsistent")
        return self


class _LinkPending(_ClosedModel):
    link: _PendingLink | None
    # The next step when the latest preparation could not finish.
    recovery: str | None = Field(min_length=1)


class _CaseDetailResponse(_ClosedModel):
    recording_identity_basis: _RecordingIdentityBasis | None
    # How the matched recording was found when its title differs (#1723).
    recording_admission_basis: _RecordingAdmissionBasis | None
    # Why the sources admitted it: runtime and title (#1300).
    recording_match_basis: _RecordingMatchBasis | None
    audiobook_review_scope: Literal["work", "recording"] | None
    comparison_notices: list[str]
    current: bool
    # The case waits for its Book matching check: choices are refused and
    # owner writes wait until it is reconciled (#1355, S10).
    checking: bool
    # That check gave up, as Policy counts it: saving Book matching again, or
    # a restart in file mode, retries it (#1355, review round 1).
    check_given_up: bool
    # No preparation has read the work's current book link state, so choices
    # are refused `link_changed` until one has (#2219).
    link_pending: _LinkPending | None
    fields: list[_ReviewField]
    # The same section the recorded-evidence view carries, under the same
    # bound: a work with a review case is the one an owner opens first, and a
    # recording that runs short of its edition is not a field-level finding
    # any of `fields` could state.
    media_health: list[_MediaHealthObservation] = Field(
        max_length=MAX_HEALTH_OBSERVATIONS
    )
    # The files beside the audio that were set aside, and why (#1795).
    sidecars_set_aside: _SidecarsSetAside
    review_case_id: str
    schema_version: ReviewCaseDetailSchemaVersion
    target: _TargetIdentity
    writes_consented: bool

    @model_validator(mode="after")
    def consistent_audiobook_scope(self) -> Self:
        if (
            (
                (
                    self.recording_identity_basis is not None
                    or self.recording_admission_basis is not None
                    or self.recording_match_basis is not None
                )
                and self.audiobook_review_scope != "recording"
            )
            or (
                # The two notes never meet (#1723): a running-time match leaves
                # no chapter basis to state.
                (
                    self.recording_admission_basis is not None
                    or self.recording_match_basis is not None
                )
                and self.recording_identity_basis is not None
            )
            or (
                self.target.media_kind not in {"m4b", "m4a", "mp3"}
                and self.audiobook_review_scope is not None
            )
        ):
            raise ValueError("audiobook review scope is inconsistent")
        return self


class _ConfirmedDecision(_ClosedModel):
    status: Literal["confirmed"]
    case: _CaseDetailResponse


class _UnavailableDecisionConfirmation(_ClosedModel):
    status: Literal["unavailable"]


_DecisionConfirmation: TypeAlias = Annotated[
    _ConfirmedDecision | _UnavailableDecisionConfirmation, Field(discriminator="status")
]


class _DescriptionSelectionAcknowledgement(_ClosedModel):
    schema_version: Literal["description-selection-ack-v1"] = (
        "description-selection-ack-v1"
    )
    confirmation: _DecisionConfirmation
    decision_id: str
    advised: Literal[True]
    invalidation_sequences: list[Annotated[int, Field(ge=1)]] = Field(max_length=8)


class _CaseSuccessorResponse(_ClosedModel):
    review_case_id: str | None


class _EvidenceItem(_ClosedModel):
    destinations: Annotated[
        list[_TargetDestination],
        Field(min_length=1, max_length=16, json_schema_extra={"uniqueItems": True}),
        AfterValidator(_distinct),
    ]
    language: str | None = Field(max_length=1024)
    observation: str = Field(max_length=1024)
    passage: _EvidencePassage | None = None
    role: Literal["external_corroboration", "external_observation", "local_presence"]
    source: str = Field(max_length=128)


class _EvidenceResponse(_ClosedModel):
    items: list[_EvidenceItem] = Field(max_length=50)
    missing_lineage_count: int = Field(ge=0, le=10_000)
    next_cursor: str | None
    review_case_id: str
    schema_version: ReviewCaseEvidenceSchemaVersion
    source_ledger: list["_ProviderOutcome"] = Field(max_length=100)


class _HistoryTransitionItem(_ClosedModel):
    checkpoint: int = Field(ge=0)
    kind: Literal["admitted", "superseded", "no_case", "retired", "tombstoned"]
    reason: str = Field(max_length=512)
    transition_id: str = Field(max_length=128)


_HistoryFormatted = Annotated[str, Field(max_length=16_384)]


def _history_formatted(
    item: _HistoryDecisionItem | _HistoryAutomaticItem,
) -> None:
    """A History copy belongs to a description value it stands beside."""
    for formatted, value in (
        (item.previous_formatted, item.previous_value),
        (item.selected_formatted, item.selected_value),
    ):
        if formatted is not None and (
            item.destination != "description" or value is None or value.value is None
        ):
            raise ValueError("only a description value carries a formatted copy")


class _HistoryDecisionItem(_ClosedModel):
    actor: Literal["owner"]
    application: _DecisionApplication | None
    application_reason: str | None = Field(default=None, max_length=256)
    decision_id: str
    destination: _TargetDestination
    event_id: str
    # An owner's own request, or the question check's carry (ADR-0108).
    kind: Literal["human_decision_recorded", "human_decision_carried"]
    # A carried answer's root original's day: the choice it kept (v10).
    kept_from: _Instant | None
    # Whether it was carried to a review that offers no choice on the field, so
    # no line says the same choices were offered; left out where not (#3013).
    kept_unoffered: Literal[True] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    occurred_at: _Instant
    outcome: _HumanDecisionOutcome
    previous_value: _ProposedValue | None
    review_case_id: str
    schema_version: HumanDecisionEventSchemaVersion
    selected_value: _OwnerValue | None
    # Each description value's formatted copy, shown in its place, and left
    # out where a value has none, so the browser reads it as optional (#2003).
    previous_formatted: _HistoryFormatted | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    selected_formatted: _HistoryFormatted | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def formatted_values(self) -> _HistoryDecisionItem:
        _history_formatted(self)
        return self


class _HistoryPreviewItem(_ClosedModel):
    authority: Literal["none"]
    dispositions: dict[
        Literal[
            "abstention",
            "candidate",
            "conflict",
            "ignore",
            "keep_current",
            "manual",
            "unsupported",
        ],
        _Count,
    ] = Field(max_length=32)
    kind: Literal["preview_recorded"]
    occurred_at: _Instant
    origin: Literal["policy_preview"]
    outcome_set_id: str
    review_case_id: str
    schema_version: Literal["preview-history-event-v1"]


class _HistoryAutomaticItem(_ClosedModel):
    decision_id: str
    destination: _TargetDestination
    kind: Literal["automatic_decision_recorded"]
    occurred_at: _Instant
    origin: Literal["automatic_policy"]
    outcome: Literal["candidate", "keep_current", "ignore"]
    previous_value: _ProposedValue | None
    review_case_id: str
    schema_version: Literal["automatic-decision-history-event-v1"]
    selected_value: _ProposedValue | None
    previous_formatted: _HistoryFormatted | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    selected_formatted: _HistoryFormatted | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def formatted_values(self) -> _HistoryAutomaticItem:
        _history_formatted(self)
        return self


class _HistoryMatchingChangedItem(_ClosedModel):
    """A field asked again because Book matching changed its offer (#1355)."""

    decision_id: str
    destination: _TargetDestination
    kind: Literal["asked_again_matching"]
    occurred_at: _Instant
    origin: Literal["book_matching"]
    review_case_id: str
    schema_version: Literal["matching-changed-history-event-v1"]


class _HistoryCoverItem(_StoredDocumentCopy):
    consideration_id: str
    consideration: _CoverConsiderationResponse
    decision: _DecisionProjection | _CoverAutomaticDecisionProjection | None
    decision_id: str | None
    kind: Literal[
        "automatic_prepared",
        "owner_retry_prepared",
        "superseded",
        "selected",
        "kept_incumbent",
        "no_action",
        "stale",
    ]
    occurred_at: _Instant
    review_case_id: str
    # The picture of the cover this choice chose or kept, served by
    # /api/v1/covers/history-choice, or null where none is served (#2276).
    picture_url: (
        Annotated[
            str,
            Field(
                pattern=r"^/api/v1/covers/history-choice\?case=review_case_[0-9a-f]{64}"
                r"&consideration=cover_consideration_[0-9a-f]{64}"
                r"&decision=(human|automatic)_decision_[0-9a-f]{64}$"
            ),
        ]
        | None
    )

    @model_validator(mode="after")
    def _picture_names_this_choice(self) -> _HistoryCoverItem:
        if self.picture_url is not None and (
            self.decision is None
            or self.kind not in {"selected", "kept_incumbent"}
            or self.picture_url
            != "/api/v1/covers/history-choice?"
            + urlencode(
                {
                    "case": self.review_case_id,
                    "consideration": self.consideration_id,
                    "decision": self.decision_id,
                }
            )
        ):
            raise ValueError("a picture names only this entry's own cover choice")
        return self


class _HistoryDescriptionItem(_ClosedModel):
    schema_version: Literal["description-advice-history-v1"]
    kind: Literal[
        "description_advice_recorded", "description_selected", "description_application"
    ]
    occurred_at: _Instant
    review_case_id: str
    state: Literal[
        "requested",
        "running",
        "succeeded",
        "failed",
        "interrupted",
        "planned",
        "claimed",
        "applying",
        "reconciling",
        "retryable",
        "verified",
        "stale",
        "superseded",
        "abandoned",
        "no_change_required",
    ]
    engine: Literal["codex", "anthropic", "openai", "openrouter"]
    model: str = Field(max_length=256)
    candidate: _DescriptionCandidateCopy | None
    decision: _DescriptionDecisionCopy | None
    # The advice as it is written: its formatted copy and visible text, never
    # the adviser's own markup (#2003); both left out where it can't be read.
    formatted: _HistoryFormatted | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    visible_text: _HistoryFormatted | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class _HistoryOwnerLinkItem(_ClosedModel):
    """A book link the owner made, changed or withdrew (#1477, S31).

    A withdrawal names the link it withdrew. A file link (#1478) names its
    ISBN or ASIN and no source or title; `with_import` marks the rows an
    identifiers file import made, its links and its Withdraw this import.
    """

    identifier: str | None = Field(max_length=13)
    kind: Literal["linked", "link_changed", "link_withdrawn"]
    link_row_id: str = Field(pattern=r"^owner_link_[0-9a-f]{64}$")
    occurred_at: _Instant
    provider: _OwnerLinkProvider | None
    review_case_id: str
    schema_version: OwnerLinkHistoryEventSchemaVersion
    scope: _OwnerLinkScope
    source: Literal["search", "file"]
    title: str | None = Field(min_length=1, max_length=512)
    with_import: bool

    @model_validator(mode="after")
    def _a_file_link_names_no_source(self) -> Self:
        if (self.source == "file") != (self.provider is None) or (
            self.provider is None
        ) != (self.title is None):
            raise ValueError("owner link source is inconsistent")
        return self


class _HistoryResponse(_ClosedModel):
    items: list[
        _HistoryTransitionItem
        | _HistoryDecisionItem
        | _HistoryPreviewItem
        | _HistoryAutomaticItem
        | _HistoryMatchingChangedItem
        | _HistoryCoverItem
        | _HistoryDescriptionItem
        | _HistoryOwnerLinkItem
    ] = Field(max_length=150)
    next_cursor: str | None
    review_case_id: str
    schema_version: ReviewCaseHistorySchemaVersion


class _SessionResponse(_ClosedModel):
    actor: str
    csrf_token: str
    expires_at: int
    schema_version: str


class _ErrorCode(_ClosedModel):
    code: str
    managed_by_file: Literal["/data/config.json"] | None = None
    # Only `offer_changed` says why (#1355).
    reason: Literal["unreconciled_case", "digest_mismatch"] | None = None


class _ErrorResponse(_ClosedModel):
    error: _ErrorCode
    schema_version: str


class _ReviewCounts(_ClosedModel):
    all: _Count
    # Looks wrong, counted across the four lenses that partition All (#1334).
    flagged: _Count
    # First listed since the owner's last visit, counted the same way (#1351).
    new: _Count
    needs_attention: _Count
    no_attention_needed: _Count
    not_matched: _Count
    preparation_failed: _Count


_MediaHealthKind: TypeAlias = Literal[
    "runtime_short_of_provider",
    "runtime_short_of_every_edition",
    "runtime_longer_than_every_edition",
    "chapter_structure_mismatch",
    "chapters_absent",
    "chapter_titles_positional",
    "track_sequence_gap",
    "track_sequence_disorder",
    "track_duration_unavailable",
    "chapter_atoms_partial",
    "tag_disagrees_across_tracks",
    "asin_disagrees_across_tracks",
    "container_unexpected",
    "codec_unexpected",
    "duration_unstated",
    "stream_encrypted",
    "media_unreadable",
]


class _MediaHealthObservation(_ClosedModel):
    """One typed statement about an item's media, with its citation and bound.

    The same closed shape on both surfaces that carry it: the report detail
    derives its list from retained evidence, the terminal row from the record
    of what stopped, and a reader switches on `kind` in one vocabulary.
    """

    bound: str = Field(max_length=256)
    # Never empty: an observation an owner cannot check against the report is
    # an assertion, and the domain shape refuses to build one. The wire says
    # the same rather than leaving a reader to discover it.
    cited: list[str] = Field(min_length=1, max_length=520)
    expected: str | None = Field(default=None, max_length=256)
    # Closed on the wire so a client can switch on `kind` exhaustively and a
    # value outside the vocabulary fails validation here rather than reaching
    # a reader as a statement it cannot render. The values are
    # transcribed rather than taken from `AudioHealthKind` because this model
    # validates strictly, which would demand enum members where the projection
    # hands it strings; `tests/unit/test_review_web_read_models.py` pins this
    # set equal to the domain's so the two cannot drift.
    kind: _MediaHealthKind
    observed: str | None = Field(default=None, max_length=256)
    tracks: list[_Count] = Field(max_length=512)


# The files of one set-aside entry: bare names in manifest order, never
# empty, and never more than a manifest holds (#1795).
_SidecarFiles: TypeAlias = Annotated[
    list[Annotated[str, Field(min_length=1, max_length=MAX_SIDECAR_NAME_CHARACTERS)]],
    Field(min_length=1, max_length=MAX_AUDIO_SIDECARS),
]


class _SidecarSetAside(_ClosedModel):
    """Files beside the audio set aside for one reason, named in Media health.

    The codes are `AudioSidecarRefusal` but `sidecars_disagree`, transcribed
    for the strict-mode reason `_MediaHealthObservation.kind` gives;
    `tests/unit/test_review_web_read_models.py` pins the two sets equal.
    """

    code: Literal[
        "target_record",
        "shared_folder",
        "other_file",
        "other_book",
        "initials_spelling",
        "collection",
        "other_edition",
    ]
    field: None
    files: _SidecarFiles


class _SidecarsDisagree(_ClosedModel):
    """Files that gave different values for one field, so none was taken."""

    code: Literal["sidecars_disagree"]
    # `SIDECAR_FIELDS`, in `AudioInspectionField` order, pinned like the codes.
    field: Literal[
        "asin",
        "contributor",
        "series",
        "series_sequence",
        "performance_type",
        "language",
        "description",
    ]
    files: _SidecarFiles


# One entry per terminal or withholding code, and one per disputed field.
_SidecarsSetAside: TypeAlias = Annotated[
    list[Annotated[_SidecarSetAside | _SidecarsDisagree, Field(discriminator="code")]],
    Field(max_length=len(AudioSidecarRefusal) - 1 + len(SIDECAR_FIELDS)),
]


class _PreparationFailure(_ClosedModel):
    attempt: _Count
    # The failure is a Book matching check that gave up: the row says how to
    # retry it, as the case's own line does (#1355).
    check_given_up: bool
    diagnostic_reference: str
    media_health: list[_MediaHealthObservation] = Field(max_length=512)
    provider: str
    reason: str
    recovery: str
    recovery_attempt: _Count
    stage: Literal[
        "extraction", "provider", "proposal", "admission", "projection", "complete"
    ]
    status: Literal[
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
    ]


class _ProviderOutcome(_ClosedModel):
    # The companion EPUB's ISBN lane (#1723).
    companion_isbn: bool
    # iTunes asked for an audiobook's cover alone (#1779).
    cover_only: bool
    provider_requests: int = Field(ge=0)
    # `link` reads an owner link's record by its key (#1477); `record` a
    # carried record a scheduled search let go (#1353).
    lane_kind: Literal["isbn", "work", "asin", "discovery", "none", "link", "record"]
    # A WORK lane asked with the linked record's title and authors (#1477).
    anchored: bool
    provider: str = Field(max_length=128)
    reason: str = Field(max_length=512)
    status: Literal[
        "disabled",
        "insufficient_input",
        "candidates",
        "no_match",
        "authentication",
        "authorization",
        "rate_limited",
        "unavailable",
        "incomplete",
        "malformed",
        "oversized",
        "candidate_limit_exceeded",
        "query_limit_exceeded",
        "not_needed",
        "adapter_fault",
    ]


class _LibraryWorkSummary(_ClosedModel):
    fields: list[_TargetField]
    reason: str
    # Closed: a work no provider matched says which of five reasons (#1407,
    # #1498).
    state: Literal[
        "no_decision_recorded",
        "preparation_failed",
        "not_matched_refused",
        "not_matched_unavailable_scheduled",
        "not_matched_unavailable",
        "not_matched_adapter_fault",
        "not_matched_no_match",
    ]


class _LibraryCover(_ClosedModel):
    # The library's own cover, retained by the work's current report and served
    # only by this digest at /api/v1/library/cover (#1290).
    height: int = Field(ge=1, le=8192)
    preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    url: str = Field(pattern=r"^/api/v1/library/cover\?")
    width: int = Field(ge=1, le=8192)


class _CoverPreview(_ClosedModel):
    # A preview only, named by digest: the library cover route for a current
    # cover, the replaced route for a switch's retained original or the cover
    # an automatic write put in place (#1633).
    height: int = Field(ge=1, le=8192)
    preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    url: str = Field(pattern=r"^/api/v1/(library/cover|covers/replaced)\?")
    width: int = Field(ge=1, le=8192)


class _CoverPutBack(_ClosedModel):
    # The owner's Put back of this switch: its write's own state and failure,
    # so a Put back refused because the cover changed reads stale with
    # target_changed (#1363, Q18).
    failure: (
        Literal[
            "ambiguous",
            "authority",
            "authority_superseded",
            "backup",
            "capability",
            "circuit_open",
            "connection",
            "connection_exhausted",
            "consent",
            "consent_revoked",
            "cover_recovery",
            "cover_retention",
            "dependency",
            "matching_changed",
            "not_applied",
            "not_sent",
            "owner_abandoned",
            "readback",
            "restart_readback",
            "restore_unavailable",
            "retry_exhausted",
            "target_changed",
            "target_failure",
            "third_value",
        ]
        | None
    )
    state: Literal[
        "planned",
        "claimed",
        "applying",
        "reconciling",
        "retryable",
        "verified",
        "stale",
        "superseded",
        "abandoned",
    ]


class _CoverSwitchRule(_ClosedModel):
    number: StrictInt = Field(ge=1, le=MAX_TASTE_RULE_NUMBER)
    section: TasteSection
    text: StrictStr = Field(min_length=1, max_length=MAX_TASTE_RULE_CODE_POINTS)


class _CoverSwitchTaste(_ClosedModel):
    # The taste profile version a switch was made under, and the rules its
    # verdict cited as that version holds them (#1372 PR 5, K10).
    version: StrictInt = Field(ge=1)
    rules: list[_CoverSwitchRule] = Field(
        min_length=1, max_length=TASTE_JUDGE_MAX_RULES
    )


class _CoverSwitch(_ClosedModel):
    at: _Count
    before: _CoverPreview | None
    filled: bool
    put_back: _CoverPutBack | None
    # Put back is offered only while the work's comparison has the original.
    put_back_offered: bool
    # The measured rule's reason for a switch and the edition language it
    # names; a fill has neither (#1363).
    language: str | None = Field(max_length=280)
    reason: _CoverStageReason | None
    # A taste switch's profile version and rules; null for any other.
    taste: _CoverSwitchTaste | None


class _CoverRuleReason(_ClosedModel):
    reason: _CoverStageReason


class _CoverTasteStrength(_ClosedModel):
    strength: Literal["strong", "likely"]


class _CoverSuggestion(_ClosedModel):
    # Why the measured rules suggest a switch, and the taste judge's strength
    # when it suggests one (#1363, #1372 PR 4b); at least one is present.
    reason: _CoverStageReason | None
    taste: _CoverTasteStrength | None


class _CoverWork(_ClosedModel):
    authors: list[str]
    choosable: bool
    cover: _CoverPreview | None
    group: Literal["proposal", "choice", "kept", "chosen", "auto", "none"]
    # Why the measured rules hold this cover's switch (#1363).
    hold: _CoverRuleReason | None
    media_kind: _MediaKind
    review_case_id: str
    # Why switching this cover is suggested (#1363, #1372 PR 4b).
    suggestion: _CoverSuggestion | None
    switched: _CoverSwitch | None
    title: str
    # The library holds a cover that could not be read, as against no cover.
    unreadable_cover: bool


class _CoverCounts(_ClosedModel):
    decide: _Count
    kept: _Count
    switched: _Count
    all: _Count


class _TasteRule(_ClosedModel):
    number: StrictInt = Field(ge=1, le=MAX_TASTE_RULE_NUMBER)
    section: TasteSection
    text: StrictStr = Field(min_length=1, max_length=MAX_TASTE_RULE_CODE_POINTS)
    provenance: TasteProvenance


class _TasteVersion(_ClosedModel):
    version: StrictInt = Field(ge=1)
    # `edited` is a version an owner edit wrote; it keeps its build's facts.
    kind: Literal["built", "edited"]
    created_at: StrictInt = Field(ge=0)
    decisions: StrictInt = Field(ge=0, le=50)


class _TasteProfileVersion(_ClosedModel):
    version: StrictInt = Field(ge=1)
    kind: Literal["built", "edited"]
    # When the build this version keeps was written.
    built_at: StrictInt = Field(ge=0)
    decisions: StrictInt = Field(ge=0, le=50)
    rules: list[_TasteRule] = Field(max_length=MAX_TASTE_RULES)


class _TasteBuild(_ClosedModel):
    build_id: StrictStr = Field(pattern=r"^taste_build_[0-9a-f]{32}$")
    state: Literal["building", "failed"]
    failure: TasteBuildFailure | None
    # When a ceiling or unknown charge lifts: the next UTC midnight.
    retry_after: StrictInt | None = Field(ge=0)


class _TasteJudge(_ClosedModel):
    """The suggestion model's state today (#1372 PR 4b)."""

    configured: StrictBool
    daily_limit: StrictInt = Field(ge=1, le=50_000)
    # Today's requests are at the limit, or a charge went unconfirmed; the
    # stop lifts at the next UTC midnight.
    stopped: Literal["ceiling", "unknown_charge"] | None
    retry_after: StrictInt | None = Field(ge=0)
    # Works whose check failed under the version in use, until Try again.
    failed: StrictInt = Field(ge=0)


class _TasteConfirmed(_ClosedModel):
    """Owner selections made under a suggestion, and those that took it (J9)."""

    confirmed: StrictInt = Field(ge=0)
    suggested: StrictInt = Field(ge=0)


class _TasteJudgeRetryRequest(_ClosedModel):
    version: StrictInt = Field(ge=1)


class _TasteProfileResponse(_ClosedModel):
    """Covers → Taste profile (#1372). It never carries a path, title,
    reference or anything the model saw."""

    schema_version: ReviewTasteProfileSchemaVersion
    configured: StrictBool
    chosen: StrictInt = Field(ge=0)
    # An upgrade left earlier picks out, so `chosen` counts picks made since
    # (ADR-0108).
    since_upgrade: StrictBool
    required: Literal[25]
    daily_limit: StrictInt = Field(ge=1, le=100)
    build: _TasteBuild | None
    profile: _TasteProfileVersion | None
    versions: list[_TasteVersion] = Field(max_length=50)
    judge: _TasteJudge
    confirmed: _TasteConfirmed
    # Automatic switching by taste has the record a release qualifies it
    # with; until then every switch stays a suggestion (#1372 PR 5).
    automatic_available: StrictBool


class _TastePreviewCover(_ClosedModel):
    # The current cover by the library cover route, or the switch's cover
    # by the work's comparison image route (#1372 PR 5, K7).
    height: int = Field(ge=1, le=8192)
    preview_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    url: str = Field(
        pattern=r"^/api/v1/(library/cover\?|review-cases/review_case_[0-9a-f]{64}"
        r"/cover-considerations/cover_consideration_[0-9a-f]{64}/images/"
        r"cover_ref_[0-9a-f]{64}$)"
    )
    width: int = Field(ge=1, le=8192)


class _TastePreviewItem(_ClosedModel):
    review_case_id: str = Field(pattern=r"^review_case_[0-9a-f]{64}$")
    title: str
    authors: list[str]
    media_kind: _MediaKind
    current: _TastePreviewCover | None
    new: _TastePreviewCover | None
    # The fault the switch cures, or null for a preferred cover.
    reason: _CoverStageReason | None
    rules: list[_CoverSwitchRule] = Field(
        min_length=1, max_length=TASTE_JUDGE_MAX_RULES
    )
    # The owner's answer since the suggestion, when it is one shown here.
    answer: Literal["looks_right", "kept_current"] | None


class _TastePreviewResponse(_ClosedModel):
    """What Automatic would switch by taste, from what has been checked so
    far under the version in use (#1372 PR 5, K7). A read only."""

    schema_version: ReviewTastePreviewSchemaVersion
    version: StrictInt = Field(ge=1)
    checked: StrictInt = Field(ge=0, le=PREVIEW_CHECKED)
    found: list[_TastePreviewItem] = Field(max_length=PREVIEW_SWITCHES)
    state: Literal["checking", "done"]
    rerun: StrictBool


class _TasteRetryRequest(_ClosedModel):
    build_id: StrictStr = Field(pattern=r"^taste_build_[0-9a-f]{32}$")


# One owner edit of the version shown (#1372 PR 2 S10). The pydantic models
# bound only shape: the text rule and the profile's bounds answer closed codes
# from the application, so `text` is capped well above 400 code points.
class _TasteRuleEdit(_ClosedModel):
    version: StrictInt = Field(ge=1)
    action: Literal["edit"]
    number: StrictInt = Field(ge=1, le=MAX_TASTE_RULE_NUMBER)
    text: StrictStr = Field(max_length=4096)


class _TasteRuleAdd(_ClosedModel):
    version: StrictInt = Field(ge=1)
    action: Literal["add"]
    section: TasteSection
    text: StrictStr = Field(max_length=4096)


class _TasteRuleRemove(_ClosedModel):
    version: StrictInt = Field(ge=1)
    action: Literal["remove"]
    number: StrictInt = Field(ge=1, le=MAX_TASTE_RULE_NUMBER)


_TASTE_EDIT_REFUSALS: frozenset[TasteEditRefusal] = frozenset(
    {"rule_empty", "rule_too_long", "rule_text", "rule_limit", "profile_full"}
)


def _taste_response(data: dict[str, object]) -> _TasteProfileResponse:
    versions = cast("list[tuple[int, int, dict[str, Any]]]", data["versions"])
    build = cast("dict[str, object] | None", data["build"])

    def kind(document: dict[str, Any]) -> Literal["built", "edited"]:
        return "built" if document["source"] == "build" else "edited"

    return _TasteProfileResponse(
        schema_version=REVIEW_TASTE_PROFILE_SCHEMA,
        configured=cast(bool, data["configured"]),
        chosen=cast(int, data["eligible"]),
        since_upgrade=cast(bool, data["since_upgrade"]),
        required=TASTE_FIRST_BUILD_DECISIONS,
        daily_limit=cast(int, data["daily_limit"]),
        build=None
        if build is None
        else _TasteBuild.model_validate(
            {**build, "state": "building" if build["failure"] is None else "failed"}
        ),
        profile=None
        if not versions
        else _TasteProfileVersion(
            version=versions[0][0],
            kind=kind(versions[0][2]),
            built_at=versions[0][2]["built_at"],
            decisions=versions[0][2]["input"]["included"],
            rules=[_TasteRule.model_validate(rule) for rule in versions[0][2]["rules"]],
        ),
        versions=[
            _TasteVersion(
                version=version,
                kind=kind(document),
                created_at=created_at,
                decisions=document["input"]["included"],
            )
            for version, created_at, document in versions
        ],
        judge=_TasteJudge.model_validate(data["judge"]),
        confirmed=_TasteConfirmed.model_validate(data["confirmed"]),
        automatic_available=cast(bool, data["automatic_available"]),
    )


class _CoverShowReason(_ClosedModel):
    # A reason Switched's switches record, and the medium of its newest
    # switch, which the shape fault's label names (#2383).
    media_kind: _MediaKind
    reason: _CoverStageReason


class _CoverShowOptions(_ClosedModel):
    # Switched's Show over the whole tab, whatever the search and Show: its
    # taste profile versions, newest first, and its recorded reasons (#2383).
    reasons: list[_CoverShowReason] = Field(max_length=len(get_args(_CoverStageReason)))
    versions: list[Annotated[StrictInt, Field(ge=1)]] = Field(
        max_length=SHOW_VERSIONS_LIMIT
    )


class _CoversResponse(_ClosedModel):
    counts: _CoverCounts
    items: list[_CoverWork] = Field(max_length=50)
    next_cursor: str | None
    page: int = Field(ge=1)
    previous_cursor: str | None
    query: str | None = Field(max_length=128)
    schema_version: ReviewCoversSchemaVersion
    # A Switched page's Show options; null under the other tabs and for one
    # book read on its own.
    show_options: _CoverShowOptions | None
    view: Literal["decide", "kept", "switched", "all"]


_DuplicateText = Annotated[str, Field(max_length=2048)]
_DuplicateName = Annotated[str, Field(max_length=256)]
_DuplicateKey = Annotated[str, Field(min_length=64, max_length=64)]
_DuplicateFormat = Annotated[str, Field(max_length=16)]


class _DuplicateMember(_ClosedModel):
    """One copy, with the facts the comparison shows (#1342)."""

    asin: _DuplicateText | None
    # A work's own authors and title, which can differ within a group whose
    # files are one (#1344); a member that is no work has neither.
    authors: list[_DuplicateName] = Field(max_length=32)
    format: _DuplicateFormat
    isbn: _DuplicateText | None
    key: _DuplicateKey
    language: _DuplicateText | None
    # Both empty for a file not added that lies in no one library's folder.
    library: str = Field(max_length=512)
    library_display_name: str = Field(max_length=512)
    # One stored file with another member, which this names: removing one
    # of them frees no space. A link is never counted as an extra copy (#1344).
    link_to: _DuplicateKey | None
    narrators: list[_DuplicateText] = Field(max_length=128)
    # The copy's folder as the service names it, or its file when the folder
    # holds several books; for a member that is no work, the file, or the
    # folder of audio files, that holds a work's bytes. The owner moves it.
    path: str = Field(max_length=8192)
    # A work in Audiobookshelf, or a file that holds a work's bytes inside
    # another work or not added by Audiobookshelf (#1344). Only a work can be
    # kept or compared.
    placement: Literal["item", "inside_item", "not_added"]
    publisher: _DuplicateText | None
    # True only when a current report for the copy's current file stated
    # its facts; a copy not read states none of them.
    read: bool
    running_seconds: int | None = Field(ge=0)
    # For a member that is no work, the work whose bytes it holds; null for
    # a work (#1344).
    same_as: _DuplicateKey | None
    size_bytes: int | None = Field(ge=0)
    title: str | None = Field(max_length=512)
    tracks: int = Field(ge=1)
    year: _DuplicateText | None


class _DuplicateGroup(_ClosedModel):
    authors: list[_DuplicateName] = Field(max_length=32)
    # Files that hold a member's bytes beyond the 50 listed (#1344).
    files_not_shown: int = Field(ge=0)
    # Null unless `reason` is `format`.
    format_reason: _DuplicateFormat | None
    key: _DuplicateKey
    kind: Literal["ebook", "audiobook"]
    # How many of `files_not_shown` are one stored file with a member or with
    # another file not shown (#1344).
    links_not_shown: int = Field(ge=0)
    # Every work a catalogue can hold and the 50 files: one file can be any
    # number of works, whatever their titles.
    members: list[_DuplicateMember] = Field(min_length=2, max_length=10_050)
    reason: Literal[
        "added_first",
        "identical_none",
        "unread",
        "languages",
        "fullest_edition",
        "format",
        "longer",
        "larger",
        "tie",
        "only_item",
    ]
    # A member's key, or null when nothing is recommended.
    recommended: _DuplicateKey | None
    tier: Literal["same_file", "same_edition", "same_work"]
    title: str = Field(max_length=512)


class _DuplicatePair(_ClosedModel):
    """An ebook and an audiobook of one work, kept apart from the groups."""

    authors: list[_DuplicateName] = Field(max_length=32)
    # The ebook's format, then the audiobook's.
    formats: list[_DuplicateFormat] = Field(min_length=2, max_length=2)
    title: str = Field(max_length=512)


class _DuplicateResolved(_ClosedModel):
    authors: list[_DuplicateName] = Field(max_length=32)
    title: str = Field(max_length=512)


class _DuplicatesResponse(_ClosedModel):
    """Works held more than once, computed on each read (#1342).

    Per-tier counts are the browser's, from `groups`, so they always match
    the groups shown. Nothing here writes or stores anything.
    """

    # Whether the files in the library folders have all been compared as the
    # last daily look found them; `none` when no mount is walked (#1344).
    comparison: Literal["finished", "in_progress", "not_started", "none"]
    groups: list[_DuplicateGroup] = Field(max_length=5_000)
    # Current catalogue entries not compared: their folder is not seen.
    left_out: int = Field(ge=0)
    match: Literal["title_and_creator_exact", "title_and_creator"]
    # Items holding several books, none of them the main file (#1344).
    no_main_file: int = Field(ge=0)
    pairs: list[_DuplicatePair] = Field(max_length=5_000)
    resolved: list[_DuplicateResolved] = Field(max_length=5_000)
    schema_version: ReviewDuplicatesSchemaVersion
    # Files whose size another shares that could not be read (#1344).
    unread_files: int = Field(ge=0)


# The failures and the catalogue reasons File health lists, transcribed as
# `_MediaHealthKind` is; `tests/unit/test_file_health.py` pins them to the
# listing's own.
_StoppedFileKind: TypeAlias = Literal[
    "unsupported_media",
    "unreadable_media",
    "parser_refused",
    "multi_file_budget_exceeded",
    "item_no_media",
]
_ExcludedFileKind: TypeAlias = Literal[
    "format_not_prepared",
    "files_not_located",
    "ebook_shape_not_prepared",
    "several_ebook_files",
    "title_unreadable",
]
_FileHealthKind: TypeAlias = Literal[
    _MediaHealthKind, "ebook_encrypted", _StoppedFileKind, _ExcludedFileKind
]


class _FileHealthCount(_ClosedModel):
    kind: _FileHealthKind
    works: int = Field(ge=1)


class _FileHealthLink(_ClosedModel):
    """The Works search parameter that opens the work, and its value."""

    key: Literal["preview", "work"]
    value: str = Field(min_length=1, max_length=512)


class _FileHealthPreparation(_ClosedModel):
    status: _StoppedFileKind
    reason: str
    recovery: str


class _FileHealthExcluded(_ClosedModel):
    reason: _ExcludedFileKind
    # The catalogue's file type for the item, null where it states none.
    format: str | None = Field(max_length=16)
    # Whether the item is an audiobook.
    audiobook: bool


class _FileHealthWork(_ClosedModel):
    """One work: its media-health statements, its ebook's declared encryption,
    the failure that stopped it, or why the catalogue leaves it unprepared. No
    path or file name."""

    authors: list[Annotated[str, Field(max_length=512)]] = Field(
        max_length=MAX_FILE_HEALTH_AUTHORS
    )
    connection: str = Field(max_length=512)
    # Whether the prepared ebook's header declares encryption.
    ebook_encrypted: bool
    excluded: _FileHealthExcluded | None
    item: str = Field(max_length=512)
    library: str = Field(max_length=512)
    library_display_name: str = Field(max_length=512)
    # Null for a work Library has no row for.
    link: _FileHealthLink | None
    media_health: list[_MediaHealthObservation] = Field(
        max_length=MAX_HEALTH_OBSERVATIONS
    )
    preparation: _FileHealthPreparation | None
    title: str = Field(max_length=512)


class _FileHealthResponse(_ClosedModel):
    """Works with something wrong with their files, read on each request (#1343)."""

    # Every kind some listed work has, whatever the filter.
    counts: list[_FileHealthCount] = Field(max_length=len(FILE_HEALTH_KINDS))
    items: list[_FileHealthWork] = Field(max_length=FILE_HEALTH_PAGE_SIZE)
    page: int = Field(ge=1)
    schema_version: ReviewFileHealthSchemaVersion
    # The works the filter keeps.
    total: int = Field(ge=0)
    works: int = Field(ge=0)


_NameText = Annotated[str, Field(min_length=1, max_length=512)]
_NameToken = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_NameFold = Literal["composition", "case", "spacing", "punctuation", "name_order"]


class _NameRoleCounts(_ClosedModel):
    groups: int = Field(ge=0)
    works: int = Field(ge=0)


class _NameVariantsLibrary(_ClosedModel):
    authors: _NameRoleCounts
    connection: str = Field(max_length=512)
    label: str = Field(max_length=512)
    library: str = Field(max_length=512)
    narrators: _NameRoleCounts


class _NameVariantsResponse(_ClosedModel):
    """Each library's count of names held under several forms (#1522)."""

    libraries: list[_NameVariantsLibrary] = Field(max_length=256)
    schema_version: ReviewNameVariantsSchemaVersion


class _NameForm(_ClosedModel):
    # True when the form differs from another of its group only in Unicode
    # composition: the two look identical.
    composition_only: bool
    form: _NameText
    token: _NameToken
    works: int = Field(ge=1)


class _NameGroup(_ClosedModel):
    """One name's stored forms, in code-point order; none is preferred."""

    folds: list[_NameFold] = Field(max_length=5)
    forms: list[_NameForm] = Field(min_length=2, max_length=16)
    more_forms: int = Field(ge=0)
    token: _NameToken
    works: int = Field(ge=1)


class _NameGroupsResponse(_ClosedModel):
    connection: str = Field(max_length=512)
    groups: list[_NameGroup] = Field(max_length=50)
    library: str = Field(max_length=512)
    next_cursor: str | None = Field(max_length=128)
    previous_cursor: str | None = Field(max_length=128)
    role: Literal["authors", "narrators"]
    schema_version: ReviewNameVariantsSchemaVersion
    total_groups: int = Field(ge=0)
    total_works: int = Field(ge=0)


class _NameWorksForm(_ClosedModel):
    form: _NameText
    works: int = Field(ge=1)


class _NameWork(_ClosedModel):
    authors: list[_NameText] = Field(max_length=16)
    review_case_id: str | None = Field(pattern=r"^review_case_[0-9a-f]{64}$")
    title: str = Field(min_length=1, max_length=512)
    work_id: str = Field(pattern=r"^library_work_[0-9a-f]{64}$")


class _NameWorksResponse(_ClosedModel):
    connection: str = Field(max_length=512)
    # Null for a token no work Library shows still holds: an empty page.
    form: _NameWorksForm | None
    library: str = Field(max_length=512)
    next_cursor: str | None = Field(max_length=128)
    previous_cursor: str | None = Field(max_length=128)
    role: Literal["authors", "narrators"]
    schema_version: ReviewNameVariantsSchemaVersion
    total: int = Field(ge=0)
    works: list[_NameWork] = Field(max_length=20)


_GenreId = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_GenreLibrary = Annotated[str, Field(min_length=1, max_length=128)]
_GenreChange = Literal[
    "map_name",
    "leave_out",
    "make_unknown",
    "undo_name",
    "add_genre",
    "rename_genre",
    "remove_genre",
    "undo_genre",
]


class _GenreMeaningGenres(_ClosedModel):
    genres: list[_GenreId] = Field(min_length=1, max_length=2)
    kind: Literal["genres"]


class _GenreMeaningLeftOut(_ClosedModel):
    kind: Literal["left_out"]
    reason: Literal[
        "yours",
        "format",
        "too_broad",
        "says_nothing",
        "different_things",
        "subject",
        "place_language",
    ]


class _GenreMeaningUnknown(_ClosedModel):
    kind: Literal["unknown"]


_GenreMeaning = Annotated[
    _GenreMeaningGenres | _GenreMeaningLeftOut | _GenreMeaningUnknown,
    Field(discriminator="kind"),
]


class _GenreListLibrary(_ClosedModel):
    label: str = Field(max_length=512)
    library: str = Field(max_length=512)


class _GenreListGenre(_ClosedModel):
    id: _GenreId
    name: _NameText
    # Null for a genre the owner added.
    starter_name: _NameText | None
    state: Literal["starter", "renamed", "added", "removed"]
    works: int = Field(ge=0)


class _GenreListName(_ClosedModel):
    meaning: _GenreMeaning
    mine: bool
    name: _NameText
    # Null for a name the starter list does not hold.
    starter: _GenreMeaning | None
    token: _NameToken
    works: int = Field(ge=0)


class _GenreUnknownName(_ClosedModel):
    held: int = Field(ge=0)
    name: _NameText
    # Works that do not hold the name but a source sends it for.
    offered: int = Field(ge=0)
    token: _NameToken


class _GenreUnknownNames(_ClosedModel):
    cursor: str | None = Field(max_length=128)
    names: list[_GenreUnknownName] = Field(max_length=100)
    total: int = Field(ge=0)


class _GenreListResponse(_ClosedModel):
    """One library's genre list, its names and its unknown names (#1347)."""

    genres: list[_GenreListGenre] = Field(max_length=2100)
    # Null when no library is configured.
    library: str | None = Field(max_length=512)
    libraries: list[_GenreListLibrary] = Field(max_length=256)
    names: list[_GenreListName] = Field(max_length=2700)
    owner_rows: int = Field(ge=0, le=2000)
    revision: int = Field(ge=0, le=20000)
    schema_version: ReviewGenreListSchemaVersion
    unknown: _GenreUnknownNames


class _GenreUnknownResponse(_ClosedModel):
    cursor: str | None = Field(max_length=128)
    library: str = Field(max_length=512)
    names: list[_GenreUnknownName] = Field(max_length=100)
    revision: int = Field(ge=0, le=20000)
    schema_version: ReviewGenreUnknownSchemaVersion
    total: int = Field(ge=0)


class _GenreSearchName(_ClosedModel):
    meaning: _GenreMeaning
    mine: bool
    name: _NameText
    token: _NameToken
    works: int = Field(ge=0)


class _GenreSearchResponse(_ClosedModel):
    exact_genre_id: _GenreId | None
    exact_token: _NameToken | None
    genres: list[_GenreId] = Field(max_length=2100)
    library: str = Field(max_length=512)
    names: list[_GenreSearchName] = Field(max_length=40)
    names_total: int = Field(ge=0)
    revision: int = Field(ge=0, le=20000)
    schema_version: ReviewGenreSearchSchemaVersion


class _GenreWork(_ClosedModel):
    authors: list[_NameText] = Field(max_length=16)
    connection: str = Field(max_length=512)
    item_id: str = Field(min_length=1, max_length=512)
    review_case_id: str | None = Field(pattern=r"^review_case_[0-9a-f]{64}$")
    title: str = Field(min_length=1, max_length=512)
    # The Library row the work opens, as Names gives it.
    work_id: str = Field(pattern=r"^library_work_[0-9a-f]{64}$")


_Hex64 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
_AppliedCount = Annotated[int, Field(ge=0, le=200)]
_GenreApplyConnection = Annotated[str, Field(min_length=1, max_length=128)]
_GenreApplyItem = Annotated[str, Field(min_length=1, max_length=512)]
_ReviewCaseId = Annotated[str, Field(pattern=r"^review_case_[0-9a-f]{64}$")]


class _GenreApplyWork(_ClosedModel):
    """One work a press of Apply reaches, by its address and listed case."""

    connection: _GenreApplyConnection
    item_id: _GenreApplyItem
    review_case_id: _ReviewCaseId | None


class _GenreApplySkipped(_ClosedModel):
    changed: _AppliedCount
    full: _AppliedCount
    no_case: _AppliedCount
    no_other_genre: _AppliedCount
    no_permission: _AppliedCount
    pinned: _AppliedCount
    preparing: _AppliedCount
    yours: _AppliedCount


class _GenreApplyActivity(_ClosedModel):
    """Where Activity shows a press's own row: the Activity search and days
    that find it (#1347)."""

    q: str = Field(min_length=1, max_length=128)
    range_days: Literal[30, 90]


class _GenreApplyStatus(_ClosedModel):
    """One press's counts: decided and skipped works, where each chosen
    work's write stands, and where Activity shows its row (#1347)."""

    activity: _GenreApplyActivity
    application_id: _Hex64
    changed: _AppliedCount
    chosen: _AppliedCount
    finished: bool
    listed: int = Field(ge=1, le=200)
    not_changed: _AppliedCount
    skipped: _GenreApplySkipped
    stopped: Literal["genre_list_changed"] | None
    stopped_connection: _AppliedCount
    writing: _AppliedCount


class _GenreApplyOffer(_ClosedModel):
    """What Apply offers for an answered name: the works the next press
    reaches, the list revision and covered spellings it binds, and the
    latest press of the same answer."""

    group_digest: _Hex64
    latest: _GenreApplyStatus | None
    listing_total: int = Field(ge=0)
    revision: int = Field(ge=1, le=20000)
    works: list[_GenreApplyWork] = Field(max_length=200)


class _GenreWorksResponse(_ClosedModel):
    apply: _GenreApplyOffer | None
    library: str = Field(max_length=512)
    schema_version: ReviewGenreWorksSchemaVersion
    total: int = Field(ge=0)
    works: list[_GenreWork] = Field(max_length=4)


class _GenreApplyRequest(_ClosedModel):
    group_digest: _Hex64
    library: _GenreLibrary
    name_token: _NameToken
    revision: int = Field(ge=1, le=20000)
    works: list[_GenreApplyWork] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def _distinct(self) -> Self:
        if len({(work.connection, work.item_id) for work in self.works}) != len(
            self.works
        ):
            raise ValueError("works repeat")
        return self


class _GenreApplyResponse(_GenreApplyStatus):
    replayed: bool
    schema_version: GenreAnswerApplicationSchemaVersion


class _GenreListChangeRequest(_ClosedModel):
    change: _GenreChange
    genre_id: _GenreId | None = None
    genres: list[_GenreId] | None = Field(default=None, min_length=1, max_length=2)
    library: _GenreLibrary
    # Typed text: its length and safety answer their own codes, not `invalid`.
    name: str | None = Field(default=None, min_length=1)
    name_token: _NameToken | None = None
    replace: bool = False
    revision: int = Field(ge=0, le=20000)


class _GenreListChangeResponse(_ClosedModel):
    library: str = Field(max_length=512)
    replayed: bool
    restarted: int = Field(ge=0)
    revision: int = Field(ge=1, le=20000)
    schema_version: GenreListChangeSchemaVersion


class _CoverCalibrationResponse(_ClosedModel):
    """The works calibration offers now, in the order to pick (#1372 PR 3)."""

    items: list[_CoverWork] = Field(max_length=25)
    schema_version: ReviewCoverCalibrationSchemaVersion


class _LibraryValueFlag(_ClosedModel):
    """One Looks wrong finding: the rule and the field it names, never a value."""

    destination: ValueFlagDestination
    rule: ValueFlagRule

    @model_validator(mode="after")
    def _credit_label_names_a_contributor(self) -> Self:
        if (self.rule == "credit_label") is (self.destination == "title"):
            raise ValueError("value flag destination is inconsistent")
        return self


class _LibraryLink(_ClosedModel):
    """A row's book link state and source; the selected work reads the rest (#1477)."""

    state: Literal[
        "linked",
        "preparing",
        "preparation_failed",
        "waiting",
        "contradicted",
        "needs_replacing",
    ]
    # How the link was made: chosen from a source, or named by an identifiers
    # file (#1478), which names no source.
    source: Literal["search", "file"]
    # The linked source, so a waiting row can say which source it waits for.
    provider: _OwnerLinkProvider | None

    @model_validator(mode="after")
    def _a_file_link_names_no_source(self) -> Self:
        if (self.source == "file") != (self.provider is None):
            raise ValueError("owner link source is inconsistent")
        return self


class _LibraryWork(_ClosedModel):
    authors: list[str]
    attention_count: _Count
    pinned_count: _Count
    attention_state: Literal[
        "needs_attention", "no_attention_needed", "not_matched", "preparation_failed"
    ]
    cover: _LibraryCover | None = None
    detail_url: str | None
    # `case` opens a review case, `report` opens the recorded evidence of a
    # work that has none, and `None` means there is nothing to open. Closed
    # here so a client switches on the kind rather than on the URL's shape.
    detail_kind: Literal["case", "report"] | None
    dispositions: list[str]
    item: str
    library: str
    # Whether the header offers Find this book: the link view's `offered`
    # rule, carried with the row so the header shows its final entry at once.
    find_offered: bool
    link: _LibraryLink | None
    library_display_name: str | None = Field(default=None, max_length=512)
    media_kind: _MediaKind
    review_case_id: str | None
    summary: _LibraryWorkSummary | None = None
    title: str
    work_id: str
    preparation: _PreparationFailure | None = None
    preparation_outcomes: list[_ProviderOutcome]
    # In rule-list order, at most one per destination and rule (#1334).
    value_flags: list[_LibraryValueFlag] = Field(max_length=9)


class _ReportChapter(_ClosedModel):
    end_milliseconds: int = Field(ge=0)
    ordinal: int = Field(ge=1)
    start_milliseconds: int = Field(ge=0)
    title: str | None = Field(default=None, max_length=280)


class _ReportEmbeddedCover(_ClosedModel):
    present: bool
    surface: (
        Literal[
            "container_format",
            "container_stream",
            "mp4_ilst",
            "mp4_freeform",
            "mp4_freeform_tone",
            "id3_frame",
            "id3_user_text",
            "sidecar_libation",
            "sidecar_opf",
            "sidecar_nfo",
            "sidecar_cue",
            "path_folder",
            "path_file",
        ]
        | None
    ) = None


class _ReportEvidence(_ClosedModel):
    basis: _ClaimBasis
    kind: Literal[
        "title",
        "subtitle",
        "creator",
        "contributor",
        "series",
        "series_sequence",
        "isbn",
        "asin",
        "publication_date",
        "date_event",
        "contextual_credit",
        "publisher",
        "description",
        "language",
        "subject",
        "imprint",
        "genre",
        "tag",
        "duration",
        "performance_type",
        "adult_product",
    ]
    # The words the value was read from; null when they say no more than it.
    passage: str | None = Field(max_length=512)
    # Distinct fixed roles joined with `+` run to 94 characters
    # (`evidence_bounds.validate_role_projection`).
    role: str | None = Field(default=None, max_length=94)
    state: Literal[
        "valid",
        "absent",
        "malformed",
        "oversized",
        "unsupported",
        "untyped",
        "inapplicable",
    ]
    value: str = Field(max_length=1024)


class _ReportProviderEvidence(_ClosedModel):
    candidate: str = Field(max_length=128)
    kind: str = Field(max_length=64)
    provider: str = Field(max_length=128)
    role: str | None = Field(default=None, max_length=94)
    state: str = Field(max_length=32)
    value: str | None = Field(default=None, max_length=16_384)


class _ReportDetailResponse(_ClosedModel):
    recording_identity_basis: _RecordingIdentityBasis | None
    recording_admission_basis: _RecordingAdmissionBasis | None
    audiobook_review_scope: Literal["work", "recording"] | None
    chapters: list[_ReportChapter] = Field(max_length=1024)
    chapters_truncated: bool
    connection: str = Field(max_length=512)
    embedded_cover: _ReportEmbeddedCover
    # Nothing in the domain caps a report's claim count -- only the report's
    # own byte ceiling does -- so the projection truncates to this bound and
    # says it did, rather than the transport refusing a claim-rich work.
    evidence: list[_ReportEvidence] = Field(max_length=1024)
    evidence_truncated: bool
    item: str = Field(max_length=512)
    library: str = Field(max_length=512)
    library_display_name: str | None = Field(default=None, max_length=512)
    media_kind: _MediaKind
    # What is wrong with the media, separate from what the evidence says about
    # the work. Bounded by the domain's own ceiling of one observation per kind
    # per track.
    media_health: list[_MediaHealthObservation] = Field(
        max_length=MAX_HEALTH_OBSERVATIONS
    )
    # The files beside the audio that were set aside, and why (#1795).
    sidecars_set_aside: _SidecarsSetAside
    # The two provider surfaces: what every configured provider was asked and
    # how it ended, and what the admitted candidates stated. Both are bounded
    # exactly as the local evidence above is.
    provider_sources: list[_ProviderOutcome] = Field(max_length=1024)
    provider_evidence: list[_ReportProviderEvidence] = Field(max_length=1024)
    provider_evidence_truncated: bool
    report_id: str = Field(max_length=128)
    schema_version: ReviewReportDetailSchemaVersion
    title: str = Field(max_length=1024)

    @model_validator(mode="after")
    def consistent_audiobook_scope(self) -> Self:
        if (
            (
                (
                    self.recording_identity_basis is not None
                    or self.recording_admission_basis is not None
                )
                and self.audiobook_review_scope != "recording"
            )
            or (
                self.recording_admission_basis is not None
                and self.recording_identity_basis is not None
            )
            or (
                self.media_kind not in {"m4b", "m4a", "mp3"}
                and self.audiobook_review_scope is not None
            )
        ):
            raise ValueError("audiobook review scope is inconsistent")
        return self


# A row position: SQLite's rowid, bounded as the browser holds an integer.
_ListingPosition: TypeAlias = Annotated[
    StrictInt, Field(ge=0, le=9_007_199_254_740_991)
]


class _LibraryListing(_ClosedModel):
    """How far Library's listing had got when a page was read (#1351)."""

    packages: _ListingPosition
    reports: _ListingPosition
    works: _ListingPosition


class _LibraryVisitRequest(_ClosedModel):
    # The `listing` of a New lens the browser showed, or null for any other
    # use of Library (ADR-0103).
    listing: _LibraryListing | None


class _LibraryResponse(_ClosedModel):
    counts: _ReviewCounts
    items: list[_LibraryWork]
    lens: Literal[
        "all",
        "new",
        "flagged",
        "needs_attention",
        "no_attention_needed",
        "not_matched",
        "preparation_failed",
    ]
    # What the browser hands back once it has shown the New lens (#1351).
    listing: _LibraryListing
    next_cursor: str | None
    page: _Count
    previous_cursor: str | None
    query: str | None
    # Closed, like every other read model's discriminator. A bounded string let
    # the library token move without the wire contract moving with it, which is
    # how `review-library-v1` gained a required `media_health` member and stayed
    # v1; the literal makes the declared version and the served shape the same
    # statement, and publishes it in the OpenAPI a client is built from.
    schema_version: ReviewLibrarySchemaVersion


class _LibraryProgressLibrary(_ClosedModel):
    connection: str = Field(max_length=512)
    counts: _ReviewCounts
    library: str = Field(max_length=512)
    library_display_name: str = Field(max_length=512)


class _LibraryProgressField(_ClosedModel):
    destination: _TargetDestination
    # The works whose field Attention lists; a field with none is left out.
    need_you: int = Field(ge=1)


class _LibraryProgressResponse(_ClosedModel):
    """Library's counts in total and per library, and Attention's fields (#1335).

    Computed from current state on each request; `totals` equals the `counts`
    `GET /api/v1/library` answers on the same state.
    """

    fields: list[_LibraryProgressField] = Field(max_length=16)
    libraries: list[_LibraryProgressLibrary] = Field(max_length=256)
    totals: _ReviewCounts


class _AttentionItem(_ClosedModel):
    # Why the record's earlier answer asks the field again, as the case
    # page says it (review-attention v2).
    asked_again: _AskedAgain | None
    authors: list[str]
    classification_reason: str
    destination: _TargetDestination
    detail_url: str
    item: str
    library: str
    library_display_name: str | None = Field(default=None, max_length=512)
    media_kind: _MediaKind
    notices: list[str]
    provenance: list[str]
    review_case_id: str
    title: str
    work_attention_count: _Count


class _AttentionResponse(_ClosedModel):
    items: list[_AttentionItem]
    next_cursor: str | None
    query: str | None
    schema_version: ReviewAttentionSchemaVersion
    total: _Count


class _ActivityPrepared(_ClosedModel):
    automatic: _Count
    human: _Count
    total: _Count
    # Of `automatic`, the decisions an earlier version qualified: prepared,
    # but no consent can apply them, so they are not waiting for permission
    # (#1261).
    stale_manifest: _Count


class _ActivityLibrary(_ClosedModel):
    connection: str
    library: str
    prepared: _ActivityPrepared | None = None


class _ActivityDestination(_ClosedModel):
    consented: bool
    destination: _TargetDestination
    # What this destination's permission would carry: not a decision an
    # earlier version qualified (#1261).
    prepared: int = Field(default=0, ge=0)
    state: Literal["allowed", "not_ready", _SuspensionReason]


class _ActivityCapability(_ClosedModel):
    connection: str
    destinations: list[_ActivityDestination]
    library: str
    state: Literal[
        "allowed", "partially_allowed", "connection_unavailable", "not_ready"
    ]


class _ActivityEvidence(_ClosedModel):
    label: str = Field(max_length=64)
    value: str = Field(max_length=512)
    # A description value's formatted copy, cut well nested to the same
    # bound, shown in place of the text; left out where there is none (#2003).
    formatted: str | None = Field(
        default=None, max_length=512, exclude_if=lambda value: value is None
    )


class _ActivityPolicyChange(_ClosedModel):
    field: str = Field(max_length=64)
    setting: str = Field(max_length=64)
    previous: str = Field(max_length=512)
    next: str = Field(max_length=512)


class _ActivityDiagnostic(_ClosedModel):
    event_class: Literal["automatic_decision"]
    reason: Literal["automatic_authority_unavailable"]


class _ActivityEvent(_ClosedModel):
    author_label: str = Field(default="Author details are not recorded", max_length=512)
    # What the owner reads across the row, in order: which work or setting
    # changed, the exact change, and the result. ``change_detail`` is the same
    # change as a whole sentence, for the reader who hears the row rather than
    # seeing the arrow (#636).
    category: Literal["owner", "automatic", "policy", "recovery"] = "recovery"
    change: str = Field(default="Recorded", max_length=512)
    change_id: str = Field(default="recorded-change", max_length=128)
    change_detail: str = Field(default="Recorded", max_length=512)
    # The preparation report an automatic no-change check belongs to; the
    # browser gathers a page's checks by it and never shows it (#1281).
    check_group: str | None = Field(default=None, pattern=r"^report_[0-9a-f]{64}$")
    destination: str = Field(max_length=512)
    diagnostic: _ActivityDiagnostic | None = None
    event_id: str = Field(default="recorded-event", max_length=128)
    event_type: Literal["review", "policy", "metadata", "safety", "unknown"] = "unknown"
    evidence: list[_ActivityEvidence] = Field(default_factory=list, max_length=8)
    failure: str | None = Field(default=None, max_length=512)
    field_label: str = Field(default="Recorded field", max_length=64)
    # Set only on an identifiers file import's row (#1478): the import its
    # Details read live and Withdraw this import names.
    identifier_import_id: str | None = Field(
        default=None, pattern=r"^identifier_import_[0-9a-f]{64}$"
    )
    # A Policy row's exact From/To. Every other category keeps the compact
    # detail density rather than inheriting policy-detail bulk.
    policy_changes: list[_ActivityPolicyChange] = Field(
        default_factory=list, max_length=32
    )
    library: str = Field(max_length=512)
    # What current state adds to a row without changing its result: an owner
    # choice that no longer counts, so the field asks again (after the work
    # came back, or after Book matching changed its offer), a planned
    # automatic write held while Automatic is off (#1711), a planned owner
    # write waiting for its work's Book matching check (#1355), or any unsent
    # write waiting for its work's changed book link to be read (#2246). A
    # choice Book matching asked again that was already written and verified
    # reads `asked_again_matching_written`, since Audiobookshelf keeps its
    # value.
    # An automatic choice an owner hold keeps unwritten until Resume reads
    # `held` (ADR-0085). The record's answer the work's current case asks
    # again says why (#2039): the choices or the value changed, a later
    # choice was withdrawn, Resume did not finish, the plan was retired, or
    # Book matching changed it; `asked_again` is any other reason. A stopped
    # write's latest row reads `retry_waiting` while it is tried again, and
    # `retry_stopped` once it stopped trying and waits for Try again,
    # `retry_spent` once its history has no room for another try, and a
    # stopped cover's `cover_stopped` until it is chosen again (#2245). A
    # stopped title and subtitle write with only its subtitle answered reads
    # `title_stopped` until the title is chosen (#2270).
    note: (
        Literal[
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
        ]
        | None
    ) = None
    occurred_at: int | None = Field(default=None, ge=0)
    origin: str = Field(max_length=512)
    state: str = Field(max_length=512)
    transition_id: str | None = Field(default=None, max_length=128)
    work_label: str = Field(default="Recorded work", max_length=512)
    work_id: str = Field(max_length=512)

    @model_validator(mode="after")
    def formatted_evidence(self) -> _ActivityEvent:
        if self.destination != "description" and any(
            fact.formatted is not None for fact in self.evidence
        ):
            raise ValueError("only a description fact carries a formatted copy")
        return self


class _ActivityTransition(_ClosedModel):
    event_id: str = Field(max_length=128)
    occurred_at: int
    sequence: int = Field(ge=1)
    state: str = Field(max_length=512)
    failure: str | None = Field(max_length=512)


class _ActivityTransitions(_ClosedModel):
    events: list[_ActivityTransition] = Field(max_length=20)
    has_more: bool = False


class _ActivitySuspension(_ClosedModel):
    connection: str
    destination: str | None
    reason: _SuspensionReason
    scope: str
    updated_at: _Count


class _WritePlanRow(_ClosedModel):
    """One prepared change in words: no work, item or decision identity (#1336)."""

    work: str = Field(max_length=512)
    authors: str = Field(max_length=512)
    current: str = Field(max_length=512)
    new: str = Field(max_length=512)
    reason: str = Field(max_length=512)
    # Distinct names from a closed set, so the bound admits all of them.
    sources: list[Annotated[str, Field(max_length=128)]] = Field(
        max_length=len(PLAN_SOURCE_LABELS)
    )


class _WritePlanGroup(_ClosedModel):
    library: str = Field(max_length=512)
    destination: _TargetDestination
    kind: Literal["human", "automatic"]
    count: _Count
    rows: list[_WritePlanRow] = Field(max_length=25)


class _WritePlan(_ClosedModel):
    total: _Count
    groups: list[_WritePlanGroup] = Field(max_length=1024)


class _ActivityLedger(_ClosedModel):
    event_type: Literal["all", "review", "policy", "metadata", "safety", "unknown"]
    page: int = Field(ge=1, le=1_000_000)
    page_count: int = Field(ge=1, le=1_000_000)
    page_size: Literal[25, 50, 100]
    query: str | None = Field(default=None, max_length=128)
    range_days: Literal[7, 30, 90]
    total: int = Field(ge=0)


class _ActivityWaitingReasons(_ClosedModel):
    applying: int = Field(ge=0)
    awaiting_permission: int = Field(ge=0)
    awaiting_preparation: int = Field(ge=0)
    held_for_recovery: int = Field(ge=0)
    retrying: int = Field(ge=0)
    scheduled: int = Field(ge=0)


class _ActivityWaiting(_ClosedModel):
    destination: _TargetDestination
    library: str = Field(max_length=512)
    state: str = Field(max_length=512)
    work_id: str = Field(max_length=512)
    work_label: str = Field(max_length=512)


class _ProviderRecoveryActivity(_ClosedModel):
    failure_reasons: Annotated[
        list[
            Literal[
                "authentication",
                "authorization",
                "configuration",
                "rate_limited",
                "burst_throttled",
                "quota_exhausted",
                "transient",
            ]
        ],
        AfterValidator(_distinct),
    ] = Field(
        default_factory=list, max_length=7, json_schema_extra={"uniqueItems": True}
    )
    affected_count: int = Field(ge=1, le=1_000_000)
    dispatch_reasons: Annotated[
        list[
            Literal[
                "missing_corroboration",
                "zero_provider_evidence",
                "settleable_disagreement",
                "blanket_scan",
            ]
        ],
        AfterValidator(_distinct),
    ] = Field(
        default_factory=list, max_length=4, json_schema_extra={"uniqueItems": True}
    )
    next_eligible_at: int | None = Field(default=None, ge=0, le=8_640_000_000_000)
    state: Literal["waiting", "checking", "dormant", "recovered", "fanout", "exhausted"]


class _ActivityLapsedConsent(_ClosedModel):
    """A library whose write permission no longer applies, and why (#1370)."""

    connection: str
    library: str
    reason: Literal["library_changed", "library_unresolved", "policy_changed"]


class _ActivityPermissionReadiness(_ClosedModel):
    backup_ready: bool | None
    capabilities: list[_ActivityCapability]
    configured_libraries: list[_ActivityLibrary]
    prepared: _ActivityPrepared
    plan: _WritePlan


class _ActivityConsentState(_ClosedModel):
    backup_ready: None
    capabilities: list[_ActivityCapability]
    configured_libraries: list[_ActivityLibrary]
    lapsed_consents: list[_ActivityLapsedConsent]
    paused: bool
    waiting: _ActivityWaitingReasons


class _ActivityResponse(_ClosedModel):
    backup_ready: None
    capabilities: list[_ActivityCapability]
    configured_libraries: list[_ActivityLibrary]
    consented_libraries: list[_ActivityLibrary]
    counts: dict[str, _Count]
    enabled_libraries: list[_ActivityLibrary]
    events: list[_ActivityEvent]
    example: None
    lapsed_consents: list[_ActivityLapsedConsent]
    last_failure: str | None
    ledger: _ActivityLedger
    current_waiting: _ActivityWaiting | None
    # Changes stopped until the owner acts on what their row says (#1430).
    owner_action_required: int = Field(ge=0)
    paused: bool
    prepared: _ActivityPrepared
    provider_recovery: list[_ProviderRecoveryActivity] = Field(
        default_factory=list, max_length=100
    )
    schema_version: ContinuousFieldActivitySchemaVersion
    suspensions: list[_ActivitySuspension]
    waiting: _ActivityWaitingReasons
    # Passes have failed unexpectedly for 30 minutes (#2711).
    writes_failing: bool


class _PreparationStage(_ClosedModel):
    stage: Literal[
        "queued",
        "extracting",
        "providers",
        "proposals",
        "admission",
        "projection",
        "ready",
        "recorded",
        "not_matched",
        "failed",
    ]
    count: int = Field(ge=0)


class _PreparationProgress(_ClosedModel):
    scan_id: str | None
    connection: str
    library: str
    library_id: str
    state: Literal[
        "idle",
        "queued",
        "discovering",
        "processing",
        "completed",
        "completed_with_failures",
    ]
    checked: _Count
    total: _Count
    ready: _Count
    blocked: _Count
    recorded: _Count
    not_matched: _Count
    rescan_requested: bool
    # Why this library's last discovery stopped (#2013); null otherwise.
    discovery_failure: (
        Literal[
            "library_unavailable",
            "library_too_large",
            "response_too_large",
            "response_unreadable",
            "catalogue_unavailable",
            "persistence",
            "unknown",
        ]
        | None
    )
    stages: list[_PreparationStage] = Field(default_factory=list, max_length=10)
    # When preparation scans a library whose scan ended with failures again by
    # itself (#2198); null for any other library, while paused, or when none
    # will run.
    next_scan_at: int | None = Field(default=None, ge=0)


class _PreparationConnection(_ClosedModel):
    connection: str
    code: Literal["tls", "authentication", "authorization", "unavailable"]
    state: Literal["paused", "checking", "recovered"]
    affected: int = Field(ge=0)
    updated_at: int = Field(ge=0)
    # When preparation checks an unavailable connection again by itself
    # (#2186); null when no automatic check will run.
    next_check_at: int | None = Field(default=None, ge=0)


class _PreparationTriggerRecord(_ClosedModel):
    trigger: Literal[
        "initial_setup",
        "manual_scan",
        "library_added",
        "title_recovery",
        "automatic_confirmed",
        "matching_changed",
        "book_linked",
        "reviewer_changed",
        "source_added",
    ]
    accepted_count: int = Field(ge=1)
    first_accepted_at: int = Field(ge=0)
    last_accepted_at: int = Field(ge=0)


class _PreparationPassage(_ClosedModel):
    read: int = Field(ge=0)
    searches_finished: int = Field(ge=0)
    compared: int = Field(ge=0)
    checked: int = Field(ge=0)
    ready: int = Field(ge=0)
    failed: int = Field(ge=0)


class _PreparationActiveBook(_ClosedModel):
    name: StrictStr = Field(min_length=1, max_length=2048)
    stage: str = Field(max_length=64)


class _PreparationCompletion(_ClosedModel):
    name: StrictStr = Field(min_length=1, max_length=2048)
    outcome: Literal["ready", "failed"]
    completed_at: int = Field(ge=0)


class _PreparationNow(_ClosedModel):
    """The run's works as they stand now, from the masthead's own rows (#1366)."""

    ready: int = Field(ge=0)
    recorded: int = Field(ge=0)
    not_matched: int = Field(ge=0)
    failed: int = Field(ge=0)
    in_progress: int = Field(ge=0)
    scan_ids: list[StrictStr] = Field(max_length=128)


class _PreparationPresentation(_ClosedModel):
    run_id: StrictStr = Field(pattern=r"^preparation_run_[0-9a-f]{64}$")
    state: Literal[
        "starting",
        "running",
        "blocked",
        "completed_clean",
        "completed_with_failures",
        "dismissed",
    ]
    # One per trigger family, as the domain bounds it.
    triggers: list[_PreparationTriggerRecord] = Field(min_length=1, max_length=9)
    passage: _PreparationPassage
    active_books: list[_PreparationActiveBook] = Field(max_length=5)
    active_overflow: int = Field(ge=0)
    recent_completions: list[_PreparationCompletion] = Field(max_length=8)
    throughput_per_minute: float = Field(ge=0)
    started_at: int = Field(ge=0)
    updated_at: int = Field(ge=0)
    completed_at: int | None = Field(default=None, ge=0)
    total: int = Field(ge=0)
    dismissible: bool
    now: _PreparationNow | None = None


class _SetAsideItem(_ClosedModel):
    """One work's field the upgrade set aside (#2155)."""

    kind: Literal["resume_closed", "description_asked", "cover_asked"]
    connection: StrictStr
    library: StrictStr
    item_id: StrictStr
    destination: StrictStr = Field(min_length=1, max_length=64)
    # The record's title for the work, if it has one.
    title: StrictStr | None
    # The work's current case, once preparation has reached it.
    review_case_id: StrictStr | None


class _UpgradeNotice(_ClosedModel):
    """The answers a regeneration kept and asked again, what it set aside,
    and the fields a build since the last dismissed notice writes for the
    first time, until dismissed."""

    # The run's ledger id and finish second, `<id>-<finished_at>` (#2232).
    regeneration_id: StrictStr = Field(min_length=1, max_length=128)
    # The first new cases are still being checked; the counts are so far.
    preparing: bool
    kept: int = Field(ge=0)
    asked_again: int = Field(ge=0)
    # Answers no new case has checked yet; some can stay so for good.
    not_yet_checked: int = Field(ge=0)
    # In the upgrades' order, all of them since the last dismissed notice:
    # owner actions bound it, a few rows per work at most (#2155, #2195).
    set_aside: list[_SetAsideItem]
    set_aside_total: int = Field(ge=0)
    policy_check_settled: bool
    # Questions preparation has sent the reviewer since, with no kept answer.
    reviewer_requests: int = Field(ge=0)
    # Writes Audiobookshelf may have received before the upgrade, each read
    # back when the server started (#2200).
    writes_kept_for_readback: int = Field(ge=0)
    # Fields a build since the last dismissed notice writes for the first
    # time (#2184).
    added_destinations: Annotated[
        list[_TargetDestination],
        Field(max_length=16, json_schema_extra={"uniqueItems": True}),
        AfterValidator(_distinct),
    ]
    # The restore point still holds the copy this upgrade took (#2195).
    restore_point_kept: bool
    # What the upgrades' ledger migrations reset since the last dismissed
    # notice, in the build's own words, each listed once; the chain bounds
    # how many and how long (#2156).
    reset: Annotated[
        list[
            Annotated[
                StrictStr,
                Field(min_length=1, max_length=RESET_WORD_CHARACTERS_MAX),
            ]
        ],
        Field(max_length=RESET_WORDS_MAX),
    ]
    # The options whose meaning an upgrade since the last dismissed notice
    # changed, for a library that sends them to Automatic (#1347).
    changed_options: Annotated[
        list[ChangedOption],
        Field(max_length=1, json_schema_extra={"uniqueItems": True}),
        AfterValidator(_distinct),
    ]


class _UpgradeNoticeResponse(_ClosedModel):
    notice: _UpgradeNotice | None
    schema_version: UpgradeNoticeSchemaVersion = UPGRADE_NOTICE_SCHEMA


class _RestorePointResponse(_ClosedModel):
    # An opaque digest, or None when no restore point is kept (#2164).
    revision: Annotated[StrictStr, Field(pattern=r"^[0-9a-f]{64}$")] | None
    # The second the server deletes it, or None when it has no day (#2187).
    deletes_at: Annotated[StrictInt, Field(ge=0)] | None


class _RestorePointDeleteRequest(_ClosedModel):
    expected_revision: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")


class _PreparationDismissRequest(_ClosedModel):
    run_id: StrictStr = Field(pattern=r"^preparation_run_[0-9a-f]{64}$")


class _PreparationThrottleEntry(_ClosedModel):
    library: StrictStr = Field(min_length=1, max_length=64)
    adapter: ProviderAdapter
    state: Literal["waiting", "dormant", "checking", "exhausted"]
    reasons: list[
        Literal[
            "authentication",
            "authorization",
            "configuration",
            "rate_limited",
            "burst_throttled",
            "quota_exhausted",
            "transient",
        ]
    ] = Field(max_length=7)
    deferred: int = Field(ge=0)
    next_retry_at: int | None = Field(ge=0, le=8_640_000_000_000)
    remedy: Literal["add_api_key", "check_api_key"] | None
    notice_at: int | None = Field(ge=0, le=8_640_000_000_000)
    untried: bool


class _PreparationThrottleSource(_ClosedModel):
    library: StrictStr = Field(min_length=1, max_length=64)
    adapter: ProviderAdapter


class _PreparationThrottling(_ClosedModel):
    generation: int = Field(ge=1)
    retry: Literal["available", "managed_by_file", "unavailable"]
    entries: list[_PreparationThrottleEntry] = Field(max_length=256)
    answered: list[_PreparationThrottleSource] = Field(max_length=256)


class _ReviewerPause(_ClosedModel):
    """A reviewer service paused after it refused for credit (#2279), or,
    while a monthly limit is set, after 3 questions in a row whose cost it did
    not confirm (ADR-0120): `next_check_at` is when its next question goes
    through, null when no failed cover comparison a projection will reach
    waits on it."""

    service: Literal["anthropic", "openai", "openrouter"]
    reason: Literal["quota_exhausted", "spend_limit_reached", "unconfirmed_charges"]
    next_check_at: int | None = Field(ge=0, le=8_640_000_000_000)


class _ReviewerLimit(_ClosedModel):
    """A reviewer task at its daily limit today (#2773): the limit, when a
    question was first refused at it, and the UTC midnight questions resume
    at."""

    task: Literal["cover_observation", "description_rewrite"]
    limit: int = Field(ge=1, le=50_000)
    reached_at: int = Field(ge=0, le=8_640_000_000_000)
    resumes_at: int = Field(ge=0, le=8_640_000_000_000)


class _PreparationResponse(_ClosedModel):
    libraries: list[_PreparationProgress]
    connections: list[_PreparationConnection] = Field(default_factory=list)
    paused: bool = False
    active: bool = False
    actionable: bool = False
    recovery_required: bool = False
    first_boot: bool = False
    first_boot_complete: bool = False
    first_boot_works: int | None = Field(default=None, ge=0)
    presentation: _PreparationPresentation | None = None
    provider_throttling: _PreparationThrottling | None = None
    reviewer_pauses: list[_ReviewerPause] = Field(default_factory=list, max_length=3)
    reviewer_limits: list[_ReviewerLimit] = Field(default_factory=list, max_length=2)
    schema_version: ReviewPreparationSchemaVersion = REVIEW_PREPARATION_SCHEMA


class _CoverConfirmation(_ClosedModel):
    expected_selection_id: StrictStr | None = Field(
        pattern=r"^cover_selection_[0-9a-f]{64}$"
    )
    confirm_unverified_match: StrictBool


class _DecisionRequest(_ClosedModel):
    cover_confirmation: _CoverConfirmation | None = None
    destination: StrictStr = Field(min_length=1, max_length=64)
    outcome: _HumanDecisionOutcome
    proposal_id: StrictStr = Field(pattern=r"^review_proposal_[0-9a-f]{64}$")
    selected_value: _OwnerValue | None = None
    target_fingerprint: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    consideration_id: StrictStr | None = Field(
        default=None, pattern=r"^cover_consideration_[0-9a-f]{64}$"
    )
    # The field's `offer_digest` as the page showed it (#1355, S10).
    offered_alternatives_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    # For a pin, the owner's decision the page showed for the field, or null
    # where it showed none: a pin over any other is refused (#3017).
    expected_decision_id: StrictStr | None = Field(
        default=None, pattern=r"^human_decision_[0-9a-f]{64}$"
    )


class _DecisionAcknowledgement(_DecisionProjection):
    # An owner's request is never carried, so it is never `settled`, and the
    # acknowledgement keeps its version (ADR-0108).
    application: Literal["apply", "recorded_only"]
    confirmation: _DecisionConfirmation
    # The stream positions this decision's own announcements were given, so the
    # tab that recorded it can recognise its echo. Three: the case, its Library
    # row, and the write queue. Bounded because it is a fixed set of
    # announcements, not a log.
    invalidation_sequences: list[Annotated[int, Field(ge=1)]] = Field(max_length=8)
    schema_version: HumanDecisionAckSchemaVersion


class _PolicyDraftRequest(_ClosedModel):
    name: StrictStr = Field(min_length=1, max_length=80)
    options: dict[StrictStr, StrictStr] = Field(max_length=16)
    destinations: dict[StrictStr, StrictStr] = Field(max_length=16)


class _PolicyDraftResponse(_ClosedModel):
    policy_id: str


class _PolicyProfile(_StoredDocumentCopy):
    destinations: dict[StrictStr, StrictStr] = Field(max_length=16)
    name: StrictStr = Field(min_length=1, max_length=80)
    options: dict[StrictStr, StrictStr] = Field(max_length=16)


class _RichQualificationBase(_ClosedModel):
    operation_scope: Literal[
        "none",
        "fill",
        "fill_or_replace",
        "fill_or_respell",
        "preserve",
        "add",
        "replace",
    ]
    candidate_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")


class _SubtitleFillQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["passing_automatic"]
    field: Literal["subtitle"]
    option: Literal["fill_empty", "replace_descriptive"]


class _SubtitleSplitQualification(_RichQualificationBase):
    automatic_available: Literal[False]
    disposition: Literal["not_qualified"]
    field: Literal["subtitle"]
    option: Literal["corroborated_split"]


class _SeriesQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["passing_automatic"]
    field: Literal["series"]
    option: Literal["primary_narrative", "source_order", "all_qualified"]


class _GenresQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["passing_automatic"]
    field: Literal["genres"]
    option: Literal["fill_empty", "add", "replace"]


class _TagsOffQualification(_RichQualificationBase):
    automatic_available: Literal[False]
    disposition: Literal["policy_only"]
    field: Literal["tags"]
    option: Literal["off"]


class _TagsQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["passing_automatic"]
    field: Literal["tags"]
    option: Literal["fill_empty", "add", "replace"]


class _DescriptionQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["passing_automatic"]
    field: Literal["description_fill"]
    option: Literal["safe_plain_text"]


class _GoogleDescriptionQualification(_RichQualificationBase):
    automatic_available: Literal[False]
    disposition: Literal["not_qualified"]
    field: Literal["description_fill"]
    option: Literal["google_visible_text"]


class _IsbnQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["passing_automatic"]
    field: Literal["isbn_form"]
    option: Literal["preserve_exact", "prefer_isbn13"]


class _AsinQualification(_RichQualificationBase):
    automatic_available: Literal[False]
    disposition: Literal["insufficient_coverage"]
    field: Literal["asin"]
    option: Literal["preserve_exact", "ebook_manifestation"]


class _ExplicitQualification(_RichQualificationBase):
    automatic_available: Literal[False]
    disposition: Literal["passing_human_only"]
    field: Literal["explicit"]
    option: Literal["unsupported"]


class _CoverQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["pass"]
    field: Literal["cover_order"]
    option: Literal["fixed_source_order"]


class _TitleEbookQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["pass"]
    field: Literal["title_layout"]
    option: Literal["preserve", "title_and_subtitle"]


class _DateEbookQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["pass"]
    field: Literal["date_precision"]
    option: Literal["year", "full_date"]


class _LanguageEbookQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["pass"]
    field: Literal["language_rendering"]
    option: Literal["display_name"]


class _ContributorEbookQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["pass"]
    field: Literal["contributor_names"]
    option: Literal["preserve", "canonical"]


class _PublisherEbookQualification(_RichQualificationBase):
    automatic_available: Literal[True]
    disposition: Literal["pass"]
    field: Literal["publisher_preference"]
    option: Literal["publisher"]


class _ImprintEbookQualification(_RichQualificationBase):
    automatic_available: Literal[False]
    disposition: Literal["not_qualified"]
    field: Literal["publisher_preference"]
    option: Literal["imprint"]


class _SeriesEditEbookQualification(_RichQualificationBase):
    automatic_available: Literal[False]
    disposition: Literal["not_qualified"]
    field: Literal["series"]
    option: Literal["add_qualified", "replace_qualified"]


class _DescriptionReplaceEbookQualification(_RichQualificationBase):
    automatic_available: Literal[False]
    disposition: Literal["not_qualified"]
    field: Literal["description_fill"]
    option: Literal["replace_safe_plain_text"]


class _AdultEbookQualification(_RichQualificationBase):
    automatic_available: Literal[False]
    disposition: Literal["not_qualified"]
    field: Literal["explicit"]
    option: Literal["adult_product"]


_RichQualification: TypeAlias = (
    _SubtitleFillQualification
    | _SubtitleSplitQualification
    | _SeriesQualification
    | _GenresQualification
    | _TagsOffQualification
    | _TagsQualification
    | _DescriptionQualification
    | _GoogleDescriptionQualification
    | _IsbnQualification
    | _AsinQualification
    | _ExplicitQualification
    | _CoverQualification
    | _TitleEbookQualification
    | _DateEbookQualification
    | _LanguageEbookQualification
    | _ContributorEbookQualification
    | _PublisherEbookQualification
    | _ImprintEbookQualification
    | _SeriesEditEbookQualification
    | _DescriptionReplaceEbookQualification
    | _AdultEbookQualification
)
_RICH_QUALIFICATION_ADAPTER: TypeAdapter[_RichQualification] = TypeAdapter(
    _RichQualification
)


class _AudiobookQualification(_ClosedModel):
    """One audiobook decision tranche and whether a record qualified it.

    `field` and `option` are the owner's existing policy category and option,
    so a routing surface can read this exactly as it reads the rich records;
    `identity` names the audiobook shape the record qualified and never
    speaks for an ebook. Availability and the digest move together when unit
    C publishes a record, so the shape is closed but neither is a `Literal`.
    """

    automatic_available: StrictBool
    destination: Literal[
        "title",
        "subtitle",
        "authors",
        "narrators",
        "series",
        "genres",
        "tags",
        "description",
        "publishedDate",
        "publisher",
        "language",
        "asin",
        "cover",
        "isbn",
        "explicit",
    ]
    field: Literal[
        "title_layout",
        "subtitle",
        "contributor_names",
        "series",
        "genres",
        "tags",
        "description_fill",
        "date_precision",
        "publisher_preference",
        "language_rendering",
        "asin",
        "cover_order",
        "isbn_form",
        "explicit",
    ]
    identity: StrictStr = Field(max_length=128, pattern=r"^[a-z_]+:[a-z0-9_]+:[a-z_]+$")
    option: Literal[
        "preserve",
        "title_and_subtitle",
        "fill_empty",
        "corroborated_split",
        "canonical",
        "primary_narrative",
        "source_order",
        "all_qualified",
        "add_qualified",
        "replace_qualified",
        "add",
        "replace",
        "safe_plain_text",
        "replace_safe_plain_text",
        "year",
        "full_date",
        "publisher",
        "imprint",
        "display_name",
        "preserve_exact",
        "fixed_source_order",
        "replace_descriptive",
        "prefer_isbn13",
        "adult_product",
    ]
    operation: Literal[
        "fill",
        "preserve",
        "normalize",
        "add",
        "replace",
        "replace_invalid",
        "replace_recording",
    ]
    record_sha256: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


_AUDIOBOOK_QUALIFICATION_ADAPTER: TypeAdapter[_AudiobookQualification] = TypeAdapter(
    _AudiobookQualification
)


class _PolicyProfileResponse(_ClosedModel):
    audiobook_qualification: list[_AudiobookQualification]
    policy_id: str
    profile: _PolicyProfile
    rich_qualification: list[_RichQualification]
    schema_version: MetadataPolicyNotebookSchemaVersion = (
        METADATA_POLICY_NOTEBOOK_SCHEMA
    )


class _RichFieldPreviewResponse(_ClosedModel):
    current_value: object
    desired_value: object | None
    field: str
    narrowed_for_target: bool
    option: str
    outcome: str
    qualified_value: object | None
    reason: str | None
    target_state: str


class _RichCasePreviewResponse(_ClosedModel):
    fields: list[_RichFieldPreviewResponse]
    proposal_set_id: str
    report_id: str
    resolved_policy_id: str
    work_label: str = Field(max_length=512)


class _PolicyFieldSideResponse(_RichFieldPreviewResponse):
    # The review case's sentence for `reason`, so the preview words a refusal
    # the same way (#1819); null when the reason has none.
    refusal: str | None


class _PolicyFieldComparisonResponse(_ClosedModel):
    active: _PolicyFieldSideResponse
    draft: _PolicyFieldSideResponse
    active_destination: Literal["ask", "automatic", "ignore", "unsupported"]
    draft_destination: Literal["ask", "automatic", "ignore", "unsupported"]
    changed: bool
    destination: str


class _PolicyCaseComparisonResponse(_ClosedModel):
    media_kind: Literal["ebook", "audiobook"]
    fields: list[_PolicyFieldComparisonResponse]


class _PolicyImpactResponse(_ClosedModel):
    affected_categories: list[str]
    cases: list[_RichCasePreviewResponse]
    comparisons: list[_PolicyCaseComparisonResponse]
    cases_total: int
    cases_truncated: bool
    current_unapplied_count: int
    library: str
    resolved_policy_id: str


class _PolicyPreviewResponse(_ClosedModel):
    active_generation: StrictInt = Field(ge=1)
    active_policy_id: str
    libraries: list[_PolicyImpactResponse]
    policy_id: str
    rich_qualification: list[_RichQualification]
    schema_version: Literal["metadata-policy-preview-v1"] = "metadata-policy-preview-v1"


class _PolicyActivationRequest(_ClosedModel):
    expected_active_generation: StrictInt = Field(ge=1)
    policy_id: StrictStr = Field(pattern=r"^policy_[0-9a-f]{64}$")
    expected_active_policy_id: StrictStr = Field(pattern=r"^policy_[0-9a-f]{64}$")


class _PolicyTransitionResponse(_ClosedModel):
    transition_id: str
    from_policy_id: str
    to_policy_id: str
    generation: int
    state: str
    completed: int
    total: int
    failed: int
    acknowledged: bool
    origin: str
    items_present: bool
    schema_version: MetadataPolicyTransitionSchemaVersion = (
        METADATA_POLICY_TRANSITION_SCHEMA
    )


class _PolicyActivationResponse(_ClosedModel):
    policy_id: str
    transition: _PolicyTransitionResponse | None
    schema_version: MetadataPolicyActivationSchemaVersion = (
        METADATA_POLICY_ACTIVATION_SCHEMA
    )


class _PreviewPostureResponse(_ClosedModel):
    authority: Literal["none", "decision_only"]
    can_leave_preview: Literal[False]
    posture: Literal["review", "preview", "automatic"]
    schema_version: Literal["preview-posture-v1"]


class _AutomaticSafetyResponse(_ClosedModel):
    paused: bool
    global_suspension: str | None
    category_suspensions: dict[str, str]


class _OperationalResponse(_ClosedModel):
    incidents: list["_OperationalIncident"]
    readiness: str
    schema_version: str
    summary: dict[str, object]
    timings: list[dict[str, object]]


class _OperationalIncident(_ClosedModel):
    settlement_code: Literal["persistence"] | None = None
    attempt: int | None = Field(default=None, ge=0, le=3)
    category: StrictStr | None = Field(default=None, min_length=1, max_length=512)
    cause: StrictStr = Field(min_length=1, max_length=64)
    code: (
        Literal[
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
        ]
        | None
    ) = None
    connection: StrictStr | None = Field(default=None, min_length=1, max_length=512)
    count: int = Field(ge=1, le=10_000)
    diagnostic_reference: StrictStr | None = Field(
        default=None, max_length=21, pattern=r"^prep-[0-9a-f]{16}$"
    )
    field: StrictStr | None = Field(default=None, min_length=1, max_length=512)
    incident_id: StrictStr = Field(min_length=1, max_length=96)
    kind: StrictStr
    library: StrictStr | None = Field(default=None, min_length=1, max_length=512)
    scope: StrictStr
    stage: (
        Literal[
            "discovery", "extraction", "provider", "proposal", "admission", "projection"
        ]
        | None
    ) = None
    work_id: StrictStr | None = Field(default=None, min_length=1, max_length=512)


class _SupportPreviewResponse(_ClosedModel):
    bytes: int
    excluded: list[str]
    payload: dict[str, object]
    schema_version: str


class _PreviewLeaveImpact(_ClosedModel):
    affected_categories: list[str]
    current_unapplied_count: int
    library: str


class _PreviewLeaveResponse(_ClosedModel):
    authority: Literal["none"]
    can_confirm: Literal[False]
    confirmation_required: Literal[True]
    libraries: list[_PreviewLeaveImpact]
    posture: Literal["review", "preview", "automatic"]
    requested_posture: Literal["qualified_decision_only_unavailable"]
    schema_version: Literal["preview-posture-leave-preview-v1"]


class _PreviewFieldOutcomeResponse(_ClosedModel):
    action_id: str
    candidate_id: str | None
    citation_ids: list[str]
    combination_ids: list[str]
    destination: str
    disposition: Literal[
        "abstention",
        "candidate",
        "conflict",
        "ignore",
        "keep_current",
        "manual",
        "unsupported",
    ]
    outcome_id: str
    policy_category: str | None
    policy_destination: Literal["ask", "automatic", "ignore", "unsupported"]
    policy_option: str | None
    proposal_id: str
    qualification_candidate_id: str
    reason_code: str
    rule_id: str


class _PreviewOutcomeSetResponse(_StoredDocumentCopy):
    authority: Literal["none"]
    catalogue_sha256: str
    decision_policy_sha256: str
    decision_policy_version: str
    evaluated_at: int
    outcome_set_id: str
    outcomes: list[_PreviewFieldOutcomeResponse]
    policy_generation: int
    policy_profile_id: str
    posture: Literal["preview"]
    proposal_set_id: str
    report_id: str
    resolved_policy_id: str
    review_case_id: str
    source_decision_set_id: str
    target_fingerprint: str


class _PreviewSampleResponse(_ClosedModel):
    authority: Literal["none"]
    items: list[_PreviewOutcomeSetResponse]
    next_cursor: None
    # True when no listed result's work has a recorded automatic decision, so
    # Preview may say none was decided (#2612).
    none_decided: bool
    schema_version: PreviewOutcomeSampleSchemaVersion


class _PolicyTransitionFields(TypedDict):
    """The exact closed field set carried from one PolicyTransition."""

    transition_id: str
    from_policy_id: str
    to_policy_id: str
    generation: int
    state: str
    completed: int
    total: int
    failed: int
    acknowledged: bool
    origin: str
    items_present: bool


def _policy_transition_response(value: PolicyTransition) -> _PolicyTransitionResponse:
    return _PolicyTransitionResponse(
        **cast(
            "_PolicyTransitionFields",
            {
                "transition_id": value.transition_id,
                "from_policy_id": value.from_policy_id,
                "to_policy_id": value.to_policy_id,
                "generation": value.generation,
                "state": value.state,
                "completed": value.completed,
                "total": value.total,
                "failed": value.failed,
                "acknowledged": value.acknowledged,
                "origin": value.origin,
                "items_present": value.items_present,
            },
        )
    )


def _policy_application_http_error(
    error: MetadataPolicyApplicationError,
) -> HTTPException:
    code = str(error)
    status = (
        404
        if "not found" in code
        else 409
        if "stale" in code or "processing" in code
        else (422 if "invalid" in code or "unqualified" in code else 503)
    )
    return HTTPException(status, detail={"code": code.replace(" ", "_")})


def _preparation_http_error(
    error: RuntimeError | StopIteration, *, retry: bool = False
) -> HTTPException:
    """Preserve closed preparation controls; collapse unexpected failures."""
    code = getattr(error, "code", "")
    if code == "unavailable":
        return HTTPException(503, detail={"code": code})
    if code == "library":
        return HTTPException(404, detail={"code": code})
    if code in {"paused", "stale", "blocked"} or (retry and code == "retry"):
        return HTTPException(409, detail={"code": code})
    return HTTPException(503, detail={"code": "persistence"})


def _policy_problem(error: MetadataPolicyError) -> str:
    """Translate closed-domain failures without reflecting input values."""
    return {
        "policy option is unavailable": "policy_option_unavailable",
        "policy destination is unavailable": "policy_destination_unavailable",
        "explicit policy is unsupported": "policy_explicit_unsupported",
    }.get(str(error), "policy_validation")


# A safe method's body is never read by any route, so only these pass unread.
# Every other method, including one no route declares, is bounded.
_UNREAD_BODY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
DEFAULT_BODY_LIMIT_BYTES: Final = 2_048


class BodyLimitMiddleware:
    """Bound every unsafe request body before routing, parsing or sign-in.

    FastAPI reads and validates a route's body before its session dependency
    runs, so the bound has to sit in front of routing. The default applies to
    every path; ``path_limits`` and ``pattern_limits`` only raise it where a
    route's largest valid body needs more, so a new route is bounded without
    being listed.
    """

    def __init__(
        self,
        app: Callable[[Scope, Receive, Send], Awaitable[None]],
        path_limits: Mapping[str, int],
        pattern_limits: Sequence[tuple[re.Pattern[str], int]] = (),
        hsts: bool = True,
    ) -> None:
        self._hsts = hsts
        self._app = app
        self._path_limits = dict(path_limits)
        self._pattern_limits = tuple(pattern_limits)

    def limit_for(self, path: str) -> int:
        """The body ceiling for one request path, never above its route's need."""
        configured = self._path_limits.get(path)
        if configured is not None:
            return configured
        for pattern, maximum in self._pattern_limits:
            if pattern.fullmatch(path):
                return maximum
        return DEFAULT_BODY_LIMIT_BYTES

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") in _UNREAD_BODY_METHODS:
            await self._app(scope, receive, send)
            return
        maximum = self.limit_for(scope.get("path", ""))
        declared = next(
            (
                value
                for name, value in scope.get("headers", [])
                if name.lower() == b"content-length"
            ),
            None,
        )
        if declared is not None:
            try:
                if int(declared) > maximum:
                    await _oversized_body_response(
                        scope, receive, send, hsts=self._hsts
                    )
                    return
            except ValueError:
                await _oversized_body_response(scope, receive, send, hsts=self._hsts)
                return
        messages: list[Message] = []
        size = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] == "http.disconnect":
                await self._app(scope, _replay(messages, receive), send)
                return
            size += len(message.get("body", b""))
            if size > maximum:
                await _oversized_body_response(scope, receive, send, hsts=self._hsts)
                return
            if not message.get("more_body", False):
                break
        await self._app(scope, _replay(messages, receive), send)


def _replay(messages: list[Message], receive: Receive) -> Receive:
    """Hand the buffered body to the app, then the connection's own events.

    Falling through to the server's ``receive`` keeps a real disconnect a
    disconnect: answering one invented here would end a streamed response.
    """

    async def replay() -> Message:
        if messages:
            return messages.pop(0)
        return await receive()

    return replay


async def _oversized_body_response(
    scope: Scope, receive: Receive, send: Send, *, hsts: bool
) -> None:
    response = _error(413, "body_too_large")
    _set_security_headers(response, hsts=hsts)
    await response(scope, receive, send)


# Per-path request body ceilings. Every unsafe request is bounded at
# `DEFAULT_BODY_LIMIT_BYTES` unless its path is listed here with its largest
# valid body. `tests/architecture/test_request_body_limits.py` sends each route
# a body one byte over its ceiling without signing in.
_BODY_PATH_LIMITS = {
    "/api/v1/session/login": DEFAULT_BODY_LIMIT_BYTES,
    "/api/v1/settings": 262_144,
    "/api/v1/metadata-policy/activate": 16_384,
    "/api/v1/metadata-policy/drafts": 16_384,
    "/api/v1/metadata-policy/validate": 16_384,
    "/api/v1/metadata-policy/preview": 16_384,
    # A 256-character reason may expand sixfold under JSON escaping.
    "/api/v1/metadata-policy/automatic-safety/suspend": 4_096,
    # Up to 64 libraries, each naming the destinations it allows.
    "/api/v1/activity/consent": 65_536,
    "/api/v1/review-preparation/dismiss": DEFAULT_BODY_LIMIT_BYTES,
    "/api/v1/library/visit": DEFAULT_BODY_LIMIT_BYTES,
    "/api/v1/provider-recovery/retry": DEFAULT_BODY_LIMIT_BYTES,
    "/api/v1/reviewer-access/openrouter/refresh": DEFAULT_BODY_LIMIT_BYTES,
    # The write contract permits a 2,048-character key plus its
    # model, revision, and JSON framing.
    "/api/v1/reviewer-access/openrouter": 4_096,
    # The same key bound with a family name instead of a model.
    "/api/v1/reviewer-access/anthropic": 4_096,
    "/api/v1/reviewer-access/openai": 4_096,
    "/api/v1/reviewer-access/description-model/test": 4_096,
    "/api/v1/reviewer-access/taste-model/test": 4_096,
    "/api/v1/reviewer-access/judge-model/test": 4_096,
    "/api/v1/covers/taste/retry": DEFAULT_BODY_LIMIT_BYTES,
    "/api/v1/covers/taste/suggestions/retry": DEFAULT_BODY_LIMIT_BYTES,
    # A 400-code-point rule, even with every code point escaped as JSON
    # surrogate pairs, plus its version, number and framing (#1372 PR 2).
    "/api/v1/covers/taste/rules": 8_192,
    "/api/v1/reviewer-access/selection": DEFAULT_BODY_LIMIT_BYTES,
    "/api/v1/reviewer-spending/limit": DEFAULT_BODY_LIMIT_BYTES,
    "/api/v1/reviewer-spending/ask": DEFAULT_BODY_LIMIT_BYTES,
    # Three maximum passwords may each expand sixfold under JSON escaping.
    "/api/v1/session/password": 3 * 1_024 * 6 + 128,
    # A work's address, a title and four authors of 512 code points each,
    # with room for JSON escaping (#1477).
    "/api/v1/library/find/searches": 16_384,
    # A work's address and a link row id (#1477).
    "/api/v1/library/link/withdraw": 4_096,
    # One genre list change: a 512-code-point name, even with every code point
    # escaped as JSON surrogate pairs, and two genre ids (#1347).
    "/api/v1/library/genres/changes": 8_192,
    # One press of Apply: 200 works, each a connection, a 512-code-point
    # item id in UTF-8 and its case id, with the token, digest and framing
    # (#1347).
    "/api/v1/library/genres/apply": 524_288,
}
# A Find this book choice, a position and a scope, stays at the default.
_BODY_PATTERN_LIMITS = (
    (re.compile(r"/api/v1/review-cases/[^/]+/decisions"), 8_192),
    # An identifiers file (#1478): read whole, then refused past 1 MiB.
    (
        re.compile(
            r"/api/v1/libraries/[a-z][a-z0-9_-]{0,63}/[a-z][a-z0-9_-]{0,63}"
            r"/identifier-previews"
        ),
        1_048_576,
    ),
)


# The anonymous health paths: no origin check, one fixed word each.
_HEALTH_PATHS = frozenset({"/health/live", "/health/ready", "/health/owner"})


def _register_health_routes(app: FastAPI, application: ReviewApplication) -> None:
    """Liveness, readiness and the owner word (#2208, ADR-0114). The owner
    route reads the word a background refresh keeps; it never reads the
    database, and it says nothing more than the one word."""

    @app.get("/health/live", include_in_schema=False)
    def liveness() -> PlainTextResponse:
        return PlainTextResponse("ok\n")

    @app.get("/health/ready", include_in_schema=False)
    def readiness() -> PlainTextResponse:
        ready = application.ready()
        return PlainTextResponse(
            "ready\n" if ready else "draining\n", status_code=200 if ready else 503
        )

    @app.get("/health/owner", include_in_schema=False)
    def owner() -> PlainTextResponse:
        word = application.owner_word()
        return PlainTextResponse(word + "\n", status_code=200 if word == "ok" else 503)


def create_review_app(
    application: ReviewApplication,
    configuration: ReviewWebConfiguration,
) -> FastAPI:
    sessions = application
    origin = urlsplit(configuration.canonical_origin)
    assets = ReactAssetLoader()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        application.start()
        try:
            yield
        finally:
            application.stop()

    app = FastAPI(
        title="Mechanical Librarian Review API",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    session_cookie = APIKeyCookie(
        name=_COOKIE_NAME,
        scheme_name="OwnerSession",
        auto_error=False,
    )

    def authenticated_session_cookie(
        request: Request,
        ml_session: str | None = Security(session_cookie),
    ) -> str:
        _require_session(sessions, ml_session)
        assert ml_session is not None
        if (
            request.scope["path"].startswith("/api/v1/")
            and request.method not in {"GET", "HEAD", "OPTIONS"}
            and request.scope["path"] != "/api/v1/session/login"
        ):
            bundle = assets.load()
            if isinstance(bundle, ReactAssetRecovery):
                raise HTTPException(503, detail={"code": bundle.code})
            if request.headers.get("x-ml-build-identity") != bundle.build_identity:
                raise HTTPException(409, detail={"code": "browser_build_mismatch"})
        return ml_session

    def browser_csrf(session_token: str) -> str:
        try:
            return sessions.issue_browser_csrf(session_token)
        except ReviewWebError as error:
            status_code = {"unauthorized": 401, "persistence": 503}.get(error.code, 503)
            raise HTTPException(status_code, detail={"code": error.code}) from None

    app.add_middleware(
        BodyLimitMiddleware,
        hsts=origin.scheme == "https",
        path_limits=_BODY_PATH_LIMITS,
        pattern_limits=_BODY_PATTERN_LIMITS,
    )

    @app.middleware("http")
    async def trust_boundary(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        # Every path-based decision in this module reads the ASGI scope, never
        # `request.url.path`: the latter is rebuilt from the `Host` header, so a
        # header carrying a path and a `#` terminator reads as `/health/live` on
        # a request the router sent to a mutating API route
        # (GHSA-86qp-5c8j-p5mr). Routing itself dispatches on the scope path.
        if request.scope["path"] not in _HEALTH_PATHS:
            if not _request_matches_origin(
                request,
                configuration.canonical_origin,
                configuration.trusted_proxy_ips,
                require_forwarding=origin.scheme == "https"
                and configuration.tls_certificate_file is None,
            ):
                return _secured_error(
                    400, "invalid_origin", hsts=origin.scheme == "https"
                )
            if (
                request.method not in {"GET", "HEAD", "OPTIONS"}
                and request.headers.get("origin") != configuration.canonical_origin
            ):
                return _secured_error(403, "origin", hsts=origin.scheme == "https")
        # This hint changes scheduling only. Route authentication and CSRF still
        # run before application admission; mutations always remain foreground.
        authenticated = [False]
        marker = _OWNER_SESSION_AUTHENTICATED.set(authenticated)
        try:
            with application.classify_request(
                "background"
                if request.method == "GET"
                and request.scope["path"].startswith("/api/v1/")
                and request.headers.get("x-ml-work-class") == "background"
                else "foreground"
            ):
                response = await call_next(request)
        finally:
            _OWNER_SESSION_AUTHENTICATED.reset(marker)
        _withhold_aborted_end(request.scope, response)
        if await _answers_an_owner_session(request, response, authenticated[0]):
            bundle = assets.load()
            if isinstance(bundle, ReactAssetBundle):
                response.headers["x-ml-build-identity"] = bundle.build_identity
        _set_security_headers(response, hsts=origin.scheme == "https")
        return response

    async def _answers_an_owner_session(
        request: Request, response: Response, authenticated: bool
    ) -> bool:
        """Disclose the build identity only to a request with a valid session.

        A handled route has authenticated through `_require_session` by the
        time it answers anything but a 401. No route answers an unmatched path's
        404, so only there is the cookie read here: one session lookup, no
        write. A body-limit 413 answers before routing and stays unmarked.
        """
        path = request.scope["path"]
        if (
            not path.startswith("/api/v1/")
            or path == "/api/v1/session/login"
            or response.status_code == 401
        ):
            return False
        if authenticated:
            return True
        token = request.cookies.get(_COOKIE_NAME)
        if response.status_code != 404 or "endpoint" in request.scope or not token:
            return False
        try:
            await run_in_threadpool(application.authenticate, token)
        except ReviewWebError:
            return False
        return True

    _register_health_routes(app, application)
    _register_routes(
        app,
        application,
        configuration,
        session_cookie,
        authenticated_session_cookie,
        browser_csrf,
        assets,
    )

    # FastAPI refuses a body it cannot read with Starlette's own exception, which
    # the class alone does not catch, so the status is named too (#2580). An
    # unmatched path's 404 and 405 keep Starlette's answer.
    @app.exception_handler(400)
    @app.exception_handler(HTTPException)
    async def http_error(_: Request, error: HTTPException) -> JSONResponse:
        detail: object = error.detail
        code = detail.get("code") if type(detail) is dict else "request"
        managed_by_file: Literal["/data/config.json"] | None = (
            "/data/config.json"
            if type(detail) is dict
            and detail.get("managed_by_file") == "/data/config.json"
            else None
        )
        reason = detail.get("reason") if type(detail) is dict else None
        return _error(
            error.status_code,
            str(code),
            managed_by_file,
            reason if code == "offer_changed" and type(reason) is str else None,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        if request.scope["path"].startswith("/api/v1/metadata-policy/"):
            if any(
                item.get("loc") == ("header", "x-csrf-token") for item in error.errors()
            ):
                return _error(403, "csrf")
            return _error(422, "policy_validation")
        if request.scope["path"].startswith("/api/v1/reviewer-spending/"):
            if any(
                item.get("loc") == ("header", "x-csrf-token") for item in error.errors()
            ):
                return _error(403, "csrf")
            return _error(422, "spending_invalid")
        return _error(422, "invalid")

    _document_boundary_answers(app)
    _document_build_identity_header(app)
    return app


_UNSAFE_METHODS = ("post", "put", "patch", "delete")


def _documented_error(description: str) -> dict[str, object]:
    schema = {"$ref": "#/components/schemas/_ErrorResponse"}
    return {
        "content": {"application/json": {"schema": schema}},
        "description": description,
    }


def _document_boundary_answers(app: FastAPI) -> None:
    """Publish what the trust boundary can answer on every operation (#2580).

    The boundary answers before routing, so a route's own table does not list
    it: 400 for a request that does not name this workspace's address, or for a
    body that cannot be read, and 413 for a body over its bound.
    """
    generate = app.openapi

    def openapi() -> dict[str, object]:
        schema = generate()
        paths = cast("dict[str, dict[str, Any]]", schema.get("paths", {}))
        for path, operations in paths.items():
            if not path.startswith("/api/v1/"):
                continue
            for method, operation in operations.items():
                answers = [(400, "Bad Request")]
                if method in _UNSAFE_METHODS:
                    answers.append((413, "Content Too Large"))
                for status, description in answers:
                    operation["responses"].setdefault(
                        str(status), _documented_error(description)
                    )
        return schema

    app.openapi = openapi  # type: ignore[method-assign]


def _document_build_identity_header(app: FastAPI) -> None:
    """Expose the runtime build gate on every authenticated unsafe operation."""
    generate = app.openapi

    def openapi() -> dict[str, object]:
        schema = generate()
        paths = schema.get("paths")
        if not isinstance(paths, dict):
            return schema
        for path, path_item in paths.items():
            if (
                not isinstance(path, str)
                or not path.startswith("/api/v1/")
                or path == "/api/v1/session/login"
                or not isinstance(path_item, dict)
            ):
                continue
            for method in _UNSAFE_METHODS:
                operation = path_item.get(method)
                if not isinstance(operation, dict):
                    continue
                parameters = operation.setdefault("parameters", [])
                if isinstance(parameters, list) and not any(
                    isinstance(parameter, dict)
                    and parameter.get("name") == "x-ml-build-identity"
                    for parameter in parameters
                ):
                    parameters.append(
                        {
                            "description": (
                                "Exact identity of the installed authenticated "
                                "browser build."
                            ),
                            "in": "header",
                            "name": "x-ml-build-identity",
                            "required": True,
                            "schema": {
                                "pattern": "^[0-9a-f]{64}$",
                                "type": "string",
                            },
                        }
                    )
                responses = operation.setdefault("responses", {})
                if isinstance(responses, dict):
                    responses.setdefault(
                        "409", _documented_error("Browser build mismatch")
                    )
        return schema

    app.openapi = openapi  # type: ignore[method-assign]


def _register_routes(
    app: FastAPI,
    application: ReviewApplication,
    configuration: ReviewWebConfiguration,
    session_cookie: APIKeyCookie,
    authenticated_session_cookie: _SessionDependency,
    browser_csrf: Callable[[str], str],
    assets: ReactAssetLoader,
) -> None:
    """Register every API and page route, in the order they always were."""
    _register_operations_routes(app, application, authenticated_session_cookie)
    _register_session_routes(
        app, application, configuration, authenticated_session_cookie
    )
    _register_settings_routes(app, application, authenticated_session_cookie)
    _register_reviewer_access_routes(app, application, authenticated_session_cookie)
    _register_policy_routes(app, application, authenticated_session_cookie)
    _register_write_plan_route(app, application, authenticated_session_cookie)
    _register_case_and_effect_routes(
        app, application, session_cookie, authenticated_session_cookie
    )
    _register_field_effect_routes(app, application, authenticated_session_cookie)
    _register_browse_and_preparation_routes(
        app, application, session_cookie, authenticated_session_cookie
    )
    _register_name_routes(app, application, session_cookie)
    _register_genre_routes(
        app, application, session_cookie, authenticated_session_cookie
    )
    file_census.register_routes(
        app, application, session_cookie, _require_session, _ErrorResponse
    )
    find_this_book.register_routes(
        app, application, session_cookie, authenticated_session_cookie, _require_session
    )
    identifier_import.register_routes(
        app, application, session_cookie, authenticated_session_cookie, _require_session
    )
    _register_upgrade_notice_routes(
        app, application, session_cookie, authenticated_session_cookie
    )
    _register_restore_point_routes(
        app, application, session_cookie, authenticated_session_cookie
    )
    _register_taste_routes(
        app, application, session_cookie, authenticated_session_cookie
    )
    _register_cover_routes(app, application, session_cookie)
    _register_live_update_route(app, application, configuration, session_cookie)
    _register_html_routes(app, application, session_cookie, browser_csrf, assets)


def _register_settings_routes(
    app: FastAPI,
    application: ReviewApplication,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    @app.get(
        "/api/v1/appearance",
        response_model=_AppearanceResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def appearance(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _AppearanceResponse:
        _require_session(application, ml_session)
        if not application.settings_available:
            raise HTTPException(503, detail={"code": "settings_unavailable"})
        try:
            document = application.owner_settings_document()
        except ReviewApplicationError:
            raise HTTPException(503, detail={"code": "settings_unavailable"}) from None
        return _AppearanceResponse(reduced_motion=document.reduced_motion)

    @app.get(
        "/api/v1/settings",
        response_model=_SettingsViewCopy,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def settings(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> dict[str, object]:
        _require_session(application, ml_session)
        if not application.settings_available:
            raise HTTPException(503, detail={"code": "settings_unavailable"})
        try:
            return _settings_response(application.owner_settings())
        except ReviewApplicationError:
            raise HTTPException(503, detail={"code": "settings_unavailable"}) from None

    @app.patch(
        "/api/v1/settings",
        response_model=_SettingsViewCopy,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def write_settings(
        request: _SettingsWriteRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> dict[str, object]:
        _require_session(application, ml_session, x_csrf_token)
        if not application.settings_available:
            raise HTTPException(503, detail={"code": "settings_unavailable"})
        try:
            value = application.write_owner_settings(
                _stored_settings(request.document),
                request.expected_revision,
                tuple(request.secrets),
            )
        except ReviewApplicationError as error:
            raise _settings_write_error(error) from None
        return _settings_response(value)

    @app.post(
        "/api/v1/provider-recovery/retry",
        response_model=_SettingsViewCopy,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def retry_provider_recovery(
        request: _ProviderRecoveryRetryRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> dict[str, object]:
        _require_session(application, ml_session, x_csrf_token)
        if not application.settings_available:
            raise HTTPException(503, detail={"code": "settings_unavailable"})
        try:
            value = application.retry_provider_recovery(request.expected_generation)
        except ReviewApplicationError as error:
            raise _settings_write_error(error) from None
        return _settings_response(value)


def _settings_write_error(error: ReviewApplicationError) -> HTTPException:
    """One closed refusal table for every owner write that composes Settings."""
    status = (
        409
        if error.code
        in {"settings_stale", "settings_locked", "provider_recovery_stale"}
        else (422 if error.code == "settings_invalid" else 503)
    )
    detail = {
        "code": (
            "settings_managed_by_file"
            if error.code == "settings_locked"
            else error.code
        )
    }
    if error.code == "settings_locked":
        detail["managed_by_file"] = "/data/config.json"
    return HTTPException(status, detail=detail)


def reviewer_failure_response(error: Exception) -> tuple[int, str]:
    """Translate reviewer failures through one closed HTTP vocabulary."""
    if isinstance(error, ReviewerAccessRepositoryError):
        return (
            (409, "reviewer_access_stale")
            if str(error).endswith("stale")
            else (503, "reviewer_access_unavailable")
        )
    if isinstance(error, ReviewApplicationError):
        # The served application refused admission before the reviewer
        # command ran (shutdown or a fail-closed dispatcher).
        return 503, "reviewer_access_unavailable"
    if isinstance(error, ReviewerAccessApplicationError):
        if error.code == "access_changed":
            return 409, "reviewer_access_stale"
        if error.code in {"unreachable", "timed_out"}:
            return 503, error.code
        return 422, error.code
    return 422, "reviewer_access_invalid"


_REVIEWER_FAILURES = (
    ReviewerAccessRepositoryError,
    ReviewerAccessApplicationError,
    ReviewApplicationError,
)


def _register_reviewer_access_routes(
    app: FastAPI,
    application: ReviewApplication,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    def authority() -> ReviewerAccessOperations:
        value = application.reviewer_access
        if value is None:
            raise HTTPException(503, detail={"code": "reviewer_access_unavailable"})
        return value

    def problem(error: Exception) -> HTTPException:
        status, code = reviewer_failure_response(error)
        return HTTPException(status, detail={"code": code})

    @app.get(
        "/api/v1/reviewer-access",
        response_model=ReviewerAccessView,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def reviewer_access(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> ReviewerAccessView:
        _require_session(application, ml_session)
        try:
            return authority().read()
        except _REVIEWER_FAILURES as error:
            raise problem(error) from None

    @app.post(
        "/api/v1/reviewer-access/openrouter/refresh",
        response_model=ReviewerAccessView,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def refresh_openrouter(
        task: Literal["cover_observation", "description_rewrite"] = "cover_observation",
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> ReviewerAccessView:
        _require_session(application, ml_session, x_csrf_token)
        try:
            return authority().refresh_openrouter(task)
        except _REVIEWER_FAILURES as error:
            raise problem(error) from None

    @app.post(
        "/api/v1/reviewer-access/description-model/test",
        response_model=TestedDescriptionModel,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def test_description_model(
        request: _OpenRouterModelRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> TestedDescriptionModel:
        _require_session(application, ml_session, x_csrf_token)
        try:
            return authority().test_description_model(
                request.api_key.get_secret_value(), request.model
            )
        except (ValueError, *_REVIEWER_FAILURES) as error:
            raise problem(error) from None

    @app.put(
        "/api/v1/reviewer-access/openrouter",
        response_model=ReviewerAccessView,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def write_openrouter(
        request: _OpenRouterWriteRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> ReviewerAccessView:
        _require_session(application, ml_session, x_csrf_token)
        try:
            view = authority().configure_openrouter(
                expected_revision=request.expected_revision,
                api_key=request.api_key.get_secret_value(),
                model=request.model,
                task=request.task,
            )
        except _REVIEWER_FAILURES as error:
            # No plain `ValueError` here: the only refusal raises before the
            # commit as a typed failure, so anything else may follow the saved
            # key and must be an uncertain 500, never a refusal.
            raise problem(error) from None
        answered(request.spending)
        return view

    @app.delete(
        "/api/v1/reviewer-access/openrouter",
        response_model=ReviewerAccessView,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def clear_openrouter(
        request: _ReviewerRevisionRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> ReviewerAccessView:
        _require_session(application, ml_session, x_csrf_token)
        try:
            return authority().clear_openrouter(
                expected_revision=request.expected_revision
            )
        except _REVIEWER_FAILURES as error:
            raise problem(error) from None

    def answered(answer: Literal["ask", "without"] | None) -> None:
        """Keep the owner's answer to a save's estimate once the save has
        queued its work; the save stands if this fails (ADR-0120 S8)."""
        if answer is None:
            return
        try:
            authority().answer_spending(answer)
        except _REVIEWER_FAILURES:
            return
        application.updates.publish("preparation")

    def spending() -> ReviewerAccessOperations:
        value = application.reviewer_access
        if value is None:
            raise HTTPException(503, detail={"code": "spending_unavailable"})
        return value

    def spending_problem(error: Exception) -> HTTPException:
        if isinstance(error, ReviewerAccessRepositoryError):
            message = str(error)
            code = (
                "spending_stale"
                if message.endswith("stale")
                else "spending_invalid"
                if message.endswith("invalid")
                else "spending_unavailable"
            )
        else:
            code = "spending_unavailable"
        return HTTPException(
            {"spending_stale": 409, "spending_invalid": 422}.get(code, 503),
            detail={"code": code},
        )

    @app.get(
        "/api/v1/reviewer-spending",
        response_model=ReviewerSpendingView,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def reviewer_spending(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> ReviewerSpendingView:
        """The month's reviewer figures and its limit (ADR-0120)."""
        _require_session(application, ml_session)
        try:
            return spending().spending()
        except _REVIEWER_FAILURES as error:
            raise spending_problem(error) from None

    @app.put(
        "/api/v1/reviewer-spending/limit",
        response_model=ReviewerSpendingView,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def write_spending_limit(
        request: _SpendingLimitRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> ReviewerSpendingView:
        """Set, change or remove the monthly limit (ADR-0120)."""
        _require_session(application, ml_session, x_csrf_token)
        try:
            view = spending().set_monthly_limit(
                request.limit, request.expected_revision
            )
        except _REVIEWER_FAILURES as error:
            raise spending_problem(error) from None
        application.updates.publish("preparation")
        return view

    @app.post(
        "/api/v1/reviewer-spending/ask",
        response_model=ReviewerSpendingView,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def ask_until_the_limit(
        request: _SpendingAskRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> ReviewerSpendingView:
        """The press: ask the waiting questions until the limit (ADR-0120)."""
        _require_session(application, ml_session, x_csrf_token)
        try:
            view = spending().ask_until_the_limit(request.expected_revision)
        except _REVIEWER_FAILURES as error:
            raise spending_problem(error) from None
        application.updates.publish("preparation")
        return view

    @app.get(
        "/api/v1/reviewer-access/labs",
        response_model=ReviewerLabAccessView,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def reviewer_lab_access(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> ReviewerLabAccessView:
        _require_session(application, ml_session)
        try:
            return authority().read_labs()
        except _REVIEWER_FAILURES as error:
            raise problem(error) from None

    def write_lab(
        engine: LabEngine,
        request: _AnthropicWriteRequest | _OpenAIWriteRequest,
        ml_session: str,
        x_csrf_token: str,
    ) -> ReviewerLabAccessView:
        _require_session(application, ml_session, x_csrf_token)
        try:
            view = authority().configure_lab(
                engine,
                request.expected_revision,
                request.api_key.get_secret_value(),
                request.family,
                request.task,
            )
        except _REVIEWER_FAILURES as error:
            # As OpenRouter's write: anything untyped may follow the saved key.
            raise problem(error) from None
        answered(request.spending)
        return view

    def clear_lab(
        engine: LabEngine,
        request: _ReviewerRevisionRequest,
        ml_session: str,
        x_csrf_token: str,
    ) -> ReviewerLabAccessView:
        _require_session(application, ml_session, x_csrf_token)
        try:
            return authority().clear_lab(engine, request.expected_revision)
        except _REVIEWER_FAILURES as error:
            raise problem(error) from None

    lab_responses: dict[int | str, dict[str, Any]] = {
        status: {"model": _ErrorResponse} for status in (401, 403, 409, 413, 422, 503)
    }

    @app.put(
        "/api/v1/reviewer-access/anthropic",
        response_model=ReviewerLabAccessView,
        responses=lab_responses,
    )
    def write_anthropic(
        request: _AnthropicWriteRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> ReviewerLabAccessView:
        return write_lab("anthropic", request, ml_session, x_csrf_token)

    @app.delete(
        "/api/v1/reviewer-access/anthropic",
        response_model=ReviewerLabAccessView,
        responses=lab_responses,
    )
    def clear_anthropic(
        request: _ReviewerRevisionRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> ReviewerLabAccessView:
        return clear_lab("anthropic", request, ml_session, x_csrf_token)

    @app.put(
        "/api/v1/reviewer-access/openai",
        response_model=ReviewerLabAccessView,
        responses=lab_responses,
    )
    def write_openai(
        request: _OpenAIWriteRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> ReviewerLabAccessView:
        return write_lab("openai", request, ml_session, x_csrf_token)

    @app.delete(
        "/api/v1/reviewer-access/openai",
        response_model=ReviewerLabAccessView,
        responses=lab_responses,
    )
    def clear_openai(
        request: _ReviewerRevisionRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> ReviewerLabAccessView:
        return clear_lab("openai", request, ml_session, x_csrf_token)

    @app.put(
        "/api/v1/reviewer-access/selection",
        response_model=ReviewerAccessView,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def select_reviewer(
        request: _ReviewerSelectionRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> ReviewerAccessView:
        _require_session(application, ml_session, x_csrf_token)
        try:
            view = authority().select_none(
                expected_revision=request.expected_revision, task=request.task
            )
        except _REVIEWER_FAILURES as error:
            raise problem(error) from None
        answered(request.spending)
        return view


def _register_operations_routes(
    app: FastAPI,
    application: ReviewApplication,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    @app.get(
        "/api/v1/operations/status",
        response_model=_OperationalResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def operations_status(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _OperationalResponse:
        _require_session(application, ml_session)
        if not application.operations_available:
            raise HTTPException(503, detail={"code": "operations_unavailable"})
        try:
            return _OperationalResponse.model_validate(application.operations_status())
        except (OperationsError, FieldEffectError):
            raise HTTPException(
                503, detail={"code": "operations_unavailable"}
            ) from None

    @app.get(
        "/api/v1/operations/support/preview",
        response_model=_SupportPreviewResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def support_preview(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _SupportPreviewResponse:
        _require_session(application, ml_session)
        try:
            if not application.operations_available:
                raise OperationsError("support_unavailable")
            return _SupportPreviewResponse.model_validate(application.support_preview())
        except (OperationsError, FieldEffectError):
            raise HTTPException(503, detail={"code": "support_unavailable"}) from None

    @app.post(
        "/api/v1/operations/support/export",
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 422, 503)
        },
    )
    def support_export(
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        _require_session(application, ml_session, x_csrf_token)
        try:
            if not application.operations_available:
                raise OperationsError("support_unavailable")
            return Response(
                application.support_export(),
                media_type="application/json",
                headers={
                    "Content-Disposition": "attachment; filename=mechanical-librarian-support.json"
                },
            )
        except (OperationsError, FieldEffectError):
            raise HTTPException(503, detail={"code": "support_unavailable"}) from None


def _register_session_routes(
    app: FastAPI,
    application: ReviewApplication,
    configuration: ReviewWebConfiguration,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    sessions = application

    @app.post(
        "/api/v1/session/login",
        response_model=_SessionResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (400, 401, 403, 413, 422, 429, 503)
        },
    )
    def login(
        payload: _LoginRequest, request: Request, response: Response
    ) -> _SessionResponse:
        try:
            tokens = sessions.login(
                payload.password,
                client_identity(request, configuration.trusted_proxy_ips),
            )
        except ReviewWebError as error:
            status_code = {
                "invalid_credentials": 401,
                "persistence": 503,
                "throttled": 429,
                "throttled_all": 429,
            }.get(error.code, 500)
            raise HTTPException(status_code, detail={"code": error.code}) from None
        # Lax, so a link opened from another site arrives signed in (#2109).
        # No forgery defence relies on SameSite: every unsafe request needs
        # the exact Origin, and every signed-in one the session's CSRF token.
        response.set_cookie(
            _COOKIE_NAME,
            tokens.session_token,
            httponly=True,
            secure=configuration.canonical_origin.startswith("https://"),
            samesite="lax",
            max_age=configuration.session_lifetime_seconds,
            path="/",
        )
        return _SessionResponse(
            actor="owner",
            csrf_token=tokens.csrf_token,
            expires_at=tokens.expires_at,
            schema_version=REVIEW_SESSION_SCHEMA,
        )

    @app.post(
        "/api/v1/session/logout",
        status_code=204,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 403, 422, 503)
        },
    )
    def logout(
        response: Response,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        try:
            sessions.logout(ml_session, x_csrf_token)
        except ReviewWebError as error:
            status = {
                "csrf": 403,
                "persistence": 503,
                "unauthorized": 401,
            }.get(error.code, 503)
            raise HTTPException(status, detail={"code": error.code}) from None
        response.delete_cookie(
            _COOKIE_NAME,
            path="/",
            secure=configuration.canonical_origin.startswith("https://"),
            httponly=True,
            samesite="lax",
        )
        response.status_code = 204
        return response

    @app.post(
        "/api/v1/session/logout-others",
        status_code=204,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 403, 422, 503)
        },
    )
    def logout_others(
        response: Response,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        # As in logout, the CSRF token is checked inside the store's one
        # transaction. This browser's cookie and CSRF token stay as they are.
        try:
            sessions.logout_others(ml_session, x_csrf_token)
        except ReviewWebError as error:
            status = {
                "csrf": 403,
                "persistence": 503,
                "unauthorized": 401,
            }.get(error.code, 503)
            raise HTTPException(status, detail={"code": error.code}) from None
        response.status_code = 204
        return response

    @app.post(
        "/api/v1/session/password",
        status_code=204,
        responses={
            status: {"model": _ErrorResponse}
            for status in (400, 401, 403, 409, 413, 422, 429, 503)
        },
    )
    def change_password(
        payload: _PasswordChangeRequest,
        request: Request,
        response: Response,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            tokens = sessions.change_owner_password(
                ml_session,
                x_csrf_token,
                payload.current_password,
                payload.new_password,
                payload.confirmation,
                client_identity(request, configuration.trusted_proxy_ips),
            )
        except ReviewWebError as error:
            if error.code == "settings_managed_by_file":
                raise HTTPException(
                    409,
                    detail={"code": error.code, "managed_by_file": "/data/config.json"},
                ) from None
            status = {
                "csrf": 403,
                "current_password_invalid": 403,
                "invalid_password": 422,
                "persistence": 503,
                "throttled": 429,
                "throttled_all": 429,
                "unauthorized": 401,
            }.get(error.code, 500)
            raise HTTPException(status, detail={"code": error.code}) from None
        response.set_cookie(
            _COOKIE_NAME,
            tokens.session_token,
            httponly=True,
            secure=configuration.canonical_origin.startswith("https://"),
            samesite="lax",
            max_age=configuration.session_lifetime_seconds,
            path="/",
        )
        response.status_code = 204
        return response


def _refuse_other_site(request: Request) -> None:
    """Refuse a safe request that a browser marks as started by another site.

    The session cookie is Lax (#2109), so a top-level navigation from another
    site arrives signed in. A GET that does more than read a page, such as
    starting a download or holding a stream, answers 403 origin when its
    `Sec-Fetch-Site` is present and not `same-origin`. Browsers send that
    header only to https and loopback addresses.
    """
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site is not None and fetch_site != "same-origin":
        raise HTTPException(403, detail={"code": "origin"})


def _accepts_event_stream(request: Request) -> bool:
    """Whether the request names `text/event-stream`, as an EventSource does.

    A wildcard does not count: a navigation, an image or a script tag asks
    for `*/*` or its own type, never for an event stream by name.
    """
    for entry in request.headers.get("accept", "").split(","):
        media_type, _, parameters = entry.partition(";")
        if media_type.strip().lower() != "text/event-stream":
            continue
        quality = next(
            (
                value.strip()
                for name, _, value in (
                    part.partition("=") for part in parameters.split(";")
                )
                if name.strip().lower() == "q"
            ),
            "1",
        )
        try:
            if float(quality) > 0:
                return True
        except ValueError:
            continue
    return False


def _register_write_plan_route(
    app: FastAPI,
    application: ReviewApplication,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    @app.get(
        "/api/v1/activity/write-plan",
        responses={
            200: {
                "content": {
                    "text/csv": {"schema": {"type": "string"}},
                    "application/json": {},
                }
            },
            **{status: {"model": _ErrorResponse} for status in (401, 403, 422, 503)},
        },
    )
    def activity_write_plan(
        request: Request,
        format: Literal["csv", "json"] = Query(),
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> Response:
        """Send every prepared change as it is made; computed, never stored.

        A fault before the first byte answers with its status. After it, the
        connection ends without completing the body, so a short file is never
        received as a complete one.
        """
        _require_session(application, ml_session)
        # The workspace fetches this file from its own page; another site
        # could otherwise start the download and hold the export reader.
        _refuse_other_site(request)
        stream = None
        try:
            stream = application.activity_write_plan_file(format)
            first = stream.next_chunk() or b""
        except (
            GuardedApplicationError,
            FieldEffectError,
            ReviewApplicationError,
        ) as error:
            if stream is not None:
                stream.close()
            raise HTTPException(
                503, detail={"code": getattr(error, "code", "unavailable")}
            ) from None
        except BaseException:
            if stream is not None:
                stream.close()
            raise
        produced = stream

        async def body() -> AsyncIterator[bytes]:
            yield first
            while (chunk := await run_in_threadpool(produced.next_chunk)) is not None:
                yield chunk

        return _ReleasingStreamingResponse(
            _marking_aborted(request.scope, body()),
            produced.stop,
            media_type="text/csv; charset=utf-8"
            if format == "csv"
            else "application/json",
            headers={
                "Content-Disposition": "attachment; "
                f'filename="mechanical-librarian-write-plan.{format}"',
                "X-Accel-Buffering": "no",
            },
        )


def _register_policy_routes(
    app: FastAPI,
    application: ReviewApplication,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    sessions = application
    notebook = application.policy
    automatic_safety = application.automatic_safety

    @app.post(
        "/api/v1/metadata-policy/drafts",
        response_model=_PolicyDraftResponse,
        status_code=201,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 413, 422, 503)
        },
    )
    def create_metadata_policy_draft(
        payload: _PolicyDraftRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PolicyDraftResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            profile = application.create_policy_draft(
                payload.name, payload.options, payload.destinations
            )
            policy_id = profile.policy_id
        except MetadataPolicyError as error:
            raise HTTPException(422, detail={"code": _policy_problem(error)}) from None
        except MetadataPolicyApplicationError as error:
            if str(error) == "policy automatic unqualified":
                raise _policy_application_http_error(error) from None
            raise HTTPException(503, detail={"code": "persistence"}) from None
        except ReviewWebError:
            raise HTTPException(422, detail={"code": "policy_validation"}) from None
        except Exception:
            raise HTTPException(503, detail={"code": "persistence"}) from None
        return _PolicyDraftResponse(policy_id=policy_id)

    @app.get(
        "/api/v1/metadata-policy/state",
        response_model=_PolicyProfileResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def metadata_policy_state(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _PolicyProfileResponse:
        _require_session(sessions, ml_session)
        profile = notebook.active()
        return _PolicyProfileResponse(
            audiobook_qualification=[
                _AUDIOBOOK_QUALIFICATION_ADAPTER.validate_python(item)
                for item in notebook.audiobook_qualification(profile)
            ],
            policy_id=profile.policy_id,
            profile=_PolicyProfile.model_validate(profile.to_data()),
            rich_qualification=[
                _RICH_QUALIFICATION_ADAPTER.validate_python(item)
                for item in notebook.rich_qualification(profile)
            ],
        )

    @app.get(
        "/api/v1/metadata-policy/preview-mode",
        response_model=_PreviewPostureResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def preview_posture(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _PreviewPostureResponse:
        _require_session(sessions, ml_session)
        try:
            return _PreviewPostureResponse.model_validate(notebook.shadow_state())
        except MetadataPolicyApplicationError:
            raise HTTPException(503, detail={"code": "persistence"}) from None

    @app.post(
        "/api/v1/metadata-policy/preview-mode/enter",
        response_model=_PreviewPostureResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 409, 422, 503)
        },
    )
    def enter_preview_mode(
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PreviewPostureResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            return _PreviewPostureResponse.model_validate(
                notebook.enter_preview(application.now())
            )
        except MetadataPolicyApplicationError as error:
            if str(error) == "policy transition is processing":
                raise _policy_application_http_error(error) from None
            raise HTTPException(503, detail={"code": "persistence"}) from None

    @app.post(
        "/api/v1/metadata-policy/preview-mode/confirm-automatic",
        response_model=_PreviewPostureResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 422, 503)
        },
    )
    def confirm_automatic(
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PreviewPostureResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            return _PreviewPostureResponse.model_validate(
                notebook.confirm_automatic(application.now())
            )
        except MetadataPolicyApplicationError as error:
            if str(error) == "shadow posture is unavailable":
                # Automatic was activated; only the read-back failed, so the
                # outcome is uncertain rather than refused.
                raise HTTPException(503, detail={"code": "persistence"}) from None
            raise HTTPException(422, detail={"code": "automatic_unavailable"}) from None

    def _automatic_safety_response() -> _AutomaticSafetyResponse:
        state = automatic_safety.state()
        return _AutomaticSafetyResponse(
            paused=state.paused,
            global_suspension=state.global_suspension,
            category_suspensions=dict(state.category_suspensions),
        )

    def _committed_automatic_safety_response() -> _AutomaticSafetyResponse:
        # The command has committed, so a failed read-back is an uncertain
        # outcome, never the refusal the command's own handler reports.
        try:
            return _automatic_safety_response()
        except MetadataPolicyApplicationError:
            raise HTTPException(503, detail={"code": "persistence"}) from None
        except ReviewApplicationError as error:
            if error.code != "unavailable":
                raise
            raise HTTPException(503, detail={"code": "unavailable"}) from None

    @app.get(
        "/api/v1/metadata-policy/automatic-safety",
        response_model=_AutomaticSafetyResponse,
        responses={401: {"model": _ErrorResponse}},
    )
    def automatic_safety_state(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _AutomaticSafetyResponse:
        _require_session(sessions, ml_session)
        return _automatic_safety_response()

    @app.post(
        "/api/v1/metadata-policy/automatic-safety/pause",
        response_model=_AutomaticSafetyResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 413, 422, 503)
        },
    )
    def set_automatic_pause(
        payload: _AutomaticPauseRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _AutomaticSafetyResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            automatic_safety.pause(payload.paused, application.now())
        except MetadataPolicyApplicationError:
            raise HTTPException(503, detail={"code": "persistence"}) from None
        except Exception:
            raise HTTPException(422, detail={"code": "request"}) from None
        return _committed_automatic_safety_response()

    @app.post(
        "/api/v1/metadata-policy/automatic-safety/recover",
        response_model=_AutomaticSafetyResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 413, 422, 503)
        },
    )
    def recover_automatic_safety(
        payload: _AutomaticRecoveryRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _AutomaticSafetyResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            category = payload.category
            if category is not None and not category:
                raise ValueError
            automatic_safety.recover(application.now(), category)
        except MetadataPolicyApplicationError:
            raise HTTPException(503, detail={"code": "persistence"}) from None
        except Exception:
            raise HTTPException(422, detail={"code": "request"}) from None
        return _committed_automatic_safety_response()

    @app.post(
        "/api/v1/metadata-policy/automatic-safety/suspend",
        response_model=_AutomaticSafetyResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 413, 422, 503)
        },
    )
    def suspend_automatic_safety(
        payload: _AutomaticSuspendRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _AutomaticSafetyResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            if payload.category is not None and not payload.category:
                raise ValueError
            automatic_safety.suspend(
                payload.reason, application.now(), payload.category
            )
        except MetadataPolicyApplicationError as error:
            if str(error) == "automatic safety is invalid":
                raise HTTPException(422, detail={"code": "request"}) from None
            raise HTTPException(503, detail={"code": "persistence"}) from None
        except Exception:
            raise HTTPException(422, detail={"code": "request"}) from None
        return _committed_automatic_safety_response()

    @app.get(
        "/api/v1/metadata-policy/preview-mode/leave-preview",
        response_model=_PreviewLeaveResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def preview_leave_preview_mode(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _PreviewLeaveResponse:
        _require_session(sessions, ml_session)
        try:
            return _PreviewLeaveResponse.model_validate(notebook.preview_leave())
        except MetadataPolicyApplicationError:
            raise HTTPException(503, detail={"code": "persistence"}) from None

    @app.get(
        "/api/v1/metadata-policy/preview-mode/outcomes",
        response_model=_PreviewSampleResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 422, 503)},
    )
    def preview_outcome_sample(
        limit: int = Query(default=20, ge=1, le=50),
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _PreviewSampleResponse:
        _require_session(sessions, ml_session)
        try:
            return _PreviewSampleResponse.model_validate(notebook.shadow_sample(limit))
        except MetadataPolicyApplicationError:
            raise HTTPException(503, detail={"code": "persistence"}) from None

    @app.post(
        "/api/v1/metadata-policy/validate",
        response_model=_PolicyProfileResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 413, 422, 503)
        },
    )
    def validate_metadata_policy(
        payload: _PolicyDraftRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PolicyProfileResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            profile = application.validate_policy(
                payload.name, payload.options, payload.destinations
            )
        except MetadataPolicyError as error:
            raise HTTPException(422, detail={"code": _policy_problem(error)}) from None
        except MetadataPolicyApplicationError as error:
            raise _policy_application_http_error(error) from None
        return _PolicyProfileResponse(
            audiobook_qualification=[
                _AUDIOBOOK_QUALIFICATION_ADAPTER.validate_python(item)
                for item in notebook.audiobook_qualification(profile)
            ],
            policy_id=profile.policy_id,
            profile=_PolicyProfile.model_validate(profile.to_data()),
            rich_qualification=[
                _RICH_QUALIFICATION_ADAPTER.validate_python(item)
                for item in notebook.rich_qualification(profile)
            ],
        )

    @app.get(
        "/api/v1/metadata-policy/drafts/{policy_id}",
        response_model=_PolicyProfileResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 404, 422, 503)
        },
    )
    def get_metadata_policy_draft(
        policy_id: str, ml_session: str = Depends(authenticated_session_cookie)
    ) -> _PolicyProfileResponse:
        _require_session(sessions, ml_session)
        try:
            profile = notebook.read(policy_id)
        except MetadataPolicyApplicationError:
            raise HTTPException(404, detail={"code": "unavailable"}) from None
        return _PolicyProfileResponse(
            audiobook_qualification=[
                _AUDIOBOOK_QUALIFICATION_ADAPTER.validate_python(item)
                for item in notebook.audiobook_qualification(profile)
            ],
            policy_id=profile.policy_id,
            profile=_PolicyProfile.model_validate(profile.to_data()),
            rich_qualification=[
                _RICH_QUALIFICATION_ADAPTER.validate_python(item)
                for item in notebook.rich_qualification(profile)
            ],
        )

    @app.post(
        "/api/v1/metadata-policy/preview",
        response_model=_PolicyPreviewResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 413, 422, 503)
        },
    )
    def preview_metadata_policy(
        payload: _PolicyDraftRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PolicyPreviewResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            profile, preview = application.preview_policy(
                payload.name, payload.options, payload.destinations
            )
        except MetadataPolicyError as error:
            raise HTTPException(422, detail={"code": _policy_problem(error)}) from None
        except MetadataPolicyApplicationError as error:
            raise _policy_application_http_error(error) from None
        return _PolicyPreviewResponse(
            active_policy_id=preview.active_policy_id,
            active_generation=preview.active_generation,
            policy_id=profile.policy_id,
            rich_qualification=[
                _RICH_QUALIFICATION_ADAPTER.validate_python(item)
                for item in notebook.rich_qualification(profile)
            ],
            libraries=[
                _PolicyImpactResponse(
                    affected_categories=list(item.affected_categories),
                    cases=[
                        _RichCasePreviewResponse.model_validate(
                            {**case.to_data(), "work_label": item.work_labels[index]}
                        )
                        for index, case in enumerate(item.cases)
                    ],
                    comparisons=[
                        _PolicyCaseComparisonResponse.model_validate(case.to_data())
                        for case in item.comparisons
                    ],
                    cases_total=item.cases_total,
                    cases_truncated=item.cases_truncated,
                    current_unapplied_count=item.current_unapplied_count,
                    library=item.library,
                    resolved_policy_id=item.resolved_policy_id,
                )
                for item in preview.libraries
            ],
        )

    @app.post(
        "/api/v1/metadata-policy/activate",
        response_model=_PolicyActivationResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 413, 422, 503)
        },
    )
    def activate_metadata_policy(
        payload: _PolicyActivationRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PolicyActivationResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            result = notebook.activate(
                payload.policy_id,
                payload.expected_active_policy_id,
                application.now(),
                expected_active_generation=payload.expected_active_generation,
            )
        except MetadataPolicyApplicationError as error:
            raise _policy_application_http_error(error) from None
        return _PolicyActivationResponse(
            policy_id=result.active.policy_id,
            transition=None
            if result.transition is None
            else _policy_transition_response(result.transition),
        )

    @app.get(
        "/api/v1/metadata-policy/transition",
        response_model=_PolicyTransitionResponse | None,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def metadata_policy_transition(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _PolicyTransitionResponse | None:
        try:
            transition = notebook.transition()
        except MetadataPolicyApplicationError as error:
            raise _policy_application_http_error(error) from None
        return None if transition is None else _policy_transition_response(transition)

    @app.post(
        "/api/v1/metadata-policy/transitions/{transition_id}/retry",
        response_model=_PolicyTransitionResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 409, 422, 503)
        },
    )
    def retry_metadata_policy_transition(
        transition_id: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PolicyTransitionResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            return _policy_transition_response(
                notebook.retry(transition_id, application.now())
            )
        except MetadataPolicyApplicationError as error:
            raise _policy_application_http_error(error) from None

    @app.post(
        "/api/v1/metadata-policy/transitions/{transition_id}/acknowledge",
        response_model=_PolicyTransitionResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 409, 422, 503)
        },
    )
    def acknowledge_metadata_policy_transition(
        transition_id: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PolicyTransitionResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            return _policy_transition_response(
                notebook.acknowledge(transition_id, application.now())
            )
        except MetadataPolicyApplicationError as error:
            raise _policy_application_http_error(error) from None


def _register_case_and_effect_routes(
    app: FastAPI,
    application: ReviewApplication,
    session_cookie: APIKeyCookie,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    sessions = application

    @app.get(
        "/api/v1/review-cases/{review_case_id}",
        response_model=_CaseDetailResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 404, 409, 422)
        },
    )
    def case_detail(
        review_case_id: str,
        ml_session: str | None = Security(session_cookie),
    ) -> _CaseDetailResponse:
        _require_session(sessions, ml_session)
        _require_case_id(review_case_id)
        detail = _case_call(lambda: application.case_detail(review_case_id))
        return _CaseDetailResponse.model_validate(detail.to_data())

    @app.get(
        "/api/v1/review-cases/{review_case_id}/successor",
        response_model=_CaseSuccessorResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 404, 409, 422)
        },
    )
    def case_successor(
        review_case_id: str,
        ml_session: str | None = Security(session_cookie),
    ) -> _CaseSuccessorResponse:
        _require_session(sessions, ml_session)
        _require_case_id(review_case_id)
        return _CaseSuccessorResponse.model_validate(
            {
                "review_case_id": _case_call(
                    lambda: application.case_successor(review_case_id)
                )
            }
        )

    # A case's cover image and its advice retries and selection, registered
    # here so the route order stays as it was.
    _register_case_advice_routes(
        app, application, session_cookie, authenticated_session_cookie
    )

    @app.post(
        "/api/v1/review-cases/{review_case_id}/decisions",
        response_model=_DecisionAcknowledgement,
        responses={
            status: {"model": _ErrorResponse}
            for status in (400, 401, 403, 404, 409, 413, 422, 503)
        },
    )
    def record_decision(
        review_case_id: str,
        payload: _DecisionRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
        idempotency_key: str = Header(min_length=16, max_length=128),
    ) -> _DecisionAcknowledgement:
        actor = _require_session(sessions, ml_session, x_csrf_token)
        _require_case_id(review_case_id)
        acknowledgement = _DecisionAcknowledgement.model_validate(
            _decision_call(
                lambda: application.record_decision(
                    review_case_id,
                    proposal_id=payload.proposal_id,
                    target_fingerprint=payload.target_fingerprint,
                    destination=payload.destination,
                    actor=actor,
                    outcome=payload.outcome,
                    selected_value=(
                        None
                        if payload.selected_value is None
                        else payload.selected_value.model_dump(mode="json")
                    ),
                    idempotency_key=idempotency_key,
                    consideration_id=payload.consideration_id,
                    cover_confirmation=None
                    if payload.cover_confirmation is None
                    else payload.cover_confirmation.model_dump(mode="json"),
                    offered_alternatives_digest=payload.offered_alternatives_digest,
                    pinned_over=(payload.expected_decision_id,),
                )
            )
        )
        return acknowledgement

    # Activity's routes, registered here so the route order stays as it was.
    _register_activity_routes(app, application, authenticated_session_cookie)

    @app.post(
        "/api/v1/review-cases/{review_case_id}/fields/{destination}/return-to-automatic",
        status_code=204,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 422, 503)
        },
    )
    def return_field_to_automatic(
        review_case_id: str,
        destination: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        _require_session(sessions, ml_session, x_csrf_token)
        _require_case_id(review_case_id)
        if destination not in SUPPORTED_DESTINATIONS:
            raise HTTPException(404, detail={"code": "not_found"})
        _field_effect_call(
            lambda: application.return_to_automatic(review_case_id, destination)
        )
        return Response(status_code=204)

    @app.get("/api/v1/openapi.json", include_in_schema=False)
    def openapi_document(
        ml_session: str | None = Security(session_cookie),
    ) -> JSONResponse:
        _require_session(sessions, ml_session)
        return JSONResponse(app.openapi())


def _register_case_advice_routes(
    app: FastAPI,
    application: ReviewApplication,
    session_cookie: APIKeyCookie,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    """A case's cover image, and its cover and description advice."""
    sessions = application

    @app.get(
        "/api/v1/review-cases/{review_case_id}/cover-considerations/{consideration_id}/images/{reference}",
        response_class=Response,
        responses={
            200: {
                "content": {
                    "image/png": {"schema": {"type": "string", "format": "binary"}}
                }
            },
            **{
                status: {"model": _ErrorResponse}
                for status in (401, 404, 409, 422, 503)
            },
        },
    )
    def cover_consideration_image(
        review_case_id: str,
        consideration_id: str,
        reference: str,
        ml_session: str | None = Security(session_cookie),
    ) -> Response:
        _require_session(sessions, ml_session)
        _require_case_id(review_case_id)
        if (
            re.fullmatch(r"cover_consideration_[0-9a-f]{64}", consideration_id) is None
            or re.fullmatch(r"cover_ref_[0-9a-f]{64}", reference) is None
        ):
            raise HTTPException(404, detail={"code": "not_found"})
        payload, retained = _case_call(
            lambda: application.cover_image(review_case_id, consideration_id, reference)
        )
        return Response(
            content=payload,
            media_type="image/png",
            headers={
                # The URL binds a content-addressed consideration and the
                # preview digest it records, so these bytes cannot change. The
                # retained original's preview keeps the default no-store: its
                # copy can be released, and it is never cached (#1363).
                **({} if retained else {"Cache-Control": _IMMUTABLE_CACHE}),
                "Content-Security-Policy": "default-src 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post(
        "/api/v1/review-cases/{review_case_id}/cover-considerations/retry",
        response_model=_CoverConsiderationResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 422, 503)
        },
    )
    def retry_cover_consideration(
        review_case_id: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _CoverConsiderationResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        _require_case_id(review_case_id)
        return _CoverConsiderationResponse.model_validate(
            _case_call(lambda: application.retry_cover_consideration(review_case_id))
        )

    @app.post(
        "/api/v1/review-cases/{review_case_id}/description-advice/retry",
        response_model=_DescriptionRetryAcknowledgement,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 422, 503)
        },
    )
    def retry_description_advice(
        review_case_id: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _DescriptionRetryAcknowledgement:
        _require_session(sessions, ml_session, x_csrf_token)
        _require_case_id(review_case_id)
        return _DescriptionRetryAcknowledgement.model_validate(
            _case_call(lambda: application.retry_description_advice(review_case_id))
        )

    @app.post(
        "/api/v1/review-cases/{review_case_id}/description-advice/selection",
        response_model=_DescriptionSelectionAcknowledgement,
        responses={
            status: {"model": _ErrorResponse}
            for status in (400, 401, 403, 404, 409, 413, 422, 503)
        },
    )
    def select_description_advice(
        review_case_id: str,
        payload: _DescriptionSelectionRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
        idempotency_key: str = Header(min_length=16, max_length=128),
    ) -> _DescriptionSelectionAcknowledgement:
        _require_session(sessions, ml_session, x_csrf_token)
        _require_case_id(review_case_id)
        return _DescriptionSelectionAcknowledgement.model_validate(
            _decision_call(
                lambda: application.select_description_advice(
                    review_case_id,
                    payload.candidate_id,
                    payload.binding,
                    idempotency_key,
                )
            )
        )


def _register_activity_routes(
    app: FastAPI,
    application: ReviewApplication,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    """Activity: its ledger, permission readiness, consent and transitions."""
    sessions = application

    @app.get(
        "/api/v1/activity",
        response_model=_ActivityResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 422, 503)},
    )
    def activity_status(
        q: str | None = Query(default=None),
        result: Literal["stopped"] | None = Query(default=None),
        event_type: Literal[
            "all", "review", "policy", "metadata", "safety", "unknown"
        ] = Query(default="all"),
        range_days: int = Query(default=30, json_schema_extra={"enum": [7, 30, 90]}),
        page: int = Query(default=1, ge=1, le=1_000_000),
        page_size: int = Query(default=25, json_schema_extra={"enum": [25, 50, 100]}),
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _ActivityResponse:
        _require_session(sessions, ml_session)
        # Query normalisation belongs at the HTTP boundary so hostile values
        # are a client error, never an application/persistence outage.  Both
        # the received and the folded forms are bounded.
        if q is not None:
            if len(q) > 128:
                raise HTTPException(status_code=422, detail={"code": "invalid"})
            q = search_fold(q.strip()) or None
            if q is not None and len(q) > 128:
                raise HTTPException(status_code=422, detail={"code": "invalid"})
        if range_days not in {7, 30, 90} or page_size not in {25, 50, 100}:
            raise HTTPException(status_code=422, detail={"code": "invalid"})
        return _ActivityResponse.model_validate(
            _field_effect_call(
                lambda: application.activity(
                    search=q,
                    result=result,
                    event_type=event_type,
                    range_days=range_days,
                    page=page,
                    page_size=page_size,
                )
            )
        )

    @app.get(
        "/api/v1/activity/permission-readiness",
        response_model=_ActivityPermissionReadiness,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def activity_permission_readiness(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _ActivityPermissionReadiness:
        _require_session(sessions, ml_session)
        return _ActivityPermissionReadiness.model_validate(
            _field_effect_call(application.activity_permission_readiness)
        )

    @app.get(
        "/api/v1/activity/consent-state",
        response_model=_ActivityConsentState,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def activity_consent_state(
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> _ActivityConsentState:
        _require_session(sessions, ml_session)
        return _ActivityConsentState.model_validate(
            _field_effect_call(application.activity_consent)
        )

    @app.get(
        "/api/v1/activity/{event_id}/transitions",
        response_model=_ActivityTransitions,
        responses={status: {"model": _ErrorResponse} for status in (401, 422, 503)},
    )
    def activity_transitions(
        event_id: str,
        after_sequence: int | None = Query(default=None, ge=1),
        ml_session: str = Depends(authenticated_session_cookie),
    ) -> dict[str, object]:
        _require_session(sessions, ml_session)
        if not valid_activity_transition_id(event_id):
            raise HTTPException(status_code=422, detail={"code": "invalid"})
        return _field_effect_call(
            lambda: application.activity_transitions(event_id, after_sequence)
        )

    @app.post(
        "/api/v1/activity/consent",
        response_model=_ActivityResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def enable_guarded_activity(
        payload: _ActivityConsentRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _ActivityResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        return _ActivityResponse.model_validate(
            _field_effect_call(
                lambda: application.enable_activity(
                    tuple(
                        (grant.library, tuple(grant.destinations))
                        for grant in payload.grants
                    )
                )
            )
        )

    @app.post(
        "/api/v1/activity/{connection}/{library}/revoke",
        response_model=_ActivityResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 409, 422, 503)
        },
    )
    def revoke_guarded_activity(
        connection: str,
        library: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _ActivityResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        return _ActivityResponse.model_validate(
            _field_effect_call(lambda: application.revoke_activity(connection, library))
        )


def _field_effect_call(callable_: Callable[[], _Result]) -> _Result:
    try:
        return callable_()
    except (GuardedApplicationError, FieldEffectError, RuntimeError) as error:
        code = getattr(error, "code", "unavailable")
        status_code = (
            404
            if code == "not_found"
            else 409
            if code in _FIELD_EFFECT_STATE_CONFLICT
            else 503
        )
        raise HTTPException(status_code, detail={"code": code}) from None


def _register_field_effect_routes(
    app: FastAPI,
    application: ReviewApplication,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    """One write's state, apply, read-back and Try again; writes' pause."""
    sessions = application

    @app.get(
        "/api/v1/field-effects/{plan_id}",
        response_model=dict[str, object],
        responses={
            status: {"model": _ErrorResponse} for status in (401, 404, 422, 503)
        },
    )
    def field_effect_status(
        plan_id: str, ml_session: str = Depends(authenticated_session_cookie)
    ) -> dict[str, object]:
        if not re.fullmatch(r"effect_plan_[0-9a-f]{64}", plan_id):
            raise HTTPException(404, detail={"code": "not_found"})
        return _field_effect_call(lambda: application.field_effect_status(plan_id))

    @app.post(
        "/api/v1/field-effects/{plan_id}/apply",
        response_model=dict[str, object],
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 422, 503)
        },
    )
    def apply_field_effect(
        plan_id: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> dict[str, object]:
        _require_session(sessions, ml_session, x_csrf_token)
        if not re.fullmatch(r"effect_plan_[0-9a-f]{64}", plan_id):
            raise HTTPException(404, detail={"code": "not_found"})
        return _field_effect_call(lambda: application.apply_field_effect(plan_id))

    @app.post(
        "/api/v1/field-effects/{plan_id}/reconcile",
        response_model=dict[str, object],
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 422, 503)
        },
    )
    def reconcile_field_effect(
        plan_id: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> dict[str, object]:
        _require_session(sessions, ml_session, x_csrf_token)
        if not re.fullmatch(r"effect_plan_[0-9a-f]{64}", plan_id):
            raise HTTPException(404, detail={"code": "not_found"})
        return _field_effect_call(lambda: application.reconcile_field_effect(plan_id))

    @app.post(
        "/api/v1/field-effects/{plan_id}/retry",
        status_code=204,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 422, 503)
        },
    )
    def retry_field_effect(
        plan_id: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        """Try once more a write that stopped trying (#2245)."""
        _require_session(sessions, ml_session, x_csrf_token)
        if not re.fullmatch(r"effect_plan_[0-9a-f]{64}", plan_id):
            raise HTTPException(404, detail={"code": "not_found"})
        _field_effect_call(lambda: application.retry_field_effect(plan_id))
        return Response(status_code=204)

    @app.post(
        "/api/v1/field-effects/pause",
        status_code=204,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 422, 503)
        },
    )
    def pause_field_effects(
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        _require_session(sessions, ml_session, x_csrf_token)
        _field_effect_call(application.pause_field_effects)
        return Response(status_code=204)

    @app.post(
        "/api/v1/field-effects/resume",
        status_code=204,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 422, 503)
        },
    )
    def resume_field_effects(
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        _require_session(sessions, ml_session, x_csrf_token)
        _field_effect_call(application.resume_field_effects)
        return Response(status_code=204)


class _BrowseDisconnected(Exception):
    """The caller left before its queued collection read acquired ownership."""


async def _browse_response(
    request: Request, read: Callable[[Callable[[], None]], _Result]
) -> _Result | Response:
    disconnected = threading.Event()

    def check_active() -> None:
        if disconnected.is_set():
            raise _BrowseDisconnected

    async def watch_disconnect() -> None:
        while True:
            message = await request.receive()
            if message["type"] == "http.disconnect":
                disconnected.set()
                return

    watcher = asyncio.create_task(watch_disconnect())
    worker = asyncio.create_task(run_in_threadpool(read, check_active))
    try:
        try:
            # Cancellation never releases a connection still used by its worker.
            return await asyncio.shield(worker)
        except _BrowseDisconnected:
            return Response(status_code=204)
        except asyncio.CancelledError:
            disconnected.set()
            await asyncio.gather(worker, return_exceptions=True)
            raise
    finally:
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher


def _register_taste_routes(
    app: FastAPI,
    application: ReviewApplication,
    session_cookie: APIKeyCookie,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    """Covers → Taste profile and its two model tests in Settings (#1372)."""

    def test_model(
        request: _OpenRouterModelRequest,
        ml_session: str,
        x_csrf_token: str,
        task: Literal["cover_taste_build", "cover_taste_judge"],
    ) -> CoverModelMetadata:
        _require_session(application, ml_session, x_csrf_token)
        try:
            access = application.reviewer_access
            if access is None:
                raise HTTPException(503, detail={"code": "reviewer_access_unavailable"})
            return access.test_taste_model(
                request.api_key.get_secret_value(), request.model, task
            )
        except (ValueError, *_REVIEWER_FAILURES) as error:
            status, code = reviewer_failure_response(error)
            raise HTTPException(status, detail={"code": code}) from None

    test_responses: dict[int | str, dict[str, Any]] = {
        status: {"model": _ErrorResponse} for status in (401, 403, 409, 413, 422, 503)
    }

    @app.post(
        "/api/v1/reviewer-access/taste-model/test",
        response_model=CoverModelMetadata,
        responses=test_responses,
    )
    def test_taste_model(
        request: _OpenRouterModelRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> CoverModelMetadata:
        return test_model(request, ml_session, x_csrf_token, "cover_taste_build")

    @app.post(
        "/api/v1/reviewer-access/judge-model/test",
        response_model=CoverModelMetadata,
        responses=test_responses,
    )
    def test_judge_model(
        request: _OpenRouterModelRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> CoverModelMetadata:
        """Observe the suggestion model's image input and prices (#1372 PR 4)."""
        return test_model(request, ml_session, x_csrf_token, "cover_taste_judge")

    @app.get(
        "/api/v1/covers/taste",
        response_model=_TasteProfileResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def taste_profile(
        ml_session: str | None = Security(session_cookie),
    ) -> _TasteProfileResponse:
        """Read-only: the taste profile in use, its versions and build state."""
        _require_session(application, ml_session)
        try:
            return _taste_response(application.taste_profile())
        except (ReviewApplicationError, ReviewerAccessApplicationError):
            raise HTTPException(503, detail={"code": "unavailable"}) from None

    @app.get(
        "/api/v1/covers/taste/preview",
        response_model=_TastePreviewResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 422, 503)},
    )
    def taste_preview(
        protection: Literal["protected", "unprotected"] = Query(),
        ml_session: str | None = Security(session_cookie),
    ) -> _TastePreviewResponse:
        """Read-only: what Automatic would switch by taste under
        `protection`, from what the judge has checked so far (#1372 PR 5)."""
        _require_session(application, ml_session)
        try:
            return _TastePreviewResponse.model_validate(
                application.taste_preview(protection)
            )
        except (ReviewApplicationError, ReviewWebError):
            raise HTTPException(503, detail={"code": "unavailable"}) from None

    @app.post(
        "/api/v1/covers/taste/retry",
        response_model=_TasteProfileResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def retry_taste_build(
        request: _TasteRetryRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _TasteProfileResponse:
        """Try again after a failed build; repeating it names the same retry."""
        _require_session(application, ml_session, x_csrf_token)
        try:
            application.retry_taste_build(request.build_id)
            return _taste_response(application.taste_profile())
        except ReviewApplicationError as error:
            status = 409 if error.code == "stale" else 503
            raise HTTPException(status, detail={"code": error.code}) from None
        except ReviewerAccessApplicationError:
            raise HTTPException(503, detail={"code": "unavailable"}) from None

    @app.post(
        "/api/v1/covers/taste/suggestions/retry",
        response_model=_TasteProfileResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def retry_taste_judge(
        request: _TasteJudgeRetryRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _TasteProfileResponse:
        """Try again for the works whose check against the version in use
        failed; `stale` only when that version is no longer in use, so a
        repeat whose first answer was lost succeeds."""
        _require_session(application, ml_session, x_csrf_token)
        try:
            application.retry_taste_judge(request.version)
            return _taste_response(application.taste_profile())
        except ReviewApplicationError as error:
            status = 409 if error.code == "stale" else 503
            raise HTTPException(status, detail={"code": error.code}) from None
        except ReviewerAccessApplicationError:
            raise HTTPException(503, detail={"code": "unavailable"}) from None

    @app.post(
        "/api/v1/covers/taste/rules",
        response_model=_TasteProfileResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def edit_taste_rule(
        request: Annotated[
            _TasteRuleEdit | _TasteRuleAdd | _TasteRuleRemove,
            Body(discriminator="action"),
        ],
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _TasteProfileResponse:
        """Edit, add or remove one rule of the version shown; each saved
        change is a new version at once. Errors carry only a closed code."""
        _require_session(application, ml_session, x_csrf_token)
        try:
            application.edit_taste_rule(
                request.version,
                request.action,
                getattr(request, "number", None),
                getattr(request, "section", None),
                getattr(request, "text", None),
            )
        except ReviewApplicationError as error:
            if error.code == "stale":
                raise HTTPException(409, detail={"code": "stale"}) from None
            if error.code in _TASTE_EDIT_REFUSALS:
                raise HTTPException(422, detail={"code": error.code}) from None
            raise HTTPException(503, detail={"code": "unavailable"}) from None
        try:
            return _taste_response(application.taste_profile())
        except (ReviewApplicationError, ReviewerAccessApplicationError):
            raise HTTPException(503, detail={"code": "unavailable"}) from None


def _register_cover_routes(
    app: FastAPI, application: ReviewApplication, session_cookie: APIKeyCookie
) -> None:
    """Library's Covers view (#1633): its pages, the calibration set and a
    switch's replaced preview."""
    sessions = application

    @app.get(
        "/api/v1/covers",
        response_model=_CoversResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 422, 503)
        },
    )
    async def covers(
        request: Request,
        view: Literal["decide", "kept", "switched", "all"] = Query(default="decide"),
        cursor: str | None = Query(default=None, max_length=6144),
        cover: str | None = Query(default=None, max_length=76),
        q: str | None = Query(default=None, max_length=128),
        show: str | None = Query(default=None, max_length=64),
        ml_session: str | None = Security(session_cookie),
    ) -> _CoversResponse | Response:
        """Read-only: one page under a Covers tab, with each tab's count: 25
        works, or 50 under All, with cursors to the pages either side.

        ``q`` keeps the works whose title or an author holds it. Under
        Switched only, ``show`` keeps the switches made under one taste
        profile version (``taste-<n>``) or recording one reason. With
        ``cover``, the page holds only that book, wherever it falls in the
        tab, so a link opens it without reading the pages before it.
        """

        def read(check_active: Callable[[], None]) -> _CoversResponse:
            _require_session(sessions, ml_session)
            return _CoversResponse.model_validate(
                _query_call(
                    lambda: application.covers(
                        view=view,
                        cursor=cursor,
                        cover=cover,
                        query=q,
                        show=show,
                        check_active=check_active,
                    )
                )
            )

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/covers/calibration",
        response_model=_CoverCalibrationResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    async def cover_calibration(
        request: Request, ml_session: str | None = Security(session_cookie)
    ) -> _CoverCalibrationResponse | Response:
        """Read-only: up to 25 works whose cover the owner can pick now.

        Computed on each read and never stored (#1372 S14).
        """

        def read(check_active: Callable[[], None]) -> _CoverCalibrationResponse:
            _require_session(sessions, ml_session)
            return _CoverCalibrationResponse.model_validate(
                _query_call(
                    lambda: application.cover_calibration(check_active=check_active)
                )
            )

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/covers/replaced",
        response_class=Response,
        responses={
            200: {
                "content": {
                    "image/png": {"schema": {"type": "string", "format": "binary"}}
                }
            },
            **{status: {"model": _ErrorResponse} for status in (401, 404, 422, 503)},
        },
    )
    def replaced_cover(
        plan: str = Query(max_length=76),
        preview: str = Query(max_length=64),
        ml_session: str | None = Security(session_cookie),
    ) -> Response:
        """Read-only: a preview of one automatic switch's Before or Now.

        Before is served only while the switch is listed with its original
        retained, by the preview digest bound to that original; once the
        original is released the route has nothing to serve for it. Now is
        the cover the verified write put in place, by its preview digest.
        """
        _require_session(sessions, ml_session)
        try:
            payload = application.replaced_cover(plan, preview)
        except (ReviewWebError, ReviewApplicationError) as error:
            status = 404 if error.code == "missing" else 503
            code = "not_found" if status == 404 else "unavailable"
            raise HTTPException(status, detail={"code": code}) from None
        return Response(
            content=payload,
            media_type="image/png",
            # Not content-addressed for good: a released original stops being
            # served, so this keeps the default no-store rather than caching.
            headers={
                "Content-Security-Policy": "default-src 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get(
        "/api/v1/covers/earlier-choice",
        response_class=Response,
        responses={
            200: {
                "content": {
                    "image/png": {"schema": {"type": "string", "format": "binary"}}
                }
            },
            **{status: {"model": _ErrorResponse} for status in (401, 404, 422, 503)},
        },
    )
    def earlier_cover_choice(
        case: str = Query(max_length=76),
        ml_session: str | None = Security(session_cookie),
    ) -> Response:
        """Read-only: the picture of the earlier cover choice a case asks again.

        The request names only the case. The server serves the preview the
        record's own cover answer names, while the case asks it again and it
        is unwritten; anything else is not found (#2154, Q2 B).
        """
        _require_session(sessions, ml_session)
        try:
            payload = application.earlier_cover_choice(case)
        except (ReviewWebError, ReviewApplicationError) as error:
            status = 404 if error.code == "missing" else 503
            code = "not_found" if status == 404 else "unavailable"
            raise HTTPException(status, detail={"code": code}) from None
        return Response(
            content=payload,
            media_type="image/png",
            # The URL names the case, not the bytes: once the answer is
            # written or asked no more the route has nothing to serve, so
            # this keeps the default no-store rather than caching.
            headers={
                "Content-Security-Policy": "default-src 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get(
        "/api/v1/covers/history-choice",
        response_class=Response,
        responses={
            200: {
                "content": {
                    "image/png": {"schema": {"type": "string", "format": "binary"}}
                }
            },
            **{status: {"model": _ErrorResponse} for status in (401, 404, 422, 503)},
        },
    )
    def history_cover_choice(
        case: str = Query(max_length=76),
        consideration: str = Query(max_length=84),
        decision: str = Query(max_length=83),
        ml_session: str | None = Security(session_cookie),
    ) -> Response:
        """Read-only: the picture of the cover a History entry chose or kept.

        The request names the case, comparison and decision of one entry. The
        server serves the cover that decision chose or kept in that
        comparison while the case is current; anything else is not found
        (#2276).
        """
        _require_session(sessions, ml_session)
        try:
            payload = application.history_cover_choice(case, consideration, decision)
        except (ReviewWebError, ReviewApplicationError) as error:
            status = 404 if error.code == "missing" else 503
            code = "not_found" if status == 404 else "unavailable"
            raise HTTPException(status, detail={"code": code}) from None
        return Response(
            content=payload,
            media_type="image/png",
            # The URL names a History entry, not the bytes, so this keeps the
            # default no-store rather than caching.
            headers={
                "Content-Security-Policy": "default-src 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )


def _register_browse_and_preparation_routes(
    app: FastAPI,
    application: ReviewApplication,
    session_cookie: APIKeyCookie,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    sessions = application

    @app.get(
        "/api/v1/library",
        response_model=_LibraryResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 422, 503)
        },
    )
    async def library(
        request: Request,
        lens: str = Query(default="needs_attention", max_length=32),
        q: str | None = Query(default=None, max_length=128),
        limit: int = Query(default=25, ge=1, le=50),
        cursor: str | None = Query(default=None, max_length=128),
        ml_session: str | None = Security(session_cookie),
    ) -> _LibraryResponse | Response:
        def read(check_active: Callable[[], None]) -> _LibraryResponse:
            _require_session(sessions, ml_session)
            return _LibraryResponse.model_validate(
                _query_call(
                    lambda: application.library(
                        lens=lens,
                        search=q,
                        limit=limit,
                        cursor=cursor,
                        check_active=check_active,
                    )
                ).to_data()
            )

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/library/report",
        response_model=_ReportDetailResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 404, 422, 503)
        },
    )
    def library_report(
        connection: str = Query(max_length=512),
        library: str = Query(max_length=512),
        item: str = Query(max_length=512),
        ml_session: str | None = Security(session_cookie),
    ) -> _ReportDetailResponse:
        """Read-only: the recorded evidence for a work with no review case.

        The identity is a query rather than path segments because an item id
        may contain a slash, which no path match survives: ASGI decodes the
        escape before the router sees it.
        """
        _require_session(sessions, ml_session)
        return _ReportDetailResponse.model_validate(
            _report_call(lambda: application.report_detail(connection, library, item))
        )

    @app.get(
        "/api/v1/library/cover",
        response_class=Response,
        responses={
            200: {
                "content": {
                    "image/png": {"schema": {"type": "string", "format": "binary"}}
                }
            },
            **{status: {"model": _ErrorResponse} for status in (401, 404, 422, 503)},
        },
    )
    def library_cover(
        connection: str = Query(max_length=512),
        library: str = Query(max_length=512),
        item: str = Query(max_length=512),
        preview: str = Query(max_length=64),
        ml_session: str | None = Security(session_cookie),
    ) -> Response:
        """Read-only: the library cover a work's current report retains.

        Only the preview digest the current report binds to the library's own
        cover is served, so a guessed digest, another work's, or a provider's
        image is not found.
        """
        _require_session(sessions, ml_session)
        try:
            payload = application.library_cover(connection, library, item, preview)
        except (ReviewWebError, ReviewApplicationError) as error:
            status = 404 if error.code == "missing" else 503
            code = "not_found" if status == 404 else "unavailable"
            raise HTTPException(status, detail={"code": code}) from None
        return Response(
            content=payload,
            media_type="image/png",
            headers={
                # The URL names the preview by its digest, so these bytes
                # cannot change.
                "Cache-Control": _IMMUTABLE_CACHE,
                "Content-Security-Policy": "default-src 'none'",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get(
        "/api/v1/library/progress",
        response_model=_LibraryProgressResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    async def library_progress(
        request: Request,
        ml_session: str | None = Security(session_cookie),
    ) -> _LibraryProgressResponse | Response:
        """Read-only: Library's works settled and needing the owner (#1335)."""

        def read(check_active: Callable[[], None]) -> _LibraryProgressResponse:
            _require_session(sessions, ml_session)
            return _LibraryProgressResponse.model_validate(
                _query_call(
                    lambda: application.library_progress(check_active=check_active)
                )
            )

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/library/duplicates",
        response_model=_DuplicatesResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 422, 503)},
    )
    async def library_duplicates(
        request: Request,
        match: Literal["title_and_creator_exact", "title_and_creator"] = Query(
            default=DEFAULT_DUPLICATE_LEVEL.value
        ),
        ml_session: str | None = Security(session_cookie),
    ) -> _DuplicatesResponse | Response:
        """Read-only: works held more than once, and which copy to keep (#1342)."""

        def read(check_active: Callable[[], None]) -> _DuplicatesResponse:
            _require_session(sessions, ml_session)
            body = _query_call(
                lambda: application.duplicates(
                    WorkIdentityLevel(match), check_active=check_active
                )
            )
            try:
                return _DuplicatesResponse.model_validate(body)
            except ValidationError:
                # A validation error quotes the value, which can be a path.
                raise HTTPException(503, detail={"code": "unavailable"}) from None

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/library/file-health",
        response_model=_FileHealthResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 422, 503)},
    )
    async def library_file_health(
        request: Request,
        kind: Annotated[_FileHealthKind | None, Query()] = None,
        page: int = Query(default=1, ge=1, le=1_000_000),
        q: str | None = Query(default=None, max_length=128),
        library: str | None = Query(default=None, min_length=1, max_length=128),
        ml_session: str | None = Security(session_cookie),
    ) -> _FileHealthResponse | Response:
        """Read-only: works with something wrong with their files (#1343)."""

        def read(check_active: Callable[[], None]) -> _FileHealthResponse:
            _require_session(sessions, ml_session)
            return _FileHealthResponse.model_validate(
                _query_call(
                    lambda: application.file_health(
                        kind,
                        page,
                        (q or "").strip() or None,
                        library,
                        check_active=check_active,
                    )
                )
            )

        return await _browse_response(request, read)

    @app.post(
        "/api/v1/library/visit",
        status_code=204,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def library_visit(
        command: _LibraryVisitRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        """Record that the owner is using Library, and what New showed (#1351)."""
        _require_session(sessions, ml_session, x_csrf_token)
        listing = command.listing
        try:
            application.record_library_visit(
                None
                if listing is None
                else ListingPositions(listing.packages, listing.works, listing.reports)
            )
        except ReviewApplicationError:
            raise HTTPException(503, detail={"code": "persistence"}) from None
        return Response(status_code=204)

    @app.get(
        "/api/v1/attention",
        response_model=_AttentionResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 422, 503)
        },
    )
    async def attention(
        request: Request,
        q: str | None = Query(default=None, max_length=128),
        limit: int = Query(default=25, ge=1, le=50),
        cursor: str | None = Query(default=None, max_length=128),
        ml_session: str | None = Security(session_cookie),
    ) -> _AttentionResponse | Response:
        def read(check_active: Callable[[], None]) -> _AttentionResponse:
            _require_session(sessions, ml_session)
            return _AttentionResponse.model_validate(
                _query_call(
                    lambda: application.attention(
                        search=q,
                        limit=limit,
                        cursor=cursor,
                        check_active=check_active,
                    )
                ).to_data()
            )

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/review-preparation",
        response_model=_PreparationResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def review_preparation_status(
        ml_session: str | None = Security(session_cookie),
    ) -> _PreparationResponse:
        _require_session(sessions, ml_session)
        try:
            return _PreparationResponse.model_validate(
                application.preparation().to_data()
            )
        except Exception:
            raise HTTPException(503, detail={"code": "persistence"}) from None

    @app.post(
        "/api/v1/review-preparation/first-boot/acknowledge",
        response_model=_PreparationResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 409, 422, 503)
        },
    )
    def acknowledge_first_boot_preparation(
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PreparationResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            return _PreparationResponse.model_validate(
                application.acknowledge_first_boot_preparation().to_data()
            )
        except Exception:
            raise HTTPException(503, detail={"code": "persistence"}) from None

    @app.post(
        "/api/v1/review-preparation/dismiss",
        response_model=_PreparationResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def dismiss_preparation(
        command: _PreparationDismissRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PreparationResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            return _PreparationResponse.model_validate(
                application.dismiss_preparation(command.run_id).to_data()
            )
        except ReviewApplicationError as error:
            raise _preparation_http_error(error) from None
        except Exception:
            raise HTTPException(503, detail={"code": "persistence"}) from None

    @app.post(
        "/api/v1/review-preparation/{connection}/{library_name}/scan",
        response_model=_PreparationProgress,
        status_code=202,
        responses={
            status: {"model": _ErrorResponse}
            for status in (400, 401, 403, 404, 409, 422, 503)
        },
    )
    def request_review_scan(
        connection: str,
        library_name: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PreparationProgress:
        _require_session(sessions, ml_session, x_csrf_token)
        if not 1 <= len(connection) <= 64 or not 1 <= len(library_name) <= 64:
            raise HTTPException(404, detail={"code": "library"})
        try:
            return _PreparationProgress.model_validate(
                application.request_review_scan(connection, library_name)
            )
        except (RuntimeError, StopIteration) as error:
            raise _preparation_http_error(error) from None
        except Exception:
            raise HTTPException(503, detail={"code": "persistence"}) from None

    def preparation_control(
        paused: bool, ml_session: str, csrf: str
    ) -> _PreparationResponse:
        _require_session(sessions, ml_session, csrf)
        try:
            return _PreparationResponse.model_validate(
                (
                    application.pause_review_preparation()
                    if paused
                    else application.resume_review_preparation()
                ).to_data()
            )
        except (RuntimeError, StopIteration) as error:
            raise _preparation_http_error(error) from None
        except Exception:
            raise HTTPException(503, detail={"code": "persistence"}) from None

    @app.post(
        "/api/v1/review-preparation/pause",
        response_model=_PreparationResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 422, 503)
        },
    )
    def pause_review_preparation(
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PreparationResponse:
        return preparation_control(True, ml_session, x_csrf_token)

    @app.post(
        "/api/v1/review-preparation/resume",
        response_model=_PreparationResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 422, 503)
        },
    )
    def resume_review_preparation(
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PreparationResponse:
        return preparation_control(False, ml_session, x_csrf_token)

    @app.post(
        "/api/v1/review-preparation/{connection}/check-connection",
        response_model=_PreparationResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 404, 422, 503)
        },
    )
    def check_review_preparation_connection(
        connection: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PreparationResponse:
        _require_session(sessions, ml_session, x_csrf_token)
        if not 1 <= len(connection) <= 64:
            raise HTTPException(404, detail={"code": "connection"})
        try:
            return _PreparationResponse.model_validate(
                application.check_review_preparation_connection(connection).to_data()
            )
        except RuntimeError as error:
            raise _preparation_http_error(error) from None
        except Exception:
            raise HTTPException(503, detail={"code": "persistence"}) from None

    @app.post(
        "/api/v1/review-preparation/{connection}/{library_name}/retry",
        response_model=_PreparationProgress,
        status_code=202,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 422, 503)
        },
    )
    def retry_review_preparation(
        connection: str,
        library_name: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _PreparationProgress:
        _require_session(sessions, ml_session, x_csrf_token)
        if not 1 <= len(connection) <= 64 or not 1 <= len(library_name) <= 64:
            raise HTTPException(404, detail={"code": "library"})
        try:
            return _PreparationProgress.model_validate(
                application.retry_review_scan(connection, library_name)
            )
        except (RuntimeError, StopIteration) as error:
            raise _preparation_http_error(error, retry=True) from None

    @app.get(
        "/api/v1/review-cases/{review_case_id}/evidence",
        response_model=_EvidenceResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 404, 409, 422)
        },
    )
    def case_evidence(
        review_case_id: str,
        limit: int = Query(default=50, ge=1, le=50),
        cursor: str | None = Query(default=None, max_length=128),
        ml_session: str | None = Security(session_cookie),
    ) -> _EvidenceResponse:
        _require_session(sessions, ml_session)
        _require_case_id(review_case_id)
        return _EvidenceResponse.model_validate(
            _case_call(
                lambda: application.evidence(
                    review_case_id,
                    limit=limit,
                    cursor=cursor,
                )
            )
        )

    @app.get(
        "/api/v1/review-cases/{review_case_id}/history",
        response_model=_HistoryResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 404, 409, 422)
        },
    )
    def case_history(
        review_case_id: str,
        ml_session: str | None = Security(session_cookie),
    ) -> _HistoryResponse:
        _require_session(sessions, ml_session)
        _require_case_id(review_case_id)
        return _HistoryResponse.model_validate(
            _case_call(lambda: application.history(review_case_id))
        )


def _register_name_routes(
    app: FastAPI, application: ReviewApplication, session_cookie: APIKeyCookie
) -> None:
    """Library → Names: read-only groups of name forms (#1522)."""

    @app.get(
        "/api/v1/library/names",
        response_model=_NameVariantsResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 422, 503)},
    )
    async def library_names(
        request: Request,
        ml_session: str | None = Security(session_cookie),
    ) -> _NameVariantsResponse | Response:
        """Read-only: each library's names held under several forms (#1522)."""
        _closed_query(request, ())

        def read(check_active: Callable[[], None]) -> _NameVariantsResponse:
            _require_session(application, ml_session)
            return _NameVariantsResponse.model_validate(
                _query_call(
                    lambda: application.name_variants(check_active=check_active)
                )
            )

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/library/names/groups",
        response_model=_NameGroupsResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 422, 503)
        },
    )
    async def library_name_groups(
        request: Request,
        connection: str = Query(max_length=512),
        library: str = Query(max_length=512),
        role: Literal["authors", "narrators"] = Query(),
        cursor: str | None = Query(default=None, max_length=128),
        ml_session: str | None = Security(session_cookie),
    ) -> _NameGroupsResponse | Response:
        """Read-only: one library's groups of author or narrator forms."""
        _closed_query(request, ("connection", "library", "role", "cursor"))

        def read(check_active: Callable[[], None]) -> _NameGroupsResponse:
            _require_session(application, ml_session)
            return _NameGroupsResponse.model_validate(
                _query_call(
                    lambda: application.name_groups(
                        connection, library, role, cursor, check_active=check_active
                    )
                )
            )

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/library/names/works",
        response_model=_NameWorksResponse,
        responses={
            status: {"model": _ErrorResponse} for status in (400, 401, 422, 503)
        },
    )
    async def library_name_works(
        request: Request,
        connection: str = Query(max_length=512),
        library: str = Query(max_length=512),
        role: Literal["authors", "narrators"] = Query(),
        form: str = Query(pattern=r"^[0-9a-f]{64}$"),
        cursor: str | None = Query(default=None, max_length=128),
        ml_session: str | None = Security(session_cookie),
    ) -> _NameWorksResponse | Response:
        """Read-only: the works holding one form, named by its token only."""
        _closed_query(request, ("connection", "library", "role", "form", "cursor"))

        def read(check_active: Callable[[], None]) -> _NameWorksResponse:
            _require_session(application, ml_session)
            return _NameWorksResponse.model_validate(
                _query_call(
                    lambda: application.name_works(
                        connection,
                        library,
                        role,
                        form,
                        cursor,
                        check_active=check_active,
                    )
                )
            )

        return await _browse_response(request, read)


_GENRE_STATUS: Final = {
    "invalid": 422,
    "name_too_long": 422,
    "name_unsafe": 422,
    "library_unknown": 404,
    "idempotency_conflict": 409,
    "genre_list_changed": 409,
    "genre_exists": 422,
    "name_has_meaning": 422,
    "owner_rows_full": 409,
    "changes_full": 409,
    "not_applicable": 422,
    "genre_group_changed": 409,
    "genres_ignored": 409,
    "writes_paused": 409,
    "not_found": 404,
}


def _genre_call(call: Callable[[], _Result]) -> _Result:
    """Answer a genre list refusal with its code alone, never a name."""
    try:
        return call()
    except (GenreListRefused, GenreAnswerRefused) as refused:
        raise HTTPException(
            _GENRE_STATUS.get(refused.code, 503),
            detail={
                "code": refused.code if refused.code in _GENRE_STATUS else "persistence"
            },
        ) from None
    except (ReviewWebError, ReviewApplicationError) as error:
        raise HTTPException(503, detail={"code": error.code}) from None


def _register_genre_routes(
    app: FastAPI,
    application: ReviewApplication,
    session_cookie: APIKeyCookie,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    """Library → Genres: one library's genre list and the owner's changes (#1347)."""
    refusals = (401, 404, 422, 503)

    @app.get(
        "/api/v1/library/genres",
        response_model=_GenreListResponse,
        responses={status: {"model": _ErrorResponse} for status in refusals},
    )
    async def library_genres(
        request: Request,
        library: str | None = Query(default=None, min_length=1, max_length=512),
        ml_session: str | None = Security(session_cookie),
    ) -> _GenreListResponse | Response:
        """One library's genres, names and unknown names; the first by label
        when none is named."""
        _closed_query(request, ("library",))

        def read(check_active: Callable[[], None]) -> _GenreListResponse:
            _require_session(application, ml_session)
            return _GenreListResponse.model_validate(
                _genre_call(
                    lambda: application.genre_list(library, check_active=check_active)
                )
            )

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/library/genres/unknown",
        response_model=_GenreUnknownResponse,
        responses={status: {"model": _ErrorResponse} for status in (*refusals, 409)},
    )
    async def library_genre_unknown(
        request: Request,
        library: str = Query(min_length=1, max_length=512),
        cursor: str | None = Query(default=None, max_length=128),
        name: str | None = Query(default=None, pattern=r"^[0-9a-f]{64}$"),
        ml_session: str | None = Security(session_cookie),
    ) -> _GenreUnknownResponse | Response:
        """A page of unknown names, or one exact name by its opaque token."""
        _closed_query(request, ("library", "cursor", "name"))

        def read(check_active: Callable[[], None]) -> _GenreUnknownResponse:
            _require_session(application, ml_session)
            return _GenreUnknownResponse.model_validate(
                _genre_call(
                    lambda: application.genre_unknown(
                        library, cursor, name=name, check_active=check_active
                    )
                )
            )

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/library/genres/search",
        response_model=_GenreSearchResponse,
        responses={status: {"model": _ErrorResponse} for status in refusals},
    )
    async def library_genre_search(
        request: Request,
        library: str = Query(min_length=1, max_length=512),
        q: str = Query(min_length=1, max_length=2048),
        ml_session: str | None = Security(session_cookie),
    ) -> _GenreSearchResponse | Response:
        """Genres and names whose folded name holds the folded query."""
        _closed_query(request, ("library", "q"))

        def read(check_active: Callable[[], None]) -> _GenreSearchResponse:
            _require_session(application, ml_session)
            return _GenreSearchResponse.model_validate(
                _genre_call(
                    lambda: application.genre_search(
                        library, q, check_active=check_active
                    )
                )
            )

        return await _browse_response(request, read)

    @app.get(
        "/api/v1/library/genres/works",
        response_model=_GenreWorksResponse,
        responses={status: {"model": _ErrorResponse} for status in refusals},
    )
    async def library_genre_works(
        request: Request,
        library: str = Query(min_length=1, max_length=512),
        name: str = Query(pattern=r"^[0-9a-f]{64}$"),
        page: int = Query(default=1, ge=1, le=1_000_000),
        ml_session: str | None = Security(session_cookie),
    ) -> _GenreWorksResponse | Response:
        """Four works per page holding a name, with any Apply offer on page one."""
        _closed_query(request, ("library", "name", "page"))

        def read(check_active: Callable[[], None]) -> _GenreWorksResponse:
            _require_session(application, ml_session)
            return _GenreWorksResponse.model_validate(
                _genre_call(
                    lambda: application.genre_works(
                        library, name, page=page, check_active=check_active
                    )
                )
            )

        return await _browse_response(request, read)

    @app.post(
        "/api/v1/library/genres/changes",
        response_model=_GenreListChangeResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 413, 422, 503)
        },
    )
    def change_genre_list(
        payload: _GenreListChangeRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
        idempotency_key: str = Header(min_length=16, max_length=128),
    ) -> _GenreListChangeResponse:
        """Keep one change to a library's genre list; nothing is written to a work."""
        _require_session(application, ml_session, x_csrf_token)
        return _GenreListChangeResponse.model_validate(
            _genre_call(
                lambda: application.change_genre_list(
                    GenreListChangeRequest(
                        library=payload.library,
                        revision=payload.revision,
                        change=payload.change,
                        name=payload.name,
                        name_token=payload.name_token,
                        genre_id=payload.genre_id,
                        genres=None
                        if payload.genres is None
                        else tuple(payload.genres),
                        replace=payload.replace,
                    ),
                    idempotency_key,
                )
            )
        )

    @app.post(
        "/api/v1/library/genres/apply",
        response_model=_GenreApplyResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 413, 422, 503)
        },
    )
    def apply_genre_answer(
        payload: _GenreApplyRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
        idempotency_key: str = Header(min_length=16, max_length=128),
    ) -> _GenreApplyResponse:
        """Write the owner's answer for a name to the works one press listed,
        as one ordinary owner decision each; pinned works and works the owner
        changed are skipped and counted (#1347)."""
        _require_session(application, ml_session, x_csrf_token)
        return _GenreApplyResponse.model_validate(
            _genre_call(
                lambda: application.apply_genre_answer(
                    GenreAnswerRequest(
                        library=payload.library,
                        revision=payload.revision,
                        name_token=payload.name_token,
                        group_digest=payload.group_digest,
                        works=tuple(
                            (work.connection, work.item_id, work.review_case_id)
                            for work in payload.works
                        ),
                    ),
                    idempotency_key,
                )
            )
        )

    @app.post(
        "/api/v1/library/genres/applications/{application_id}/retry",
        response_model=_GenreApplyResponse,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 404, 409, 422, 503)
        },
    )
    def retry_genre_answer(
        application_id: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> _GenreApplyResponse:
        """Try once more the writes of one press that stopped because
        Audiobookshelf did not answer."""
        _require_session(application, ml_session, x_csrf_token)
        if re.fullmatch(r"[0-9a-f]{64}", application_id) is None:
            raise HTTPException(404, detail={"code": "not_found"})
        return _GenreApplyResponse.model_validate(
            _genre_call(lambda: application.retry_genre_answer(application_id))
        )


def _register_upgrade_notice_routes(
    app: FastAPI,
    application: ReviewApplication,
    session_cookie: APIKeyCookie,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    """The notice after an upgrade, and its one dismissal (#2039)."""
    sessions = application

    @app.get(
        "/api/v1/upgrade-notice",
        response_model=_UpgradeNoticeResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def upgrade_notice(
        ml_session: str | None = Security(session_cookie),
    ) -> _UpgradeNoticeResponse:
        _require_session(sessions, ml_session)
        try:
            notice = application.upgrade_notice()
        except Exception:
            raise HTTPException(503, detail={"code": "persistence"}) from None
        return _UpgradeNoticeResponse.model_validate(
            {"notice": None if notice is None else notice.to_data()}
        )

    @app.post(
        "/api/v1/upgrade-notice/{regeneration_id}/dismiss",
        status_code=204,
        responses={
            status: {"model": _ErrorResponse} for status in (401, 403, 409, 422, 503)
        },
    )
    def dismiss_upgrade_notice(
        regeneration_id: str,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            application.dismiss_upgrade_notice(regeneration_id)
        except ReviewApplicationError as error:
            if error.code == "stale":
                raise HTTPException(409, detail={"code": "stale"}) from None
            raise HTTPException(503, detail={"code": "persistence"}) from None
        except Exception:
            raise HTTPException(503, detail={"code": "persistence"}) from None
        return Response(status_code=204)


def _register_restore_point_routes(
    app: FastAPI,
    application: ReviewApplication,
    session_cookie: APIKeyCookie,
    authenticated_session_cookie: _SessionDependency,
) -> None:
    """Whether a restore point is kept, and its delete from Settings (#2164)."""
    sessions = application

    @app.get(
        "/api/v1/restore-point",
        response_model=_RestorePointResponse,
        responses={status: {"model": _ErrorResponse} for status in (401, 503)},
    )
    def restore_point(
        ml_session: str | None = Security(session_cookie),
    ) -> _RestorePointResponse:
        _require_session(sessions, ml_session)
        try:
            revision, deletes_at = application.restore_point()
        except Exception:
            raise HTTPException(503, detail={"code": "unavailable"}) from None
        return _RestorePointResponse(revision=revision, deletes_at=deletes_at)

    @app.delete(
        "/api/v1/restore-point",
        status_code=204,
        responses={
            status: {"model": _ErrorResponse}
            for status in (401, 403, 409, 413, 422, 503)
        },
    )
    def delete_restore_point(
        request: _RestorePointDeleteRequest,
        ml_session: str = Depends(authenticated_session_cookie),
        x_csrf_token: str = Header(),
    ) -> Response:
        _require_session(sessions, ml_session, x_csrf_token)
        try:
            # Deleted and none kept are both done: a second press is the same.
            application.delete_restore_point(request.expected_revision)
        except ReviewApplicationError as error:
            if error.code in {"restore_point_changed", "restore_point_unsafe"}:
                raise HTTPException(409, detail={"code": error.code}) from None
            raise HTTPException(503, detail={"code": "unavailable"}) from None
        except Exception:
            raise HTTPException(503, detail={"code": "unavailable"}) from None
        return Response(status_code=204)


def _register_live_update_route(
    app: FastAPI,
    application: ReviewApplication,
    configuration: ReviewWebConfiguration,
    session_cookie: APIKeyCookie,
) -> None:
    """One authenticated multiplexed invalidation stream per tab.

    It is deliberately a single endpoint rather than one per surface: a browser
    holds few connections, and every surface here invalidates on the same total
    order, so a second stream would buy nothing and cost a second thing to
    authenticate, bound and shut down.

    Authentication is the session cookie every other read already uses --
    `EventSource` cannot set headers, and no new mechanism was needed for a GET.
    A cross-origin subscribe is refused here as well as by the shared trust
    boundary, because a stream is the one read whose response keeps arriving
    after the check that admitted it (#641).
    """
    sessions = application

    @app.get(
        "/api/v1/updates",
        # Published like every other `/api/v1` read. OpenAPI cannot describe the
        # event grammar of a `text/event-stream` body, so the contract states
        # the media type and the frame shape in prose; leaving the endpoint out
        # entirely would have hidden a route a client has to know exists.
        response_class=Response,
        responses={
            200: {
                "content": {"text/event-stream": {}},
                "description": (
                    "An ordered stream of invalidation events. Each frame "
                    "carries an `id` of `<epoch>-<sequence>`, an `event` naming "
                    "the topic, and a `data` object of exactly `sequence`, "
                    "`subject` and `topic`. An event says what changed, never "
                    "what it changed to: the reader refetches the authoritative "
                    "answer over this same API. Reconnection is the browser's "
                    "own, presenting the last identity as `Last-Event-ID`; a "
                    "first subscribe may present the position its page was "
                    "served at as `after`. An identity from a previous process "
                    "is answered with a `resync` event rather than a position "
                    "in this order."
                ),
            },
            401: {"model": _ErrorResponse},
        },
        summary="Subscribe to ordered invalidation for this session",
        # Described rather than declared as dependencies: a `Header` or `Query`
        # parameter would make this the only read whose contract carries a
        # validation error envelope, and the browser sets the header itself on
        # its own reconnect. An unreadable value is answered with a resync, not
        # a 422.
        openapi_extra={
            "parameters": [
                {
                    "description": (
                        "The last frame identity this reader saw, presented by "
                        "the browser's own reconnect. An identity from another "
                        "process, or one past the retained order, is answered "
                        "with a `resync` event."
                    ),
                    "in": "header",
                    "name": "last-event-id",
                    "required": False,
                    "schema": {"maxLength": 64, "type": "string"},
                },
                {
                    "description": (
                        "The position the page was served at, presented by a "
                        "first subscribe and read only when `Last-Event-ID` is "
                        "absent. A position from another process, one past the "
                        "retained order, or an unreadable value is answered with "
                        "a `resync` event."
                    ),
                    "in": "query",
                    "name": "after",
                    "required": False,
                    "schema": {"maxLength": 64, "type": "string"},
                },
            ]
        },
    )
    async def live_updates(
        request: Request,
        ml_session: str | None = Security(session_cookie),
    ) -> Response:
        # The browser's own reconnect names its last frame; only a first
        # subscribe, which has none, names the position its page was served at.
        last_event_id = request.headers.get(
            "last-event-id", request.query_params.get("after")
        )
        _require_session(sessions, ml_session)
        assert ml_session is not None
        origin = request.headers.get("origin")
        if origin is not None and origin != configuration.canonical_origin:
            raise HTTPException(403, detail={"code": "origin"})
        # Only the workspace's own EventSource subscribes. A navigation from
        # another site carries no Origin, and would otherwise hold one of the
        # channel's few subscriber places for as long as its tab stays open.
        # A navigation never asks for an event stream, also where the browser
        # sends no Sec-Fetch-Site (plain HTTP).
        _refuse_other_site(request)
        if not _accepts_event_stream(request):
            raise HTTPException(403, detail={"code": "origin"})
        channel = application.updates
        try:
            subscription = channel.subscribe(
                live_stream.last_event_position(last_event_id, channel.epoch)
            )
        except LiveUpdateCapacityError:
            raise HTTPException(503, detail={"code": "capacity"}) from None

        def still_authenticated() -> bool:
            try:
                sessions.authenticate(ml_session)
            except ReviewWebError:
                return False
            return True

        return _LiveUpdateStreamingResponse(
            live_stream.stream_frames(
                subscription,
                channel.epoch,
                still_authenticated=still_authenticated,
            ),
            subscription,
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )


def _register_html_routes(
    app: FastAPI,
    application: ReviewApplication,
    session_cookie: APIKeyCookie,
    browser_csrf: Callable[[str], str],
    asset_loader: ReactAssetLoader,
) -> None:
    sessions = application

    def shell_response(request: Request, ml_session: str | None) -> _ShellResponse:
        try:
            _require_session(sessions, ml_session)
        except HTTPException as error:
            if error.status_code == 401:
                return RedirectResponse(url=_sign_in_location(request), status_code=303)
            raise
        assert ml_session is not None
        bundle = asset_loader.load()
        if isinstance(bundle, ReactAssetRecovery):
            return _react_asset_recovery_response()
        # The live-update position this shell is served at, sampled after the
        # session check so only an owner's page names one. Every publisher
        # announces after its commit, so a change this page's first reads can
        # miss is announced past this position, and the first subscribe that
        # presents it is answered exactly rather than with a resync (#2117).
        # The page is no-store; an older position only replays more frames.
        channel = application.updates
        live_position = f"{channel.epoch}-{channel.sequence}"
        try:
            return HTMLResponse(
                bundle.shell_html(browser_csrf(ml_session), live_position)
            )
        except (OSError, ReactAssetError):
            return _react_asset_recovery_response()

    @app.get("/", include_in_schema=False)
    def root_page(ml_session: str | None = Cookie(default=None)) -> RedirectResponse:
        try:
            _require_session(sessions, ml_session)
        except HTTPException as error:
            if error.status_code == 401:
                return RedirectResponse(url="/login", status_code=303)
            raise
        return RedirectResponse(url=_DEFAULT_RETURN_PATH, status_code=303)

    @app.get("/login", include_in_schema=False)
    def login_page(next: str | None = None) -> HTMLResponse:
        return HTMLResponse(review_frontend.login_html(_return_path(next)))

    @app.get("/assets/login.css", include_in_schema=False)
    def login_css() -> Response:
        # Sign-in uses the workspace's own Inter faces when the build has them.
        bundle = asset_loader.load()
        faces = (
            ""
            if isinstance(bundle, ReactAssetRecovery)
            else review_frontend.inter_font_faces(
                asset.path for asset in bundle.assets if asset.kind == "font"
            )
        )
        return Response(faces + review_frontend.LOGIN_CSS, media_type="text/css")

    @app.get("/assets/login.js", include_in_schema=False)
    def login_js() -> Response:
        return Response(review_frontend.LOGIN_JS, media_type="text/javascript")

    @app.get("/assets/theme.js", include_in_schema=False)
    def theme_js() -> Response:
        return Response(review_frontend.THEME_JS, media_type="text/javascript")

    review_frontend.add_start_assets(app)

    @app.get("/review/{review_case_id}", include_in_schema=False)
    def review_page(
        request: Request,
        review_case_id: str,
        ml_session: str | None = Cookie(default=None),
    ) -> Response:
        return shell_response(request, ml_session)

    @app.get("/library", include_in_schema=False)
    def library_page(
        request: Request,
        ml_session: str | None = Cookie(default=None),
    ) -> Response:
        return shell_response(request, ml_session)

    @app.get("/attention", include_in_schema=False)
    def attention_page() -> RedirectResponse:
        # The standalone Attention page was retired for Library's attention
        # rail (#700). A bookmark lands on Library with that rail open; the
        # target is fixed, so nothing from the request can redirect elsewhere.
        return RedirectResponse(url=_RETIRED_ATTENTION_PATH, status_code=308)

    @app.get("/settings", include_in_schema=False)
    def settings_page(
        request: Request,
        ml_session: str | None = Cookie(default=None),
    ) -> Response:
        return shell_response(request, ml_session)

    @app.get("/policy", include_in_schema=False)
    def policy_page(
        request: Request,
        ml_session: str | None = Cookie(default=None),
    ) -> Response:
        return shell_response(request, ml_session)

    @app.get("/activity", include_in_schema=False)
    def activity_page(
        request: Request,
        ml_session: str | None = Cookie(default=None),
    ) -> Response:
        return shell_response(request, ml_session)

    @app.get("/assets/review-app/{asset_path:path}", include_in_schema=False)
    def react_asset(asset_path: str, request: Request) -> Response:
        bundle = asset_loader.load()
        if isinstance(bundle, ReactAssetRecovery):
            return _react_asset_recovery_response()
        selected = next(
            (asset for asset in bundle.assets if asset.path == asset_path), None
        )
        if selected is None or selected.kind not in _REACT_ASSET_MEDIA_TYPES:
            raise HTTPException(404, detail={"code": "asset_not_found"})
        try:
            served, payload = bundle.negotiate(
                asset_path, request.headers.get("accept-encoding", "")
            )
        except (OSError, ReactAssetError):
            return _react_asset_recovery_response()
        # Paths are content hashed, so a new build never reuses one.
        headers = {
            "Cache-Control": _IMMUTABLE_CACHE,
            "ETag": f'"{served.sha256}"',
            "Vary": "Accept-Encoding",
        }
        tags = {
            tag.strip().removeprefix("W/")
            for tag in request.headers.get("if-none-match", "").split(",")
        }
        # RFC 9110 13.1.2: `*` matches because the selected representation exists.
        if "*" in tags or headers["ETag"] in tags:
            return Response(status_code=304, headers=headers)
        if served.path != asset_path:
            headers["Content-Encoding"] = served.kind
        return Response(
            payload, media_type=_REACT_ASSET_MEDIA_TYPES[selected.kind], headers=headers
        )


def _react_asset_recovery_response() -> HTMLResponse:
    return HTMLResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        "<title>Mechanical Librarian could not be loaded</title></head><body>"
        "<main><h1>Mechanical Librarian could not be loaded</h1>"
        "<p>The page files are missing or do not match this version. "
        "Rebuild the image, then restart the container.</p>"
        "</main></body></html>",
        status_code=503,
    )


OwnerPasswordBinding: TypeAlias = tuple[
    Callable[[str], bool], Callable[[str], str], Callable[[str], str]
]


def load_owner_password_binding(path: Path) -> OwnerPasswordBinding:
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    if not getattr(os, "O_NOFOLLOW", 0):
        raise ReviewWebError("password_hash")
    descriptor = os.open(path, flags)
    try:
        information = os.fstat(descriptor)
        if not stat.S_ISREG(information.st_mode) or information.st_mode & 0o077:
            raise ReviewWebError("password_hash")
        payload = os.read(descriptor, 1025)
    finally:
        os.close(descriptor)
    try:
        encoded = payload.decode("utf-8", "strict").strip()
        if not encoded or len(payload) > 1024 or "\n" in encoded or "\r" in encoded:
            raise ValueError
    except (UnicodeError, ValueError, InvalidHashError) as error:
        raise ReviewWebError("password_hash") from error

    return owner_password_binding(encoded)


def load_owner_password_verifier(path: Path) -> Callable[[str], bool]:
    return load_owner_password_binding(path)[0]


def owner_password_verifier(encoded: str) -> Callable[[str], bool]:
    return owner_password_binding(encoded)[0]


def owner_password_binding(encoded: str) -> OwnerPasswordBinding:
    """Bind the verifier, its session lookup and its login-client key.

    Both digests are HMAC-SHA-256 keyed by the exact encoded verifier under
    their own domain, so replacing the verifier invalidates both, and a client
    key can never equal a session lookup.
    """
    try:
        if not encoded.startswith("$argon2id$") or PasswordHasher().check_needs_rehash(
            encoded
        ):
            raise ValueError
    except (ValueError, InvalidHashError) as error:
        raise ReviewWebError("password_hash") from error

    def verify(password: str) -> bool:
        try:
            return PasswordHasher().verify(encoded, password)
        except (VerificationError, InvalidHashError):
            return False

    def session_digest(token: str) -> str:
        return hmac.new(
            encoded.encode("utf-8"),
            b"mechanical-librarian.owner-session.v1\0" + token.encode("ascii"),
            hashlib.sha256,
        ).hexdigest()

    def client_digest(identity: str) -> str:
        return hmac.new(
            encoded.encode("utf-8"),
            b"mechanical-librarian.login-client.v1\0" + identity.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    return verify, session_digest, client_digest


class _StoreOwnerCredential:
    """One encoded owner verifier and the binding derived from it."""

    __slots__ = ("_binding", "encoded")

    def __init__(self, encoded: str) -> None:
        self._binding = owner_password_binding(encoded)
        self.encoded = encoded

    def verify(self, password: str) -> bool:
        return self._binding[0](password)

    def session_digest(self, token: str) -> str:
        return self._binding[1](token)

    def client_digest(self, identity: str) -> str:
        return self._binding[2](identity)


class StoreOwnerPassword:
    """The live owner verifier of a store deployment, shared by its generations.

    Every store generation in one process reads the verifier here, so a
    password change takes effect in all of them at once, and no Settings
    cutover can bring back a verifier it composed before the change. The first
    generation seeds it from the stored verifier; after that only ``adopt``
    moves it, and only once the store has committed the replacement.
    """

    def __init__(self, store: OwnerVerifierStore) -> None:
        self._store = store
        # Re-entrant, because ``adopt`` takes it again inside ``exclusive``.
        self._lock = threading.RLock()
        self._current: _StoreOwnerCredential | None = None

    def seed(self, encoded: str) -> None:
        with self._lock:
            if self._current is None:
                self._current = _StoreOwnerCredential(encoded)

    def current(self) -> _StoreOwnerCredential:
        current = self._current
        if current is None:
            raise ReviewWebError("password_hash")
        return current

    def verify(self, password: str) -> bool:
        return self.current().verify(password)

    def session_digest(self, token: str) -> str:
        return self.current().session_digest(token)

    def client_digest(self, identity: str) -> str:
        return self.current().client_digest(identity)

    def successor(self, password: str) -> _StoreOwnerCredential:
        return _StoreOwnerCredential(PasswordHasher().hash(password))

    def exclusive(self) -> AbstractContextManager[bool]:
        return self._lock

    def adopt(
        self,
        expected: OwnerCredential,
        successor: OwnerCredential,
        committed: Callable[[], None] | None = None,
    ) -> bool:
        """Commit ``successor`` and swap to it, only while ``expected`` is live.

        ``committed`` runs after the commit and before the swap, still under
        the lock: until the swap no request is checked against the successor,
        so no session of its own can exist for ``committed`` to remove. The
        swap follows whatever ``committed`` does.
        """
        if (
            type(expected) is not _StoreOwnerCredential
            or type(successor) is not _StoreOwnerCredential
        ):
            raise TypeError("owner credential was not issued here")
        with self._lock:
            if self._current is not expected or not self._store.replace_owner_verifier(
                expected.encoded, successor.encoded
            ):
                return False
            try:
                if committed is not None:
                    committed()
            finally:
                self._current = successor
            return True


# The one key every client the server cannot resolve shares: no peer, or a
# trusted proxy that did not append exactly one parseable address. It is
# throttled like any client and, lacking the ``client:`` prefix, can never
# equal a resolved client's identity (#1384).
_UNRESOLVED_CLIENT = "unresolved"


def _address_identity(address: str) -> str | None:
    """Name the client an address belongs to, or ``None`` when it is no address.

    One host on an ordinary IPv6 network holds a whole /64, so an IPv6 client
    is its /64 rather than each address it can mint. An IPv4-mapped IPv6
    address is its IPv4 address, and an IPv4 client is that one address.
    """
    try:
        parsed = ip_address(address)
    except ValueError:
        return None
    if type(parsed) is IPv6Address:
        if parsed.ipv4_mapped is None:
            prefix = int(parsed) >> 64 << 64
            return f"client:{IPv6Network((prefix, 64))}"
        parsed = parsed.ipv4_mapped
    return f"client:{parsed}"


def client_identity(request: Request, trusted_proxy_ips: tuple[str, ...]) -> str:
    """Resolve the sign-in client from the transport, never from its own claim.

    An untrusted peer is its socket address, and any ``X-Forwarded-For`` it
    sends is ignored. A trusted proxy is the address it appended: the
    rightmost entry of its single ``X-Forwarded-For`` line, which must parse
    as an IP address. Either address names its client as ``_address_identity``
    states. The result is an identity, not a log value; callers pass it
    straight to the keyed digest.
    """
    peer = None if request.client is None else request.client.host
    if peer is None:
        return _UNRESOLVED_CLIENT
    if peer not in trusted_proxy_ips:
        # A socket peer is always an address; an in-process test transport's
        # named peer stays its own client rather than collapsing into the
        # shared key.
        return _address_identity(peer) or f"client:{peer}"
    forwarded = request.headers.getlist("x-forwarded-for")
    if len(forwarded) != 1:
        return _UNRESOLVED_CLIENT
    return (
        _address_identity(forwarded[0].rsplit(",", 1)[-1].strip()) or _UNRESOLVED_CLIENT
    )


def _request_matches_origin(
    request: Request,
    canonical_origin: str,
    trusted_proxy_ips: tuple[str, ...],
    *,
    require_forwarding: bool,
) -> bool:
    headers = request.headers
    if len(headers.getlist("host")) != 1 or headers.getlist("forwarded"):
        return False
    host = headers["host"]
    scheme = request.url.scheme
    forwarded_hosts = headers.getlist("x-forwarded-host")
    forwarded_protos = headers.getlist("x-forwarded-proto")
    if forwarded_hosts or forwarded_protos:
        peer = None if request.client is None else request.client.host
        if (
            peer not in trusted_proxy_ips
            or len(forwarded_hosts) != 1
            or len(forwarded_protos) != 1
            or "," in forwarded_hosts[0]
            or forwarded_protos[0] not in {"http", "https"}
        ):
            return False
        host, scheme = forwarded_hosts[0], forwarded_protos[0]
    elif require_forwarding:
        return False
    expected = urlsplit(canonical_origin)
    return scheme == expected.scheme and host == expected.netloc


def _require_session(
    sessions: ReviewApplication,
    session_token: str | None,
    csrf_token: str | None = None,
) -> str:
    if session_token is None:
        raise HTTPException(401, detail={"code": "unauthorized"})
    authenticated = _OWNER_SESSION_AUTHENTICATED.get()
    try:
        actor = sessions.authenticate(session_token, csrf_token)
    except ReviewWebError as error:
        status = 403 if error.code == "csrf" else 401
        if error.code == "csrf" and authenticated is not None:
            # `csrf` is raised only after the session itself authenticated.
            authenticated[0] = True
        raise HTTPException(status, detail={"code": error.code}) from None
    if authenticated is not None:
        authenticated[0] = True
    return actor


def _require_case_id(value: str) -> None:
    if _CASE_ID.fullmatch(value) is None:
        raise HTTPException(404, detail={"code": "not_found"})


def _case_call(call: Callable[[], _Result]) -> _Result:
    try:
        return call()
    except (ReviewWebError, ReviewApplicationError) as error:
        status = {
            "request": 400,
            "stale": 409,
            "already_decided": 409,
        }.get(error.code, 404)
        raise HTTPException(status, detail={"code": error.code}) from None


def _closed_query(request: Request, names: tuple[str, ...]) -> None:
    """Refuse a query parameter these routes do not name, or one named twice.

    The Names routes take closed parameters only, so a name's text can never
    reach them as a parameter (#1522).
    """
    keys = [key for key, _ in request.query_params.multi_items()]
    if len(keys) != len(set(keys)) or not set(keys) <= set(names):
        raise HTTPException(422, detail={"code": "invalid"})


def _query_call(call: Callable[[], _Result]) -> _Result:
    try:
        return call()
    # A closing application refuses admission with the application's error, so
    # it answers 503 as a storage fault does rather than escaping as a 500.
    except (ReviewWebError, ReviewApplicationError) as error:
        status = 400 if error.code == "request" else 503
        raise HTTPException(status, detail={"code": error.code}) from None


def _report_call(call: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return call()
    except ReviewWebError as error:
        status = {"request": 400, "missing": 404}.get(error.code, 503)
        raise HTTPException(status, detail={"code": error.code}) from None


def _decision_call(call: Callable[[], dict[str, object]]) -> dict[str, object]:
    try:
        return call()
    except (ReviewWebError, ReviewApplicationError) as error:
        status = {
            "stale": 409,
            "already_decided": 409,
            "idempotency_conflict": 409,
            "invalid": 422,
            "invalid_selection": 422,
            "invalid_choice": 422,
            "cover_consideration_required": 422,
            "not_found": 404,
            "unsupported": 422,
            "persistence": 503,
            "owner_value_invalid": 422,
            "owner_value_required": 422,
            "owner_value_unchanged": 422,
            "nothing_to_withdraw": 409,
            "automatic_hold": 409,
            "decision_written": 409,
            "pin_change_waiting": 409,
            "already_pinned": 409,
            # The owner's answer to the field changed since the page that
            # pins it was read (#3017).
            "answer_changed": 409,
            "not_pinned": 409,
            "pinned": 409,
            # Distinct from `stale`: the case stands, its field's offer moved
            # (#1355).
            "offer_changed": 409,
            # The book link changed since the case's report (#1477 Q6).
            "link_changed": 409,
            # The library's genre list reads a genres question differently
            # since its case was prepared (#1347).
            "genre_list_changed": 409,
            # A keep of a description whose formatting can't be written back
            # (#1424).
            "restore_unavailable": 409,
        }.get(error.code, 503)
        reason = getattr(error, "reason", None)
        raise HTTPException(
            status,
            detail={
                "code": error.code,
                **(
                    {"reason": reason}
                    if error.code == "offer_changed" and type(reason) is str
                    else {}
                ),
            },
        ) from None


def _error(
    status_code: int,
    code: str,
    managed_by_file: Literal["/data/config.json"] | None = None,
    reason: str | None = None,
) -> JSONResponse:
    return JSONResponse(
        {
            "error": {
                "code": code,
                **({"managed_by_file": managed_by_file} if managed_by_file else {}),
                **({"reason": reason} if reason else {}),
            },
            "schema_version": "review-error-v1",
        },
        status_code=status_code,
    )


def _secured_error(status_code: int, code: str, *, hsts: bool) -> JSONResponse:
    response = _error(status_code, code)
    _set_security_headers(response, hsts=hsts)
    return response


def _set_security_headers(response: Response, *, hsts: bool) -> None:
    # Only a route serving content-addressed bytes may opt out of no-store.
    if response.headers.get("Cache-Control") != _IMMUTABLE_CACHE:
        response.headers["Cache-Control"] = "no-store, private"
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    )
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    if hsts:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
