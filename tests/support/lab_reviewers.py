"""What the Anthropic and OpenAI adapter tests share (ADR-0109 s4).

Each lab's test module defines a `lab` fixture returning its `LabCase` and
imports the shared tests below, so both adapters prove the same boundary
over MockTransport recorded responses: no request leaves the process.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from functools import partial
from typing import Any

import httpx
import pytest

from mechanical_librarian.adapters.reviewers.lab import LabReviewer
from mechanical_librarian.adapters.reviewers.schema_subset import render_schema
from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewRequest,
)
from mechanical_librarian.application.cover_taste_contract import (
    TASTE_OUTPUT_SCHEMA,
    TasteChargeUnknownError,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    TASTE_JUDGE_OUTPUT_SCHEMA,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterReviewerError,
    lab_profile,
)
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
    DescriptionAdviceInput,
    DescriptionPreferences,
    description_document,
)
from mechanical_librarian.domain.reviewer_access import ReviewerTask
from tests.support.question_charges import RecordingCharge

KEY = "synthetic-lab-key"
# A reply whose kind is not "valid" is unusable in the named way.
ReplyKind = str


@dataclass(frozen=True)
class LabCase:
    reviewer: type[LabReviewer]
    model: str
    host: str
    completion_path: str
    # (reply text, reply model, kind, usage) -> the lab's recorded 200 body.
    reply: Callable[[str, str, ReplyKind, bool], dict[str, object]]
    # The lab's model lookup answer for an id.
    model_object: Callable[[str], dict[str, object]]
    # A posted body's (text, [(media type, base64)]) in content order.
    content: Callable[[dict[str, Any]], tuple[str, list[tuple[str, str]]]]
    # A posted body's schema, as sent.
    schema: Callable[[dict[str, Any]], object]
    # A posted body's output ceiling.
    max_tokens: Callable[[dict[str, Any]], object]
    # The reply kinds the lab sends for a refusal and a cut-off answer.
    unusable: tuple[ReplyKind, ...]


def build(
    lab: LabCase, handler: Callable[[httpx.Request], httpx.Response]
) -> LabReviewer:
    return lab.reviewer(KEY, lab.model, transport=httpx.MockTransport(handler))


def rendered(lab: LabCase, schema: str) -> object:
    return render_schema(json.loads(schema), lab.reviewer.schema_subset)


def description_packet() -> str:
    return description_document(
        DescriptionAdviceInput(
            descriptions=("One synthetic provider description.",),
            preferences=DescriptionPreferences(),
        ).model_dump()
    )


def run_description(reviewer: LabReviewer, lab: LabCase) -> str:
    return reviewer.run_description(
        lab_profile(reviewer.engine, lab.model, "description_rewrite"),
        DESCRIPTION_INSTRUCTION.encode(),
        description_packet().encode(),
        DESCRIPTION_OUTPUT_SCHEMA.encode(),
        charge=RecordingCharge(),
    )


_DESCRIPTION = '{"description":"Rewritten text.","disposition":"ready"}'


def _replying(
    lab: LabCase,
    text: str,
    *,
    kind: ReplyKind = "valid",
    model: str | None = None,
    usage: bool = True,
    posted: list[httpx.Request] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if posted is not None:
            posted.append(request)
        return httpx.Response(
            200, json=lab.reply(text, model or lab.model, kind, usage)
        )

    return handler


def test_the_key_check_is_one_model_lookup_on_the_fixed_origin(lab: LabCase) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=lab.model_object(lab.model))

    reviewer = build(lab, handler)
    try:
        reviewer.check()
    finally:
        reviewer.close()
    [request] = requests
    assert request.method == "GET"
    assert request.url == httpx.URL(f"https://{lab.host}/v1/models/{lab.model}")
    assert request.content == b""


@pytest.mark.parametrize(
    ("status", "code"),
    (
        (401, "invalid_key"),
        (403, "invalid_key"),
        (402, "quota_exhausted"),
        (429, "rate_limited"),
        (404, "model_unavailable"),
        # Any other refusal is the service's, not a network fault (#2279).
        (400, "request_refused"),
        (409, "request_refused"),
        (500, "transport"),
        (529, "transport"),
        (307, "transport"),
    ),
    ids=lambda value: str(value),
)
def test_each_status_has_one_value_free_identity_and_one_attempt(
    lab: LabCase, status: int, code: str
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            status,
            headers={"location": "https://example.test/elsewhere"},
            json={"error": {"message": "synthetic provider words"}},
        )

    reviewer = build(lab, handler)
    try:
        for call in (reviewer.check, lambda: run_description(reviewer, lab)):
            with pytest.raises(OpenRouterReviewerError) as caught:
                call()
            assert caught.value.code == code
            assert str(caught.value) == code
    finally:
        reviewer.close()
    # One attempt each, never a retry, and a redirect is never followed.
    assert len(requests) == 2
    assert {request.url.host for request in requests} == {lab.host}


# A string no recogniser may echo into an error, its arguments or its repr.
CANARY = "private provider canary"


def refusal_code(lab: LabCase, status: int, body: object) -> str:
    """The code the key check and a description both raise for one recorded
    refusal, after one request each; the provider's words never leave."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status, json=body)

    reviewer = build(lab, handler)
    codes: set[str] = set()
    try:
        for call in (reviewer.check, lambda: run_description(reviewer, lab)):
            with pytest.raises(OpenRouterReviewerError) as caught:
                call()
            assert caught.value.args == (caught.value.code,)
            assert caught.value.__cause__ is None
            assert CANARY not in repr(caught.value) + str(caught.value)
            codes.add(caught.value.code)
    finally:
        reviewer.close()
    assert len(requests) == 2
    [code] = codes
    return code


