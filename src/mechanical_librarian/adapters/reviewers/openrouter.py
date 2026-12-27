"""Fixed-origin OpenRouter transport for the sealed cover-observation packet."""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Callable
from decimal import Decimal, InvalidOperation

import httpx

from mechanical_librarian.adapters.reviewers.transport import (
    BoundedTransport,
    error_object,
)
from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewRequest,
    admit_cover_review_request,
    canonical_json,
    unique_json_object,
)
from mechanical_librarian.application.cover_observation import cover_envelope
from mechanical_librarian.application.cover_taste_contract import (
    TASTE_OUTPUT_TOKENS,
    AdmittedTasteBuildRequest,
    TasteBuildReply,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    TASTE_JUDGE_OUTPUT_TOKENS,
    AdmittedTasteJudgeRequest,
    TasteJudgeReply,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterAccountStatus,
    OpenRouterFailure,
    OpenRouterReviewerError,
    QuestionCharge,
    openrouter_cover_profile,
    openrouter_profile,
    openrouter_taste_judge_profile,
    openrouter_taste_profile,
)
from mechanical_librarian.application.reviewer_spending import (
    CataloguePrices,
    catalogue_prices,
    max_price,
    nanodollars,
    openrouter_image_tokens,
    openrouter_worst_case,
    prompt_bytes,
)
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
    DescriptionAdviceInput,
    DescriptionAdviceOutput,
)
from mechanical_librarian.domain.reviewer_access import OpenRouterTaskSelection

_ORIGIN = "https://openrouter.ai"
_KEY_PATH = "/api/v1/key"
_MODELS_PATH = "/api/v1/models"
_CHAT_PATH = "/api/v1/chat/completions"
_MAX_KEY_RESPONSE = 65_536
# The catalogue grows with OpenRouter, so it has no total bound: it is read as
# one stream within the call deadline and only one entry is held at a time.
_MAX_CATALOGUE_ENTRY = 65_536
# A deliberate margin, not a strict derivation: one vision model's answer
# exceeded the former 131,072-byte cap on 2026-10-24, and 1 MiB is eight times
# that cap. The 8,192-token request bounds the content itself (checked at
# 64 KiB below); the margin covers JSON escaping, any returned reasoning and
# the provider envelope.
_MAX_CHAT_RESPONSE = 1_048_576
_MAX_ERROR_RESPONSE = 8_192
# The documented `limit_source` of a 402 or 403: the account's credit, a limit
# or budget set on the key or workspace, or an in-flight budget that frees up
# (#2279).
_LIMIT_SOURCES: dict[str, OpenRouterFailure] = {
    "openrouter_credits": "quota_exhausted",
    "openrouter_key_limit": "spend_limit_reached",
    "openrouter_guardrail_budget": "spend_limit_reached",
    "openrouter_workspace_budget": "spend_limit_reached",
    "openrouter_in_flight_budget": "rate_limited",
}
# One taste build sends up to 100 images and asks for up to 4,096 tokens, so
# its completion phase gets a longer bound than the 30-second default.
_TASTE_SECONDS = 300.0
# The most a reply may report one question cost, in dollars (ADR-0120).
_MAX_REPORTED_COST = 10_000
_STRUCTURE = re.compile(rb'[\[\]{},:"]')
_STRING_END = re.compile(rb'["\\]')


