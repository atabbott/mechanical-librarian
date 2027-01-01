"""What the direct Anthropic and OpenAI adapters share (ADR-0109 s4).

Each mirrors the OpenRouter adapter's boundary: one fixed origin through the
bounded transport, one attempt, strict structured output with the lab's
schema rendering, the lowest effort the model accepts, the same output
ceilings, images inline as base64 after the text, and a model lookup as the
key check. A subclass names its origin, headers, request body, reply
reading, model lookup path and the refusals its error bodies document; the
four tasks are the same for both labs.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import ClassVar

import httpx

from mechanical_librarian.adapters.reviewers.schema_subset import (
    SchemaSubset,
    render_schema,
)
from mechanical_librarian.adapters.reviewers.transport import BoundedTransport
from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewRequest,
    admit_cover_review_request,
    canonical_json,
    unique_json_object,
)
from mechanical_librarian.application.cover_observation import cover_envelope
from mechanical_librarian.application.cover_taste_contract import (
    AdmittedTasteBuildRequest,
    TasteBuildReply,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeReply,
)
from mechanical_librarian.application.reviewer_contracts import (
    LAB_OUTPUT_TOKENS,
    OpenRouterFailure,
    OpenRouterReviewerError,
    QuestionCharge,
    lab_profile,
)
from mechanical_librarian.application.reviewer_model_families import (
    ModelFamilyEntry,
    model_entry,
)
from mechanical_librarian.application.reviewer_spending import (
    LabUsage,
    image_tokens,
    lab_cost,
    lab_worst_case,
    prompt_bytes,
)
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
    DescriptionAdviceInput,
    DescriptionAdviceOutput,
)
from mechanical_librarian.domain.reviewer_access import LabEngine, ReviewerTask

# The reply envelope: the 8,192-token ceiling bounds the text itself (checked
# at 64 KiB); the margin covers JSON escaping and the lab's envelope.
_MAX_REPLY = 1_048_576
_MAX_REPLY_TEXT = 65_536
_MAX_MODEL_RESPONSE = 65_536
# The most of a refusal's body a lab's recogniser reads (#2279).
_MAX_REFUSAL = 8_192
# One taste build sends up to 100 images; its completion gets OpenRouter's
# longer bound.
_TASTE_SECONDS = 300.0
# (media type, bytes) of each image, in packet order.
Images = tuple[tuple[str, bytes], ...]
# The most tokens of one kind a reply's usage may report.
_MAX_TOKENS = 100_000_000


def token_count(value: object, *, optional: bool = False) -> int | None:
    """A bounded token count from a reply's usage; an `optional` one may be
    absent or null, read as 0. Anything else, a boolean included, is None."""
    if value is None and optional:
        return 0
    return value if type(value) is int and 0 <= value <= _MAX_TOKENS else None


class LabReviewer:
    """One lab's adapter for one pinned model of the family table."""

    engine: ClassVar[LabEngine]
    origin: ClassVar[str]
    completion_path: ClassVar[str]
    schema_subset: ClassVar[SchemaSubset]

    def __init__(
        self,
        api_key: str,
        model: str,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        if type(api_key) is not str or not api_key or api_key.strip() != api_key:
            raise OpenRouterReviewerError("invalid_key")
        entry = model_entry(self.engine, model) if type(model) is str else None
        if entry is None:
            raise OpenRouterReviewerError("model_unavailable")
        self._entry: ModelFamilyEntry = entry
        self._model = entry.model
        self._http = BoundedTransport(
            self.origin,
            self.headers(api_key),
            transport=transport,
            timeout_seconds=timeout_seconds,
            refusal=(_MAX_REFUSAL, self.refusal),
        )

    # --- What each lab defines ------------------------------------------------

    @staticmethod
    def headers(api_key: str) -> dict[str, str]:
        raise NotImplementedError

    def model_path(self) -> str:
        raise NotImplementedError

    @staticmethod
    def refusal(status: int, body: bytes) -> OpenRouterFailure | None:
        """The lab's documented refusal this status and body name, if any;
        the lab's words never leave it (#2279)."""
        raise NotImplementedError

    def body(
        self,
        text: str,
        images: Images,
        max_tokens: int,
        schema_name: str,
        schema: object,
    ) -> dict[str, object]:
        raise NotImplementedError

    def reply_text(self, response: dict[str, object]) -> str | None:
        """The reply's one text, or None when it is unusable."""
        raise NotImplementedError

    @staticmethod
    def usage(response: dict[str, object]) -> LabUsage | None:
        """The tokens the reply's usage reports, or None when it reports
        none the table can price (ADR-0120)."""
        raise NotImplementedError

    # --- The shared boundary --------------------------------------------------

    def close(self) -> None:
        self._http.close()

    def check(self) -> None:
        """Confirm the key and that the model is available: one model lookup,
        no book data, not billed."""
        response = self._http.json_request(
            self.model_path(), _MAX_MODEL_RESPONSE, self._http.deadline()
        )
        if response.get("id") != self._model:
            raise OpenRouterReviewerError("model_unavailable")

    def _profile(self, profile: bytes, task: ReviewerTask) -> None:
        if profile != lab_profile(self.engine, self._model, task):
            raise OpenRouterReviewerError("profile_mismatch")

    def _request(
        self,
        text: str,
        images: Images,
        task: ReviewerTask,
        schema_name: str,
        schema: str,
    ) -> tuple[dict[str, object], int | None]:
        """The request body and its worst-case cost."""
        rendered = render_schema(json.loads(schema), self.schema_subset)
        output = LAB_OUTPUT_TOKENS[task]
        return (
            self.body(text, images, output, schema_name, rendered),
            self.worst_case(text, images, rendered, output),
        )

    def worst_case(
        self, text: str, images: Images, schema: object, output: int
    ) -> int | None:
        """The most the question may cost: one token for each byte of text
        and rendered schema, each image's most under the table's rule, and
        the task's whole output ceiling (ADR-0120)."""
        return lab_worst_case(
            self._entry,
            prompt_bytes(text, schema),
            sum(image_tokens(self._entry.image_tokens, data) for _, data in images),
            output,
        )

    def _cost(self, response: dict[str, object]) -> int | None:
        usage = self.usage(response)
        return None if usage is None else lab_cost(self._entry, usage)

    def _completion(
        self,
        request: tuple[dict[str, object], int | None],
        charge: QuestionCharge,
        sent: Callable[[], object] | None,
    ) -> str:
        """One completion whose unusable reply is a malformed response;
        `sent` runs once the question has gone to the lab."""
        body, worst_case = request
        response = self._http.completion(
            self.completion_path,
            _MAX_REPLY,
            self._http.deadline(),
            body,
            worst_case=worst_case,
            charge=charge,
            usage=self._cost,
            sent=sent,
        )
        text = self._usable(response)
        if text is None:
            raise OpenRouterReviewerError("malformed_response")
        return text

    def _usable(self, response: dict[str, object]) -> str | None:
        if response.get("model") != self._model:
            return None
        text = self.reply_text(response)
        if text is None:
            return None
        try:
            usable = len(text.encode("utf-8")) <= _MAX_REPLY_TEXT
        except UnicodeEncodeError:
            # Half of a surrogate pair is not text any caller can keep (#2584).
            return None
        return text if usable else None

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
    ) -> str:
        self._profile(profile, "cover_observation")
        try:
            instruction_text = instruction.decode("utf-8", "strict")
            packet_text = packet.decode("utf-8", "strict")
            schema_text = schema.decode("utf-8", "strict")
            json.loads(schema_text)
        except (UnicodeError, ValueError) as error:
            raise OpenRouterReviewerError("malformed_request") from error
        request = admit_cover_review_request(
            instruction_text, packet_text, schema_text, images
        )
        text = self._completion(
            self._request(
                instruction_text + "\nSealed packet:\n" + packet_text,
                tuple(("image/png", payload) for _, _, payload in images),
                "cover_observation",
                "cover_observation",
                schema_text,
            ),
            charge,
            sent,
        )
        try:
            result = json.loads(text, object_pairs_hook=unique_json_object)
            if type(result) is not dict:
                raise ValueError
            # Text that cannot be encoded is an unusable reply too (#2584).
            return cover_envelope(profile, request.digest, packet, images, result)
        except (ValueError, RecursionError) as error:
            raise OpenRouterReviewerError("malformed_response") from error

    def run_description(
        self,
        profile: bytes,
        instruction: bytes,
        packet: bytes,
        schema: bytes,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str:
        self._profile(profile, "description_rewrite")
        try:
            request = ContainedReviewRequest(
                instruction.decode("utf-8"),
                packet.decode("utf-8"),
                schema.decode("utf-8"),
            )
            if (
                request.instruction != DESCRIPTION_INSTRUCTION
                or request.output_schema != DESCRIPTION_OUTPUT_SCHEMA
            ):
                raise ValueError
            DescriptionAdviceInput.model_validate_json(request.input_document)
        except (ValueError, UnicodeError):
            raise OpenRouterReviewerError("malformed_request") from None
        text = self._completion(
            self._request(
                request.instruction
                + "\nSealed descriptions:\n"
                + request.input_document,
                (),
                "description_rewrite",
                "description_rewrite",
                request.output_schema,
            ),
            charge,
            sent,
        )
        try:
            result = DescriptionAdviceOutput.model_validate(
                json.loads(text, object_pairs_hook=unique_json_object)
            )
        except (ValueError, RecursionError):
            raise OpenRouterReviewerError("malformed_response") from None
        return canonical_json(
            {"request_sha256": request.digest, "result": result.model_dump()}
        )

    def run_taste_build(
        self,
        profile: bytes,
        request: AdmittedTasteBuildRequest,
        *,
        charge: QuestionCharge,
    ) -> TasteBuildReply:
        """One admitted taste build; a reply that is not one JSON object from
        the pinned model has no result (#1372 S7)."""
        self._profile(profile, "cover_taste_build")
        if type(request) is not AdmittedTasteBuildRequest:
            raise OpenRouterReviewerError("malformed_request")
        text, usage_reported = self._taste(
            request.instruction,
            request.packet_document,
            tuple(("image/jpeg", jpeg) for _, jpeg in request.images),
            "cover_taste_build",
            "cover_taste_profile",
            request.output_schema,
            charge=charge,
        )
        try:
            result = (
                None
                if text is None
                else json.loads(text, object_pairs_hook=unique_json_object)
            )
        except (ValueError, RecursionError):
            result = None
        return TasteBuildReply(result if type(result) is dict else None, usage_reported)

    def run_taste_judge(
        self,
        profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> TasteJudgeReply:
        """One admitted taste judgement and its reply text, admitted by the
        caller (#1372 PR 4, J4)."""
        self._profile(profile, "cover_taste_judge")
        if type(request) is not AdmittedTasteJudgeRequest:
            raise OpenRouterReviewerError("malformed_request")
        return TasteJudgeReply(
            *self._taste(
                request.instruction,
                request.packet_document,
                tuple(("image/png", png) for _, png in request.images),
                "cover_taste_judge",
                "cover_taste_verdict",
                request.output_schema,
                charge=charge,
                sent=sent,
            )
        )

    def _taste(
        self,
        instruction: str,
        packet_document: str,
        images: Images,
        task: ReviewerTask,
        schema_name: str,
        output_schema: str,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> tuple[str | None, bool]:
        """One taste completion: its text or None, and whether the lab
        reported usage. A completion that may have been charged without a
        readable answer raises `TasteChargeUnknownError`."""
        deadline = time.monotonic() + max(self._http.timeout_seconds, _TASTE_SECONDS)
        body, worst_case = self._request(
            instruction + "\nSealed packet:\n" + packet_document,
            images,
            task,
            schema_name,
            output_schema,
        )
        response = self._http.completion(
            self.completion_path,
            _MAX_REPLY,
            deadline,
            body,
            worst_case=worst_case,
            charge=charge,
            usage=self._cost,
            phase_seconds=_TASTE_SECONDS,
            sent=sent,
            taste=True,
        )
        # The lab answered: a reply that is not usable is an unusable reply,
        # never a provider failure.
        return self._usable(response), type(response.get("usage")) is dict


__all__ = ["Images", "LabReviewer", "token_count"]