def test_another_model_in_the_lookup_is_unavailable(lab: LabCase) -> None:
    reviewer = build(
        lab, lambda _request: httpx.Response(200, json=lab.model_object("other"))
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="^model_unavailable$"):
            reviewer.check()
    finally:
        reviewer.close()


def test_the_client_ignores_the_environment_and_follows_no_redirect(
    lab: LabCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.test")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.test")
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=lab.model_object(lab.model))

    reviewer = build(lab, handler)
    try:
        client = reviewer._http._client
        assert client.trust_env is False
        assert client.follow_redirects is False
        reviewer.check()
    finally:
        reviewer.close()
    assert [request.url.host for request in requests] == [lab.host]


def test_a_reply_past_its_bound_is_too_large_declared_or_streamed(
    lab: LabCase,
) -> None:
    oversized = b" " * (1_048_576 + 1)

    def declared(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=oversized)

    def streamed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=(chunk for chunk in (oversized[:4096], oversized[4096:]))
        )

    for handler in (declared, streamed):
        reviewer = build(lab, handler)
        try:
            with pytest.raises(OpenRouterReviewerError, match="^response_too_large$"):
                run_description(reviewer, lab)
        finally:
            reviewer.close()


@pytest.mark.parametrize(
    ("error", "code"),
    (
        (httpx.ConnectError, "unreachable"),
        (httpx.ReadError, "unreachable"),
    ),
)
def test_a_transport_loss_is_one_closed_failure(
    lab: LabCase, error: type[httpx.TransportError], code: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error("synthetic", request=request)

    reviewer = build(lab, handler)
    try:
        with pytest.raises(OpenRouterReviewerError) as caught:
            run_description(reviewer, lab)
    finally:
        reviewer.close()
    assert caught.value.code == code


def test_a_call_past_its_deadline_is_timed_out(lab: LabCase) -> None:
    # The call starts at 0 and its reply arrives after the 30-second budget.
    moments = [0.0, 0.0]
    reviewer = build(lab, _replying(lab, _DESCRIPTION))
    reviewer._http._monotonic = lambda: moments.pop(0) if moments else 31.0
    try:
        with pytest.raises(OpenRouterReviewerError, match="^timed_out$"):
            run_description(reviewer, lab)
    finally:
        reviewer.close()


def test_description_sends_the_sealed_text_once_and_admits_the_reply(
    lab: LabCase,
) -> None:
    posted: list[httpx.Request] = []
    reviewer = build(lab, _replying(lab, _DESCRIPTION, posted=posted))
    try:
        result = json.loads(run_description(reviewer, lab))
    finally:
        reviewer.close()
    request = ContainedReviewRequest(
        DESCRIPTION_INSTRUCTION, description_packet(), DESCRIPTION_OUTPUT_SCHEMA
    )
    assert result == {
        "request_sha256": request.digest,
        "result": {"description": "Rewritten text.", "disposition": "ready"},
    }
    [http] = posted
    assert http.method == "POST"
    assert http.url == httpx.URL(f"https://{lab.host}{lab.completion_path}")
    body = json.loads(http.content)
    text, images = lab.content(body)
    assert text == (
        DESCRIPTION_INSTRUCTION + "\nSealed descriptions:\n" + description_packet()
    )
    assert images == []
    assert lab.max_tokens(body) == 8192
    assert body["model"] == lab.model
    assert KEY not in http.content.decode()


@pytest.mark.parametrize(
    "kind", ("wrong_model", "not_json", "duplicate", "too_long", "unusable")
)
def test_an_unusable_description_reply_is_malformed(lab: LabCase, kind: str) -> None:
    for unusable in lab.unusable if kind == "unusable" else (kind,):
        text = {
            "not_json": "Rewritten text.",
            "duplicate": '{"description":"a","description":"b","disposition":"ready"}',
            "too_long": json.dumps(
                {"description": "x" * 16_385, "disposition": "ready"}
            ),
        }.get(unusable, _DESCRIPTION)
        reviewer = build(
            lab,
            _replying(
                lab,
                text,
                kind=unusable,
                model="other-model" if unusable == "wrong_model" else None,
            ),
        )
        try:
            with pytest.raises(OpenRouterReviewerError, match="^malformed_response$"):
                run_description(reviewer, lab)
        finally:
            reviewer.close()


def test_each_task_refuses_another_profile_before_any_request(lab: LabCase) -> None:
    from tests.support.cover_taste import judge_request
    from tests.support.openrouter_answers import _taste_request

    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    reviewer = build(lab, handler)
    other = lab_profile(reviewer.engine, lab.model, "cover_observation")
    try:
        with pytest.raises(OpenRouterReviewerError, match="^profile_mismatch$"):
            reviewer.run_description(
                other,
                DESCRIPTION_INSTRUCTION.encode(),
                description_packet().encode(),
                DESCRIPTION_OUTPUT_SCHEMA.encode(),
                charge=RecordingCharge(),
            )
        with pytest.raises(OpenRouterReviewerError, match="^profile_mismatch$"):
            reviewer.run_taste_build(other, _taste_request(), charge=RecordingCharge())
        with pytest.raises(OpenRouterReviewerError, match="^profile_mismatch$"):
            reviewer.run_taste_judge(other, judge_request(), charge=RecordingCharge())
        with pytest.raises(OpenRouterReviewerError, match="^profile_mismatch$"):
            reviewer.run(
                lab_profile(reviewer.engine, lab.model, "cover_taste_judge"),
                b"",
                b"",
                b"",
                (),
                charge=RecordingCharge(),
            )
        with pytest.raises(OpenRouterReviewerError, match="^malformed_request$"):
            reviewer.run_taste_build(
                lab_profile(reviewer.engine, lab.model, "cover_taste_build"),
                object(),  # type: ignore[arg-type]
                charge=RecordingCharge(),
            )
        with pytest.raises(OpenRouterReviewerError, match="^malformed_request$"):
            reviewer.run_description(
                lab_profile(reviewer.engine, lab.model, "description_rewrite"),
                b"another instruction",
                description_packet().encode(),
                DESCRIPTION_OUTPUT_SCHEMA.encode(),
                charge=RecordingCharge(),
            )
    finally:
        reviewer.close()
    assert requests == []


def test_an_unknown_model_or_unusable_key_builds_no_client(lab: LabCase) -> None:
    # Another lab's pinned model is not this lab's.
    other_lab = "claude-haiku-5-5" if lab.host == "api.openai.com" else "gpt-6-luna"
    for model in ("other-model", other_lab):
        with pytest.raises(OpenRouterReviewerError, match="^model_unavailable$"):
            lab.reviewer(KEY, model)
    for key in ("", " key", "key "):
        with pytest.raises(OpenRouterReviewerError, match="^invalid_key$"):
            lab.reviewer(key, lab.model)


def test_cover_observation_sends_the_sealed_packet_and_its_pngs(lab: LabCase) -> None:
    from mechanical_librarian.application.cover_observation import (
        OUTPUT_SCHEMA_VERSION,
        TAXONOMY,
        observe_cover_packet,
    )
    from tests.support.cover_packet_cases import _packet_case

    packet, images = _packet_case(2)
    result = {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "observations": [
            {
                "candidate_reference": row["reference"],
                **{name: values[0][0] for name, values in TAXONOMY},
            }
            for row in json.loads(packet.document)["candidates"]
        ],
    }
    posted: list[httpx.Request] = []
    reviewer = build(lab, _replying(lab, json.dumps(result), posted=posted))
    profile = lab_profile(reviewer.engine, lab.model, "cover_observation")
    try:
        report = observe_cover_packet(
            profile,
            packet.document.encode(),
            images,
            partial(reviewer.run, charge=RecordingCharge()),
        )
    finally:
        reviewer.close()
    assert len(json.loads(report.document)["observations"]) == 2
    [http] = posted
    body = json.loads(http.content)
    text, sent = lab.content(body)
    assert text.endswith("\nSealed packet:\n" + packet.document)
    assert [media for media, _ in sent] == ["image/png", "image/png"]
    assert lab.max_tokens(body) == 8192


@pytest.mark.parametrize(
    "answer",
    (
        "valid",
        "no_usage",
        "wrong_model",
        "duplicate",
        "not_object",
        "unusable",
        "timeout",
        "unsent",
        "not_json",
    ),
)
def test_taste_build_keeps_openrouters_charge_semantics(
    lab: LabCase, answer: str
) -> None:
    from tests.support.openrouter_answers import _TASTE_OUTPUT, _taste_request

    request = _taste_request()
    posted: list[httpx.Request] = []

    def handler(http: httpx.Request) -> httpx.Response:
        posted.append(http)
        if answer == "timeout":
            raise httpx.ReadTimeout("synthetic", request=http)
        if answer == "unsent":
            raise httpx.ConnectError("synthetic", request=http)
        if answer == "not_json":
            return httpx.Response(200, content=b"<html>")
        text = {
            "duplicate": '{"sections":{},"sections":{}}',
            "not_object": "[]",
        }.get(answer, json.dumps(_TASTE_OUTPUT))
        kind = lab.unusable[-1] if answer == "unusable" else answer
        return httpx.Response(
            200,
            json=lab.reply(
                text,
                "other-model" if answer == "wrong_model" else lab.model,
                kind,
                answer != "no_usage",
            ),
        )

    reviewer = build(lab, handler)
    profile = lab_profile(reviewer.engine, lab.model, "cover_taste_build")
    try:
        if answer in {"timeout", "not_json"}:
            with pytest.raises(TasteChargeUnknownError):
                reviewer.run_taste_build(profile, request, charge=RecordingCharge())
            return
        if answer == "unsent":
            with pytest.raises(OpenRouterReviewerError, match="^unreachable$"):
                reviewer.run_taste_build(profile, request, charge=RecordingCharge())
            return
        reply = reviewer.run_taste_build(profile, request, charge=RecordingCharge())
        assert reply.usage_reported is (answer != "no_usage")
        if answer in {"wrong_model", "duplicate", "not_object", "unusable"}:
            assert reply.result is None
            return
        assert reply.result == _TASTE_OUTPUT
    finally:
        reviewer.close()
    [http] = posted
    body = json.loads(http.content)
    text, images = lab.content(body)
    assert text.endswith("\nSealed packet:\n" + request.packet_document)
    assert len(images) == len(request.images)
    assert {media for media, _ in images} == {"image/jpeg"}
    assert [f"data:{media};base64,{data}" for media, data in images] == list(
        request.data_urls()
    )
    assert lab.max_tokens(body) == 4096
    assert lab.schema(body) == rendered(lab, TASTE_OUTPUT_SCHEMA)


@pytest.mark.parametrize("answer", ("valid", "no_usage", "wrong_model", "unusable"))
def test_taste_judge_sends_thirteen_pngs_and_returns_the_text(
    lab: LabCase, answer: str
) -> None:
    from tests.support.cover_taste import judge_request

    request = judge_request(12)
    verdict = '{"candidate":null,"confidence":70,"decision":"abstain","rules":[2]}'
    posted: list[httpx.Request] = []
    reviewer = build(
        lab,
        _replying(
            lab,
            verdict,
            kind=lab.unusable[0] if answer == "unusable" else "valid",
            model="other-model" if answer == "wrong_model" else None,
            usage=answer != "no_usage",
            posted=posted,
        ),
    )
    try:
        reply = reviewer.run_taste_judge(
            lab_profile(reviewer.engine, lab.model, "cover_taste_judge"),
            request,
            charge=RecordingCharge(),
        )
    finally:
        reviewer.close()
    assert reply.usage_reported is (answer != "no_usage")
    assert reply.text == (verdict if answer in {"valid", "no_usage"} else None)
    [http] = posted
    body = json.loads(http.content)
    _text, images = lab.content(body)
    assert len(images) == 13
    assert [f"data:{media};base64,{data}" for media, data in images] == list(
        request.data_urls()
    )
    assert lab.max_tokens(body) == 512
    assert lab.schema(body) == rendered(lab, TASTE_JUDGE_OUTPUT_SCHEMA)
    for _opaque, real in request.references:
        assert real not in http.content.decode()


@pytest.mark.parametrize(
    "task", ("description", "taste_judge"), ids=("description", "taste_judge")
)
@pytest.mark.parametrize(
    "outcome",
    ("reply", "unsent", "other_profile"),
    ids=("reply", "unsent", "other_profile"),
)
def test_a_question_is_counted_once_when_it_is_sent(
    lab: LabCase, task: str, outcome: str
) -> None:
    """A question the lab received is counted once (#2189); one that could
    not connect, or that the adapter refused for its profile before any
    request, is not."""
    from tests.support.cover_taste import judge_request

    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        if outcome == "unsent":
            raise httpx.ConnectError("synthetic", request=request)
        text = (
            _DESCRIPTION
            if task == "description"
            else '{"candidate":null,"confidence":70,"decision":"abstain","rules":[2]}'
        )
        return httpx.Response(200, json=lab.reply(text, lab.model, "valid", True))

    sent: list[int] = []
    reviewer = build(lab, handler)
    own: ReviewerTask = (
        "description_rewrite" if task == "description" else "cover_taste_judge"
    )
    profile = lab_profile(
        reviewer.engine,
        lab.model,
        "cover_observation" if outcome == "other_profile" else own,
    )
    try:
        with (
            pytest.raises(OpenRouterReviewerError)
            if outcome != "reply"
            else nullcontext()
        ):
            if task == "description":
                reviewer.run_description(
                    profile,
                    DESCRIPTION_INSTRUCTION.encode(),
                    description_packet().encode(),
                    DESCRIPTION_OUTPUT_SCHEMA.encode(),
                    sent=lambda: sent.append(1),
                    charge=RecordingCharge(),
                )
            else:
                reviewer.run_taste_judge(
                    profile,
                    judge_request(),
                    sent=lambda: sent.append(1),
                    charge=RecordingCharge(),
                )
    finally:
        reviewer.close()
    assert len(posted) == (0 if outcome == "other_profile" else 1)
    assert sent == ([1] if outcome == "reply" else [])


SHARED = (
    "test_the_key_check_is_one_model_lookup_on_the_fixed_origin",
    "test_each_status_has_one_value_free_identity_and_one_attempt",
    "test_another_model_in_the_lookup_is_unavailable",
    "test_the_client_ignores_the_environment_and_follows_no_redirect",
    "test_a_reply_past_its_bound_is_too_large_declared_or_streamed",
    "test_a_transport_loss_is_one_closed_failure",
    "test_a_call_past_its_deadline_is_timed_out",
    "test_description_sends_the_sealed_text_once_and_admits_the_reply",
    "test_an_unusable_description_reply_is_malformed",
    "test_each_task_refuses_another_profile_before_any_request",
    "test_an_unknown_model_or_unusable_key_builds_no_client",
    "test_cover_observation_sends_the_sealed_packet_and_its_pngs",
    "test_taste_build_keeps_openrouters_charge_semantics",
    "test_taste_judge_sends_thirteen_pngs_and_returns_the_text",
    "test_a_question_is_counted_once_when_it_is_sent",
)


_DAMAGED_COUNTS: dict[str, object] = {
    "negative": -1,
    "boolean": True,
    "string": "10",
    "nan": float("nan"),
    "infinity": float("inf"),
    "fraction": 10.5,
    "too_large": 100_000_001,
}


@pytest.mark.parametrize("count", ("reported", "missing", *_DAMAGED_COUNTS), ids=str)
@pytest.mark.parametrize("kind", ("valid", "cut_off"))
def test_a_replys_usage_settles_its_charge_once(
    lab: LabCase, count: str, kind: str
) -> None:
    """The charge opens at the question's worst case before it is sent and
    is settled once from the reply's usage, read before the answer: at the
    table price when the counts are whole and in range, unconfirmed
    otherwise, also for an answer a stop cut off (ADR-0120)."""
    from mechanical_librarian.application.reviewer_model_families import model_entry
    from mechanical_librarian.application.reviewer_spending import LabUsage, lab_cost

    reply_kind = "valid" if kind == "valid" else lab.unusable[1]

    def handler(request: httpx.Request) -> httpx.Response:
        body = lab.reply(_DESCRIPTION, lab.model, reply_kind, count != "missing")
        if count in _DAMAGED_COUNTS:
            usage = body["usage"]
            assert isinstance(usage, dict)
            usage["input_tokens"] = _DAMAGED_COUNTS[count]
        # NaN and Infinity as Python writes them, which JSON does not allow.
        return httpx.Response(200, content=json.dumps(body).encode())

    charge = RecordingCharge()
    reviewer = build(lab, handler)
    try:
        with (
            nullcontext()
            if kind == "valid"
            else pytest.raises(OpenRouterReviewerError, match="malformed_response")
        ):
            reviewer.run_description(
                lab_profile(reviewer.engine, lab.model, "description_rewrite"),
                DESCRIPTION_INSTRUCTION.encode(),
                description_packet().encode(),
                DESCRIPTION_OUTPUT_SCHEMA.encode(),
                charge=charge,
            )
    finally:
        reviewer.close()
    [(opened, worst_case), (closed, cost)] = charge.calls
    assert opened == "open" and closed == "settle"
    entry = model_entry(reviewer.engine, lab.model)
    assert entry is not None
    expected = (
        lab_cost(entry, LabUsage(10, 0, 0, 5, regional=False))
        if count == "reported"
        else None
    )
    assert cost == expected
    assert worst_case is not None and worst_case >= (cost or 0) > -1