class OpenRouterReviewer:
    """Validate current account/model evidence and make exactly one model call."""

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
        self._api_key = api_key
        self._timeout_seconds = timeout_seconds
        self._model = OpenRouterTaskSelection(engine="openrouter", model=model).model
        self._http = BoundedTransport(
            _ORIGIN,
            {"Authorization": f"Bearer {api_key}"},
            transport=transport,
            timeout_seconds=timeout_seconds,
            refusal=(_MAX_ERROR_RESPONSE, _refusal),
            # Read through this module, so its clock is the one in force.
            monotonic=lambda: time.monotonic(),
        )
        # The one HTTP client, which a test swaps the transport of.
        self._client = self._http._client

    def close(self) -> None:
        self._http.close()

    def _deadline(self) -> float:
        # One budget per public call: the lookups and the completion share it.
        return self._http.deadline()

    def probe(self) -> OpenRouterAccountStatus:
        return self._probe_capabilities(self._deadline())[0]

    def probe_description(self) -> OpenRouterAccountStatus:
        return self._probe_capabilities(self._deadline(), description=True)[0]

    def _probe_capabilities(
        self, deadline: float, *, description: bool = False
    ) -> tuple[OpenRouterAccountStatus, bool, CataloguePrices | None]:
        """The account and model as the catalogue entry reads now, whether it
        takes reasoning, and the doubled prices a question's worst case is
        worked out at (ADR-0120)."""
        key = self._http.json_request(_KEY_PATH, _MAX_KEY_RESPONSE, deadline)
        data = key.get("data")
        if type(data) is not dict or type(data.get("is_free_tier")) is not bool:
            raise OpenRouterReviewerError("malformed_response")
        model = self._current_model(deadline)
        architecture = model.get("architecture")
        parameters = model.get("supported_parameters")
        if (
            type(architecture) is not dict
            or type(architecture.get("input_modalities")) is not list
            or type(architecture.get("output_modalities")) is not list
            or type(parameters) is not list
            or any(type(value) is not str for value in parameters)
            or any(
                type(value) is not str
                for value in (
                    *architecture["input_modalities"],
                    *architecture["output_modalities"],
                )
            )
        ):
            raise OpenRouterReviewerError("malformed_response")
        inputs = tuple(architecture["input_modalities"])
        outputs = tuple(architecture["output_modalities"])
        if ("text" if description else "image") not in inputs or "text" not in outputs:
            raise OpenRouterReviewerError("model_text_only")
        if "structured_outputs" not in parameters:
            raise OpenRouterReviewerError("model_unavailable")
        prices: list[str | None] = []
        pricing = model.get("pricing")
        for name in ("prompt", "completion", "request", "image"):
            value = pricing.get(name) if type(pricing) is dict else None
            try:
                if type(value) is not str or not 1 <= len(value) <= 40:
                    raise ValueError
                number = Decimal(value)
                if not number.is_finite() or not 0 <= number <= 1_000_000:
                    raise ValueError
            except (ValueError, InvalidOperation):
                if (
                    description
                    and name != "image"
                    and not (
                        name == "request"
                        and type(pricing) is dict
                        and name not in pricing
                    )
                ):
                    raise OpenRouterReviewerError("model_unavailable") from None
                value = None
            prices.append(value)
        return (
            OpenRouterAccountStatus(
                tier="free" if data["is_free_tier"] else "paid",
                model=self._model,
                input_modalities=inputs,
                output_modalities=outputs,
                structured_outputs=True,
                observed_at=int(time.time()),
                prompt_price=prices[0],
                completion_price=prices[1],
                request_price=prices[2],
                image_price=prices[3],
            ),
            "reasoning" in parameters,
            catalogue_prices(pricing),
        )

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
        deadline = self._deadline()
        if profile != openrouter_cover_profile(self._model):
            raise OpenRouterReviewerError("profile_mismatch")
        try:
            instruction_text = instruction.decode("utf-8", "strict")
            packet_text = packet.decode("utf-8", "strict")
            schema_text = schema.decode("utf-8", "strict")
            schema_value = json.loads(schema_text)
        except (UnicodeError, ValueError, json.JSONDecodeError) as error:
            raise OpenRouterReviewerError("malformed_request") from error
        request = admit_cover_review_request(
            instruction_text, packet_text, schema_text, images
        )
        _status, reasoning_supported, prices = self._probe_capabilities(deadline)
        text = instruction_text + "\nSealed packet:\n" + packet_text
        content: list[dict[str, object]] = [{"type": "text", "text": text}]
        content.extend(
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/png;base64,"
                    + base64.b64encode(payload).decode("ascii")
                },
            }
            for _reference, _digest, payload in images
        )
        worst_case = self._worst_case(
            prices, text, schema_value, tuple(payload for _, _, payload in images), 8192
        )
        chat_body: dict[str, object] = {
            "max_tokens": 8192,
            "messages": [{"role": "user", "content": content}],
            "model": self._model,
            "provider": _provider(
                {"require_parameters": True, "data_collection": "deny"},
                prices,
                worst_case,
            ),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "cover_observation",
                    "strict": True,
                    "schema": schema_value,
                },
            },
        }
        if reasoning_supported:
            chat_body["reasoning"] = {"effort": "minimal", "exclude": True}
        response = self._http.completion(
            _CHAT_PATH,
            _MAX_CHAT_RESPONSE,
            deadline,
            chat_body,
            worst_case=worst_case,
            charge=charge,
            usage=_reported_cost,
            sent=sent,
        )
        try:
            choices = response["choices"]
            model = response["model"]
            if (
                type(choices) is not list
                or len(choices) != 1
                or type(choices[0]) is not dict
                or type(choices[0].get("message")) is not dict
                or type(model) is not str
                or model != self._model
            ):
                raise ValueError
            content_value = choices[0]["message"].get("content")
            if (
                type(content_value) is not str
                or len(content_value.encode("utf-8")) > 65_536
            ):
                raise ValueError
            # A repeated member is refused, as on every other engine (ADR-0028):
            # the envelope is canonicalised next, so admission never sees it.
            result = json.loads(content_value, object_pairs_hook=unique_json_object)
            if type(result) is not dict:
                raise ValueError
            # Text that cannot be encoded is an unusable reply too (#2584).
            return cover_envelope(profile, request.digest, packet, images, result)
        except (
            IndexError,
            KeyError,
            TypeError,
            ValueError,
            RecursionError,
        ) as error:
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
        deadline = self._deadline()
        if profile != openrouter_profile(self._model):
            raise OpenRouterReviewerError("profile_mismatch")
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
        _status, _reasoning, prices = self._probe_capabilities(
            deadline, description=True
        )
        text = request.instruction + "\nSealed descriptions:\n" + request.input_document
        schema_value = json.loads(request.output_schema)
        worst_case = self._worst_case(prices, text, schema_value, (), 8192)
        response = self._http.completion(
            _CHAT_PATH,
            _MAX_CHAT_RESPONSE,
            deadline,
            {
                "model": self._model,
                "max_tokens": 8192,
                "messages": [{"role": "user", "content": text}],
                "provider": _provider(
                    {"require_parameters": True, "allow_fallbacks": False},
                    prices,
                    worst_case,
                ),
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {
                        "name": "description_rewrite",
                        "strict": True,
                        "schema": schema_value,
                    },
                },
            },
            worst_case=worst_case,
            charge=charge,
            usage=_reported_cost,
            sent=sent,
        )
        try:
            choices = response["choices"]
            if (
                response.get("model") != self._model
                or type(choices) is not list
                or len(choices) != 1
            ):
                raise ValueError
            content = choices[0]["message"]["content"]
            if type(content) is not str or len(content.encode("utf-8")) > 65_536:
                raise ValueError
            result = DescriptionAdviceOutput.model_validate(
                json.loads(content, object_pairs_hook=unique_json_object)
            )
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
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
        """Send one admitted taste build and parse its closed JSON object.

        Content that is not one JSON object from the selected model returns a
        reply with no result (#1372 S7).
        """
        if profile != openrouter_taste_profile(self._model):
            raise OpenRouterReviewerError("profile_mismatch")
        if type(request) is not AdmittedTasteBuildRequest:
            raise OpenRouterReviewerError("malformed_request")
        text, usage_reported = self._taste_completion(
            request.instruction,
            request.packet_document,
            request.data_urls(),
            tuple(jpeg for _, jpeg in request.images),
            TASTE_OUTPUT_TOKENS,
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
        """Send one admitted taste judgement and return its reply text.

        The verdict is admitted by the caller (#1372 PR 4, J4); a reply with
        no readable content from the selected model has no text.
        """
        if profile != openrouter_taste_judge_profile(self._model):
            raise OpenRouterReviewerError("profile_mismatch")
        if type(request) is not AdmittedTasteJudgeRequest:
            raise OpenRouterReviewerError("malformed_request")
        return TasteJudgeReply(
            *self._taste_completion(
                request.instruction,
                request.packet_document,
                request.data_urls(),
                tuple(png for _, png in request.images),
                TASTE_JUDGE_OUTPUT_TOKENS,
                "cover_taste_verdict",
                request.output_schema,
                charge=charge,
                sent=sent,
            )
        )

    def _taste_completion(
        self,
        instruction: str,
        packet_document: str,
        data_urls: tuple[str, ...],
        payloads: tuple[bytes, ...],
        max_tokens: int,
        schema_name: str,
        output_schema: str,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> tuple[str | None, bool]:
        """One strict structured completion over sealed images: its content
        text, or None, and whether the provider reported usage; `sent` runs
        once the completion, never a lookup, has gone to the provider.

        A completion that times out after it was sent, or whose 200 body cannot
        be read, may still be charged, so it raises `TasteChargeUnknownError`
        instead of a provider failure.
        """
        deadline = time.monotonic() + max(self._timeout_seconds, _TASTE_SECONDS)
        _status, reasoning_supported, prices = self._probe_capabilities(deadline)
        text = instruction + "\nSealed packet:\n" + packet_document
        schema_value = json.loads(output_schema)
        content: list[dict[str, object]] = [{"type": "text", "text": text}]
        content.extend(
            {"type": "image_url", "image_url": {"url": url}} for url in data_urls
        )
        worst_case = self._worst_case(prices, text, schema_value, payloads, max_tokens)
        chat_body: dict[str, object] = {
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": content}],
            "model": self._model,
            "provider": _provider(
                {"require_parameters": True, "data_collection": "deny"},
                prices,
                worst_case,
            ),
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": schema_value,
                },
            },
        }
        if reasoning_supported:
            chat_body["reasoning"] = {"effort": "minimal", "exclude": True}
        response = self._http.completion(
            _CHAT_PATH,
            _MAX_CHAT_RESPONSE,
            deadline,
            chat_body,
            worst_case=worst_case,
            charge=charge,
            usage=_reported_cost,
            phase_seconds=_TASTE_SECONDS,
            sent=sent,
            taste=True,
        )
        usage_reported = type(response.get("usage")) is dict
        # The provider answered: content that is not from the selected model
        # is an unusable reply, never a provider failure.
        try:
            choices = response["choices"]
            if (
                response.get("model") != self._model
                or type(choices) is not list
                or len(choices) != 1
            ):
                raise ValueError
            text = choices[0]["message"]["content"]
            if type(text) is not str or len(text.encode("utf-8")) > 65_536:
                raise ValueError
        except (ValueError, TypeError, KeyError, IndexError):
            return None, usage_reported
        return text, usage_reported

    def _worst_case(
        self,
        prices: CataloguePrices | None,
        text: str,
        schema: object,
        images: tuple[bytes, ...],
        output: int,
    ) -> int | None:
        """The most a question may cost at the doubled catalogue prices, or
        None when the entry lists no usable price for it (ADR-0120)."""
        if prices is None:
            return None
        return openrouter_worst_case(
            prices,
            prompt_bytes(text, schema),
            sum(openrouter_image_tokens(self._model, image) for image in images),
            len(images),
            output,
        )

    def _current_model(self, deadline: float) -> dict[str, object]:
        catalogue = _Catalogue(self._model)
        self._http.exchange("GET", _MODELS_PATH, None, deadline, catalogue.feed)
        match = catalogue.finish()
        if match is None:
            raise OpenRouterReviewerError("model_unavailable")
        return match


def _provider(
    posture: dict[str, object],
    prices: CataloguePrices | None,
    worst_case: int | None,
) -> dict[str, object]:
    """The request's provider object: its posture, and the price ceiling at
    the worst case's own prices when the question has one. Neither enters a
    profile."""
    if prices is None or worst_case is None:
        return posture
    return {**posture, "max_price": max_price(prices)}


def _dollars(value: object) -> Decimal | None:
    if type(value) is int:
        number = Decimal(value)
    elif type(value) is float:
        number = Decimal(repr(value))
    else:
        return None
    return number if number.is_finite() and 0 <= number <= _MAX_REPORTED_COST else None


def _reported_cost(response: dict[str, object]) -> int | None:
    """The cost a reply reports, plus the upstream cost when the owner's own
    provider key was used; None when either is missing or malformed."""
    usage = response.get("usage")
    if type(usage) is not dict:
        return None
    cost = _dollars(usage.get("cost"))
    byok = usage.get("is_byok")
    if byok is not None and type(byok) is not bool:
        return None
    if byok:
        details = usage.get("cost_details")
        upstream = (
            _dollars(details.get("upstream_inference_cost"))
            if type(details) is dict
            else None
        )
        cost = None if cost is None or upstream is None else cost + upstream
    return None if cost is None else nanodollars(cost)


def _refusal(status_code: int, body: bytes) -> OpenRouterFailure | None:
    """Recognise the documented refusals; the provider's words never leave here."""
    error = error_object(body)
    # Metadata is optional context: a missing, null or misshapen one is ignored.
    metadata = None if error is None else error.get("metadata")
    if type(metadata) is not dict:
        metadata = {}
    if status_code in {402, 403}:
        # Which limit the request reached (#2279). A 402 that names none is the
        # account's credit. Such a 403 blocked this request (moderation, a
        # guardrail or a region) and accepted the key: a bad key is a 401
        # (#2800).
        source = metadata.get("limit_source")
        limit = _LIMIT_SOURCES.get(source) if type(source) is str else None
        if limit is not None:
            return limit
        return "quota_exhausted" if status_code == 402 else "request_refused"
    message = None if error is None else error.get("message")
    if type(message) is not str:
        return None
    raw = metadata.get("raw")
    text = (message + ("\n" + raw if type(raw) is str else "")).casefold()
    if status_code == 404 and "no endpoints found matching your data policy" in text:
        return "data_policy_refused"
    if status_code == 400 and "too many images" in text:
        return "image_limit_exceeded"
    return None


def _entry(text: bytes) -> object:
    try:
        return json.loads(text.decode("utf-8", "strict"))
    except (UnicodeError, ValueError, RecursionError):
        raise OpenRouterReviewerError("malformed_response") from None


class _Catalogue:
    """Cut the catalogue's top-level ``data`` array into bounded entries.

    Only the outer ``{"key": value, ...}`` and ``"data": [entry, ...]`` skeleton
    is scanned here, carrying string, escape and depth state across chunks.
    Every key, other top-level value and entry is cut out whole, at most
    ``_MAX_CATALOGUE_ENTRY`` bytes, and parsed by ``json``; entries other than
    the selected model are dropped as soon as they parse, and only the first
    match is kept: a repeat merely marks the selection ambiguous.
    """

    def __init__(self, model: str) -> None:
        self._model = model
        self._state = "start"
        self._capture = bytearray()
        self._depth = 0
        self._in_string = False
        self._escaped = False
        self._keys = 0
        self._data_seen = False
        self._entries = 0
        self._match: dict[str, object] | None = None
        self._repeated = False

    def feed(self, chunk: bytes) -> None:
        index = 0
        while index < len(chunk):
            if self._state in {"start", "data", "after_data", "end"}:
                byte = chunk[index : index + 1]
                index += 1
                if byte not in b" \t\r\n":
                    self._skeleton(byte)
            elif self._in_string:
                if self._escaped:
                    self._escaped = False
                    self._append(chunk[index : index + 1])
                    index += 1
                    continue
                found = _STRING_END.search(chunk, index)
                end = len(chunk) if found is None else found.end()
                self._append(chunk[index:end])
                index = end
                if found is not None:
                    self._escaped = found.group() == b"\\"
                    self._in_string = self._escaped
            else:
                found = _STRUCTURE.search(chunk, index)
                if found is None:
                    self._append(chunk[index:])
                    return
                byte = found.group()
                if self._depth == 0 and (
                    byte in b",}]" or (byte == b":" and self._state == "key")
                ):
                    self._append(chunk[index : found.start()])
                    index = found.end()
                    self._close(byte)
                    continue
                self._append(chunk[index : found.end()])
                index = found.end()
                if byte == b'"':
                    self._in_string = True
                elif byte in b"[{":
                    self._depth += 1
                elif byte in b"]}":
                    self._depth -= 1

    def finish(self) -> dict[str, object] | None:
        """Return the one matching entry; ``None`` when none or several match."""
        if self._state != "end" or not self._data_seen:
            raise OpenRouterReviewerError("malformed_response")
        return None if self._repeated else self._match

    def _append(self, part: bytes) -> None:
        self._capture.extend(part)
        if len(self._capture) > _MAX_CATALOGUE_ENTRY:
            raise OpenRouterReviewerError("response_too_large")

    def _skeleton(self, byte: bytes) -> None:
        if self._state == "start" and byte == b"{":
            self._state = "key"
        elif self._state == "data" and byte == b"[":
            self._state = "entry"
        elif self._state == "after_data" and byte in b",}":
            self._state = "key" if byte == b"," else "end"
        else:
            raise OpenRouterReviewerError("malformed_response")

    def _close(self, delimiter: bytes) -> None:
        text = bytes(self._capture)
        self._capture.clear()
        blank = not text.strip()
        state = self._state
        if state == "key" and delimiter == b"}" and blank and not self._keys:
            self._state = "end"
        elif state == "key" and delimiter == b":" and not blank:
            key = _entry(text)
            if type(key) is not str or (key == "data" and self._data_seen):
                raise OpenRouterReviewerError("malformed_response")
            self._keys += 1
            self._data_seen = self._data_seen or key == "data"
            self._state = "data" if key == "data" else "value"
        elif state == "value" and delimiter in b",}" and not blank:
            _entry(text)
            self._state = "key" if delimiter == b"," else "end"
        elif state == "entry" and delimiter == b"]" and blank and not self._entries:
            self._state = "after_data"
        elif state == "entry" and delimiter in b",]" and not blank:
            self._entries += 1
            entry = _entry(text)
            if type(entry) is dict and entry.get("id") == self._model:
                if self._match is None:
                    self._match = entry
                else:
                    self._repeated = True
            if delimiter == b"]":
                self._state = "after_data"
        else:
            raise OpenRouterReviewerError("malformed_response")


__all__ = [
    "OpenRouterAccountStatus",
    "OpenRouterReviewer",
    "OpenRouterReviewerError",
    "openrouter_profile",
]
