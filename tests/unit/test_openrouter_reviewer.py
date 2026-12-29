from __future__ import annotations

import http.server
import json
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from mechanical_librarian.adapters.reviewers import openrouter as module
from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterReviewer
from mechanical_librarian.adapters.reviewers.transport import BoundedTransport
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterAccountStatus,
    OpenRouterReviewerError,
    openrouter_cover_profile,
    openrouter_profile,
)
from tests.support.openrouter_answers import (
    _TASTE_OUTPUT,
    _key,
    _models,
    _taste_request,
)
from tests.support.question_charges import RecordingCharge


def test_probe_uses_only_fixed_origin_and_current_catalogue_contract() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        payload = _key() if request.url.path == "/api/v1/key" else _models()
        return httpx.Response(200, json=payload)

    reviewer = OpenRouterReviewer(
        "secret", "example/vision", transport=httpx.MockTransport(handler)
    )
    try:
        status = reviewer.probe()
    finally:
        reviewer.close()
    assert status.structured_outputs is True
    assert [request.url.path for request in requests] == [
        "/api/v1/key",
        "/api/v1/models",
    ]
    assert {request.url.host for request in requests} == {"openrouter.ai"}


@pytest.mark.parametrize(
    ("status", "expected"),
    ((401, "invalid_key"), (402, "quota_exhausted"), (429, "rate_limited")),
)
def test_documented_http_statuses_have_value_free_identities(
    status: int, expected: str
) -> None:
    reviewer = OpenRouterReviewer(
        "secret",
        "example/vision",
        transport=httpx.MockTransport(lambda _request: httpx.Response(status)),
    )
    try:
        with pytest.raises(OpenRouterReviewerError) as caught:
            reviewer.probe()
    finally:
        reviewer.close()
    assert caught.value.code == expected


def test_catalogue_bound_covers_measured_current_payload_and_rejects_overflow() -> None:
    # Official 2026-08-28 snapshot: 387 models, compact JSON 638,527 bytes; the
    # catalogue has no total bound, so one far past 1 MiB must still validate.
    filler = [
        {"id": f"example/filler-{index}", "description": "f" * 1_000}
        for index in range(2_000)
    ]
    selected = cast("list[object]", _models()["data"])
    catalogue = json.dumps({"data": [*filler, *selected, *filler]}).encode()
    assert len(catalogue) > 4 * 1_048_576
    oversized = json.dumps(
        {"data": [{"id": "example/other", "d": "x" * module._MAX_CATALOGUE_ENTRY}]}
    ).encode()

    def reviewer_for(body: bytes) -> OpenRouterReviewer:
        return OpenRouterReviewer(
            "secret",
            "example/vision",
            transport=httpx.MockTransport(
                lambda request: (
                    httpx.Response(
                        200,
                        json=_key(),
                    )
                    if request.url.path == "/api/v1/key"
                    else httpx.Response(200, content=body)
                )
            ),
        )

    reviewer = reviewer_for(catalogue)
    try:
        assert reviewer.probe().input_modalities == ("text", "image")
    finally:
        reviewer.close()
    reviewer = reviewer_for(oversized)
    try:
        with pytest.raises(OpenRouterReviewerError) as caught:
            reviewer.probe()
    finally:
        reviewer.close()
    assert caught.value.code == "response_too_large"


@pytest.mark.parametrize("declared", (False, True))
@pytest.mark.parametrize("target", ("key", "models", "chat"))
def test_chunked_oversize_is_rejected_without_content_length(
    target: str, declared: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if (
            (target == "key" and request.url.path == "/api/v1/key")
            or (target == "models" and request.url.path == "/api/v1/models")
            or (target == "chat" and request.url.path == "/api/v1/chat/completions")
        ):
            if target == "models":
                # A single entry over its bound; the catalogue has no total one.
                body = b'{"data":[{"id":"' + b"x" * module._MAX_CATALOGUE_ENTRY
                body += b'"}]}'
            else:
                maximum = {
                    "key": module._MAX_KEY_RESPONSE,
                    "chat": module._MAX_CHAT_RESPONSE,
                }[target]
                body = b"x" * (maximum + 1)
            return httpx.Response(
                200,
                headers=(
                    {"content-length": str(len(body))}
                    if declared
                    else {"transfer-encoding": "chunked"}
                ),
                content=body,
            )
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json=_key())
        return httpx.Response(200, json=_models())

    monkeypatch.setattr(module, "admit_cover_review_request", lambda *_args: _Request())
    reviewer = OpenRouterReviewer(
        "secret", "example/vision", transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(OpenRouterReviewerError) as caught:
            if target == "chat":
                reviewer.run(
                    openrouter_cover_profile("example/vision"),
                    b"instruction",
                    b"{}",
                    b"{}",
                    (),
                    charge=RecordingCharge(),
                )
            else:
                reviewer.probe()
    finally:
        reviewer.close()
    assert caught.value.code == "response_too_large"


def test_chat_bound_keeps_its_documented_margin() -> None:
    # Eight times the former 131,072-byte cap one vision model's answer exceeded.
    assert module._MAX_CHAT_RESPONSE == 8 * 131_072


class _Chunks(httpx.SyncByteStream):
    """Synthetic response body, optionally trickled, that records its closing."""

    def __init__(self, chunks: list[bytes], delay: float = 0.0) -> None:
        self.chunks, self.delay, self.closed = chunks, delay, False

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self.chunks:
            if self.delay:
                time.sleep(self.delay)
            yield chunk

    def close(self) -> None:
        self.closed = True


def _probe_catalogue(
    body: bytes, *, one_byte: bool = False
) -> OpenRouterAccountStatus | str:
    stream = _Chunks(
        [body[i : i + 1] for i in range(len(body))] if one_byte else [body]
    )
    reviewer = OpenRouterReviewer(
        "secret",
        "example/vision",
        transport=httpx.MockTransport(
            lambda request: (
                httpx.Response(200, json=_key())
                if request.url.path == "/api/v1/key"
                else httpx.Response(200, stream=stream)
            )
        ),
    )
    try:
        return reviewer.probe()
    except OpenRouterReviewerError as error:
        return error.code
    finally:
        reviewer.close()


_ENTRY = (
    '{"id":"example/vision","architecture":{"input_modalities":["text","image"],'
    '"output_modalities":["text"]},"supported_parameters":["structured_outputs"]}'
)


@pytest.mark.parametrize(
    ("body", "expected"),
    (
        pytest.param('{"data":[]}', "model_unavailable", id="empty-data"),
        pytest.param(
            '{"data":[{"id":"example/other"},7,null]}',
            "model_unavailable",
            id="other-entries-only",
        ),
        pytest.param(
            '{"data":[' + _ENTRY + "," + _ENTRY + "]}",
            "model_unavailable",
            id="duplicate-model-id",
        ),
        pytest.param("{}", "malformed_response", id="missing-data"),
        pytest.param(
            '{"other":[' + _ENTRY + "]}",
            "malformed_response",
            id="entries-under-other-key",
        ),
        pytest.param(
            '{"data":{"id":"example/vision"}}',
            "malformed_response",
            id="data-is-object",
        ),
        pytest.param('{"data":null}', "malformed_response", id="data-is-null"),
        pytest.param(
            '{"data":[],"data":[' + _ENTRY + "]}",
            "malformed_response",
            id="duplicate-data-key",
        ),
        pytest.param(
            '{"data":[' + _ENTRY + '],"d\\u0061ta":[]}',
            "malformed_response",
            id="duplicate-data-key-escaped",
        ),
        pytest.param("[" + _ENTRY + "]", "malformed_response", id="top-level-array"),
        pytest.param(
            '{"data":[' + _ENTRY + ",]}",
            "malformed_response",
            id="trailing-comma-in-array",
        ),
        pytest.param(
            '{"data":[,' + _ENTRY + "]}",
            "malformed_response",
            id="leading-comma-in-array",
        ),
        pytest.param(
            '{"data":[' + _ENTRY + "}}",
            "malformed_response",
            id="array-closed-by-brace",
        ),
        pytest.param(
            '{"data":[' + _ENTRY + '],"x":tru}',
            "malformed_response",
            id="invalid-other-value",
        ),
        pytest.param(
            '{"data":[' + _ENTRY + "]}}", "malformed_response", id="extra-closer"
        ),
        pytest.param(
            '{"data":[' + _ENTRY + "]} x", "malformed_response", id="trailing-text"
        ),
        pytest.param(
            '{"data":[' + _ENTRY + "],}",
            "malformed_response",
            id="trailing-comma-in-object",
        ),
        pytest.param(
            '{"data":[{"id":"example/vision"]}',
            "malformed_response",
            id="entry-closed-by-bracket",
        ),
        pytest.param(
            '{"data":[' + _ENTRY, "malformed_response", id="truncated-in-array"
        ),
        pytest.param(
            '{"data":[' + _ENTRY + "]", "malformed_response", id="truncated-in-object"
        ),
        pytest.param(
            '{"data":[{"id":"example/vis',
            "malformed_response",
            id="truncated-in-string",
        ),
        pytest.param("", "malformed_response", id="empty-body"),
    ),
)
@pytest.mark.parametrize("one_byte", (False, True), ids=("whole", "one-byte"))
def test_catalogue_structure_and_exactly_one_match(
    body: str, expected: str, one_byte: bool
) -> None:
    assert _probe_catalogue(body.encode(), one_byte=one_byte) == expected


@pytest.mark.parametrize("one_byte", (False, True))
def test_catalogue_strings_carry_escaped_quotes_and_brackets(one_byte: bool) -> None:
    tricky = 'say \\"]},[{:\\\\ and \\u005d then \\\\'
    body = (
        ' { "meta" : {"note": "' + tricky + '", "list": [1, {"a": "]"}]} ,\n'
        ' "d\\u0061ta" : [ {"id": "example/other", "description": "'
        + tricky
        + '"},'
        + _ENTRY[:-1]
        + ', "name": "'
        + tricky
        + '"} , "]}"\t] }\r\n'
    ).encode()
    status = _probe_catalogue(body, one_byte=one_byte)
    assert not isinstance(status, str)
    assert status.input_modalities == ("text", "image")


def test_response_trickling_past_the_deadline_times_out_and_closes() -> None:
    stream = _Chunks([b" "] * 200, delay=0.05)
    reviewer = OpenRouterReviewer(
        "secret",
        "example/vision",
        timeout_seconds=0.5,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, stream=stream)
        ),
    )
    started = time.monotonic()
    try:
        with pytest.raises(OpenRouterReviewerError) as caught:
            reviewer.probe()
    finally:
        reviewer.close()
    elapsed = time.monotonic() - started
    # The body would take ten seconds; the half-second deadline stops it.
    assert caught.value.code == "timed_out"
    assert 0.5 <= elapsed < 5.0
    assert stream.closed is True


def test_response_finishing_inside_the_deadline_succeeds_and_closes() -> None:
    streams: list[_Chunks] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.dumps(
            _key() if request.url.path == "/api/v1/key" else _models()
        ).encode()
        streams.append(_Chunks([payload[:10], payload[10:]], delay=0.01))
        return httpx.Response(200, stream=streams[-1])

    reviewer = OpenRouterReviewer(
        "secret",
        "example/vision",
        timeout_seconds=5.0,
        transport=httpx.MockTransport(handler),
    )
    try:
        assert reviewer.probe().structured_outputs is True
    finally:
        reviewer.close()
    assert [stream.closed for stream in streams] == [True, True]


@pytest.mark.parametrize("call", ("probe", "run"))
def test_lookups_spend_the_same_deadline_as_the_completion(
    call: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(
        module, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time)
    )
    monkeypatch.setattr(module, "admit_cover_review_request", lambda *_args: _Request())
    timeouts: dict[str, dict[str, float]] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts[request.url.path] = request.extensions["timeout"]
        if request.url.path == "/api/v1/key":
            now[0] += 4.0
            return httpx.Response(200, json=_key())
        if request.url.path == "/api/v1/models":
            now[0] += 3.0
            return httpx.Response(200, json=_models())
        return httpx.Response(
            200,
            json={
                "model": "example/vision",
                "choices": [{"message": {"content": "{}"}}],
            },
        )

    reviewer = OpenRouterReviewer(
        "secret",
        "example/vision",
        timeout_seconds=10.0,
        transport=httpx.MockTransport(handler),
    )
    try:
        if call == "probe":
            reviewer.probe()
        else:
            reviewer.run(
                openrouter_cover_profile("example/vision"),
                b"i",
                b"{}",
                b"{}",
                (),
                charge=RecordingCharge(),
            )
        assert timeouts["/api/v1/key"]["read"] == 10.0
        assert timeouts["/api/v1/models"]["read"] == 6.0
        if call == "run":
            assert set(timeouts["/api/v1/chat/completions"].values()) == {3.0}
        timeouts.clear()

        def slow_key(request: httpx.Request) -> httpx.Response:
            timeouts[request.url.path] = request.extensions["timeout"]
            now[0] += 10.0
            return httpx.Response(200, json=_key())

        reviewer._client._transport = httpx.MockTransport(slow_key)
        with pytest.raises(OpenRouterReviewerError) as caught:
            reviewer.probe()
        assert caught.value.code == "timed_out"
        assert list(timeouts) == ["/api/v1/key"]
    finally:
        reviewer.close()


def test_transport_error_after_the_deadline_is_timed_out() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        time.sleep(0.05)
        raise httpx.ReadTimeout("synthetic", request=request)

    # The same transport error is unreachable inside the budget, timed out past it.
    for timeout_seconds, expected in ((10.0, "unreachable"), (0.005, "timed_out")):
        reviewer = OpenRouterReviewer(
            "secret",
            "example/vision",
            timeout_seconds=timeout_seconds,
            transport=httpx.MockTransport(handler),
        )
        try:
            with pytest.raises(OpenRouterReviewerError) as caught:
                reviewer.probe()
        finally:
            reviewer.close()
        assert caught.value.code == expected


def test_repeated_matches_keep_one_entry_and_are_unavailable() -> None:
    padded = _ENTRY[:-1] + ',"description":"' + "x" * 60_000 + '"}'
    body = ('{"data":[' + ",".join([padded] * 40) + "]}").encode()
    catalogue = module._Catalogue("example/vision")
    for start in range(0, len(body), 4_096):
        catalogue.feed(body[start : start + 4_096])
        # However many repeats arrive, at most the first match is retained.
        held = [value for value in vars(catalogue).values() if type(value) is dict]
        assert len(held) <= 1
        assert not any(type(value) is list for value in vars(catalogue).values())
    assert catalogue.finish() is None
    assert _probe_catalogue(body) == "model_unavailable"
    # Structure is still checked first: a broken tail outranks the repeat.
    assert _probe_catalogue(body[:-1]) == "malformed_response"


@pytest.mark.parametrize("call", ("probe", "run"))
def test_stream_ending_past_the_deadline_times_out(
    call: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000.0]
    monkeypatch.setattr(
        module, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time)
    )
    monkeypatch.setattr(module, "admit_cover_review_request", lambda *_args: _Request())
    late = "/api/v1/models" if call == "probe" else "/api/v1/chat/completions"

    def late_end(body: bytes) -> Iterator[bytes]:
        yield body
        now[0] += 11.0  # Every byte arrived in time; the end of stream did not.

    def handler(request: httpx.Request) -> httpx.Response:
        payload = (
            _key()
            if request.url.path == "/api/v1/key"
            else _models()
            if request.url.path == "/api/v1/models"
            else {
                "model": "example/vision",
                "choices": [{"message": {"content": "{}"}}],
            }
        )
        body = json.dumps(payload).encode()
        if request.url.path != late:
            return httpx.Response(200, content=body)
        return httpx.Response(200, stream=_Lazy(late_end(body)))

    reviewer = OpenRouterReviewer(
        "secret",
        "example/vision",
        timeout_seconds=10.0,
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(OpenRouterReviewerError) as caught:
            if call == "probe":
                reviewer.probe()
            else:
                reviewer.run(
                    openrouter_cover_profile("example/vision"),
                    b"i",
                    b"{}",
                    b"{}",
                    (),
                    charge=RecordingCharge(),
                )
    finally:
        reviewer.close()
    assert caught.value.code == "timed_out"


class _Lazy(httpx.SyncByteStream):
    def __init__(self, chunks: Iterator[bytes]) -> None:
        self.chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        yield from self.chunks


_CANARY = "private provider canary"


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    (
        (
            404,
            {"error": {"message": "No endpoints found matching your data policy"}},
            "data_policy_refused",
        ),
        (
            404,
            {
                "error": {
                    "message": _CANARY,
                    "metadata": {
                        "raw": "NO ENDPOINTS FOUND MATCHING YOUR DATA POLICY " + _CANARY
                    },
                }
            },
            "data_policy_refused",
        ),
        (404, None, "model_unavailable"),
        (
            404,
            {"error": {"message": "No endpoints found for " + _CANARY}},
            "model_unavailable",
        ),
        (
            400,
            {"error": {"message": "Too many images: " + _CANARY}},
            "image_limit_exceeded",
        ),
        (400, {"error": {"message": _CANARY}}, "request_refused"),
        (400, {"error": {"message": ["too many images"]}}, "request_refused"),
        (400, {"error": "too many images"}, "request_refused"),
        (
            400,
            {"error": {"message": "x", "metadata": {"raw": 1}, "z": "too many images"}},
            "request_refused",
        ),
        (400, b"too many images", "request_refused"),
        # Misshapen metadata is ignored; the message alone still matches.
        *(
            (
                400,
                {"error": {"message": "Too many images", "metadata": metadata}},
                "image_limit_exceeded",
            )
            for metadata in (None, "raw", [1], {"raw": 1}, {"raw": None})
        ),
        *(
            (
                404,
                {
                    "error": {
                        "message": "No endpoints found matching your data policy",
                        "metadata": metadata,
                    }
                },
                "data_policy_refused",
            )
            for metadata in (None, 7, {"raw": ["x"]})
        ),
        (400, b'{"error":{"message":"too many images \xff"}}', "request_refused"),
        (
            404,
            {
                "error": {
                    "message": "No endpoints found matching your data policy",
                    "metadata": {"raw": "x" * module._MAX_ERROR_RESPONSE},
                }
            },
            "model_unavailable",
        ),
        (500, {"error": {"message": "too many images"}}, "transport"),
        # Which limit a 402 reached, from its documented `limit_source`.
        *(
            (
                402,
                {
                    "error": {
                        "code": 402,
                        "message": _CANARY,
                        "metadata": {"limit_source": source},
                    }
                },
                expected,
            )
            for source, expected in (
                ("openrouter_credits", "quota_exhausted"),
                ("openrouter_key_limit", "spend_limit_reached"),
                ("openrouter_in_flight_budget", "rate_limited"),
                (_CANARY, "quota_exhausted"),
                (None, "quota_exhausted"),
            )
        ),
        (402, {"error": {"code": 402, "message": _CANARY}}, "quota_exhausted"),
        (402, b"", "quota_exhausted"),
        (
            402,
            {"error": {"message": _CANARY, "metadata": "openrouter_key_limit"}},
            "quota_exhausted",
        ),
        (
            400,
            {
                "error": {
                    "message": _CANARY,
                    "metadata": {"limit_source": "openrouter_key_limit"},
                }
            },
            "request_refused",
        ),
        (401, {"error": {"message": _CANARY}}, "invalid_key"),
        # A 403 accepted the key and blocked this request, whatever it says
        # (#2800): moderation, a guardrail, a region, or nothing at all.
        (403, {"error": {"message": _CANARY}}, "request_refused"),
        (403, b"", "request_refused"),
        (
            403,
            {
                "error": {
                    "code": 403,
                    "message": _CANARY,
                    "metadata": {
                        "reasons": [_CANARY],
                        "flagged_input": _CANARY,
                        "provider_name": _CANARY,
                        "model_slug": _CANARY,
                    },
                }
            },
            "request_refused",
        ),
        (
            403,
            {
                "error": {
                    "code": 403,
                    "message": _CANARY,
                    "metadata": {"error_type": "permission_denied"},
                }
            },
            "request_refused",
        ),
        # A spent budget is a 403 that names it; any other 403 is not one.
        *(
            (
                403,
                {
                    "error": {
                        "code": 403,
                        "message": _CANARY,
                        "metadata": {"limit_source": source},
                    }
                },
                expected,
            )
            for source, expected in (
                ("openrouter_guardrail_budget", "spend_limit_reached"),
                ("openrouter_workspace_budget", "spend_limit_reached"),
                ("openrouter_key_limit", "spend_limit_reached"),
                (_CANARY, "request_refused"),
                (None, "request_refused"),
            )
        ),
        (429, {"error": {"message": _CANARY}}, "rate_limited"),
        (502, {"error": {"message": _CANARY}}, "transport"),
    ),
    ids=lambda value: (
        str(value) if isinstance(value, str | int) else type(value).__name__
    ),
)
def test_documented_refusal_bodies_are_recognised_without_echo(
    status: int,
    body: object,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = (
        b""
        if body is None
        else body
        if isinstance(body, bytes)
        else json.dumps(body).encode()
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json=_key())
        if request.url.path == "/api/v1/models":
            return httpx.Response(200, json=_models())
        return httpx.Response(status, content=content)

    monkeypatch.setattr(module, "admit_cover_review_request", lambda *_args: _Request())
    reviewer = OpenRouterReviewer(
        "secret", "example/vision", transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(OpenRouterReviewerError) as caught:
            reviewer.run(
                openrouter_cover_profile("example/vision"),
                b"i",
                b"{}",
                b"{}",
                (),
                charge=RecordingCharge(),
            )
    finally:
        reviewer.close()
    assert caught.value.code == expected
    assert caught.value.args == (expected,)
    assert caught.value.__cause__ is None
    assert _CANARY not in repr(caught.value)


@dataclass(frozen=True)
class _Request:
    digest: str = "a" * 64


@pytest.mark.parametrize("reasoning_supported", (True, False))
def test_one_run_shapes_reasoning_from_one_immediate_probe_then_one_chat_call(
    monkeypatch: pytest.MonkeyPatch, reasoning_supported: bool
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json=_key())
        if request.url.path == "/api/v1/models":
            parameters = (
                ("structured_outputs", "reasoning")
                if reasoning_supported
                else ("structured_outputs",)
            )
            return httpx.Response(200, json=_models(supported_parameters=parameters))
        body = json.loads(request.content)
        assert body["model"] == "example/vision"
        assert body["max_tokens"] == 8192
        assert body["provider"] == {
            "require_parameters": True,
            "data_collection": "deny",
        }
        assert body["response_format"]["json_schema"]["strict"] is True
        if reasoning_supported:
            assert body["reasoning"] == {"effort": "minimal", "exclude": True}
        else:
            assert "reasoning" not in body
        return httpx.Response(
            200,
            json={
                "model": "example/vision",
                "choices": [{"message": {"content": '{"result":"ok"}'}}],
            },
        )

    monkeypatch.setattr(module, "admit_cover_review_request", lambda *_args: _Request())
    reviewer = OpenRouterReviewer(
        "secret", "example/vision", transport=httpx.MockTransport(handler)
    )
    try:
        reviewer.run(
            openrouter_cover_profile("example/vision"),
            b"instruction",
            b"{}",
            b"{}",
            (),
            charge=RecordingCharge(),
        )
    finally:
        reviewer.close()
    assert [request.url.path for request in requests] == [
        "/api/v1/key",
        "/api/v1/models",
        "/api/v1/chat/completions",
    ]


@pytest.mark.parametrize("pricing_available", ["full", "omitted_request", "absent"])
@pytest.mark.parametrize("response_kind", ["valid", "wrong_model", "duplicate"])
def test_description_text_model_needs_pricing_without_changing_cover_capability(
    pricing_available: str,
    response_kind: str,
) -> None:
    from mechanical_librarian.application.contained_reviewer_contract import (
        ContainedReviewRequest,
    )
    from mechanical_librarian.domain.description_advice import (
        DESCRIPTION_INSTRUCTION,
        DESCRIPTION_OUTPUT_SCHEMA,
        DescriptionAdviceInput,
        DescriptionPreferences,
        description_document,
    )

    packet = description_document(
        DescriptionAdviceInput(
            descriptions=("One synthetic provider description.",),
            preferences=DescriptionPreferences(),
        ).model_dump()
    )
    request_contract = ContainedReviewRequest(
        DESCRIPTION_INSTRUCTION, packet, DESCRIPTION_OUTPUT_SCHEMA
    )
    posted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json=_key())
        if request.url.path == "/api/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "example/text",
                            "architecture": {
                                "input_modalities": ["text"],
                                "output_modalities": ["text"],
                            },
                            "supported_parameters": ["structured_outputs"],
                            **(
                                {
                                    "pricing": {
                                        "prompt": "0.000001",
                                        "completion": "0.000002",
                                        **(
                                            {"request": "0"}
                                            if pricing_available == "full"
                                            else {}
                                        ),
                                    }
                                }
                                if pricing_available != "absent"
                                else {}
                            ),
                        }
                    ]
                },
            )
        posted.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "other/model"
                if response_kind == "wrong_model"
                else "example/text",
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"description":"First","description":"Rewritten text.","disposition":"ready"}'
                                if response_kind == "duplicate"
                                else '{"description":"Rewritten text.","disposition":"ready"}'
                            )
                        }
                    }
                ],
            },
        )

    reviewer = OpenRouterReviewer(
        "synthetic-secret", "example/text", transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="model_text_only"):
            reviewer.probe()
        if pricing_available == "absent":
            with pytest.raises(OpenRouterReviewerError, match="model_unavailable"):
                reviewer.probe_description()
            assert posted == []
            return
        status = reviewer.probe_description()
        assert status.prompt_price == "0.000001" and status.observed_at is not None
        assert status.request_price == ("0" if pricing_available == "full" else None)
        assert posted == []
        if response_kind != "valid":
            with pytest.raises(OpenRouterReviewerError, match="malformed_response"):
                reviewer.run_description(
                    openrouter_profile("example/text"),
                    DESCRIPTION_INSTRUCTION.encode(),
                    packet.encode(),
                    DESCRIPTION_OUTPUT_SCHEMA.encode(),
                    charge=RecordingCharge(),
                )
            assert len(posted) == 1
            return
        result = json.loads(
            reviewer.run_description(
                openrouter_profile("example/text"),
                DESCRIPTION_INSTRUCTION.encode(),
                packet.encode(),
                DESCRIPTION_OUTPUT_SCHEMA.encode(),
                charge=RecordingCharge(),
            )
        )
        assert result["request_sha256"] == request_contract.digest
        assert result["result"] == {
            "description": "Rewritten text.",
            "disposition": "ready",
        }
        assert len(posted) == 1
        assert posted[0]["provider"] == {
            "require_parameters": True,
            "allow_fallbacks": False,
            "max_price": {
                "prompt": 2.0,
                "completion": 4.0,
                **({"request": 0.0} if pricing_available == "full" else {}),
            },
        }
        assert posted[0]["model"] == "example/text"
        assert "image_url" not in json.dumps(posted)
        assert "synthetic-secret" not in json.dumps(posted)
    finally:
        reviewer.close()


@pytest.mark.parametrize(("price", "priced"), (("0.001", True), ("1000000", False)))
def test_a_worst_case_above_any_real_question_is_no_usable_price(
    price: str, priced: bool
) -> None:
    """A catalogue price that is merely high still bounds the question; one
    whose worst case passes the most any question costs is no usable price:
    the charge opens unpriced and the request carries no ceiling (ADR-0120)."""
    from mechanical_librarian.application.reviewer_spending import (
        MAX_QUESTION_COST,
    )
    from mechanical_librarian.domain.description_advice import (
        DESCRIPTION_INSTRUCTION,
        DESCRIPTION_OUTPUT_SCHEMA,
        DescriptionAdviceInput,
        DescriptionPreferences,
        description_document,
    )

    packet = description_document(
        DescriptionAdviceInput(
            descriptions=("One synthetic provider description.",),
            preferences=DescriptionPreferences(),
        ).model_dump()
    )
    posted: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json=_key())
        if request.url.path == "/api/v1/models":
            entry = _models("example/text")
            [model] = cast("list[dict[str, object]]", entry["data"])
            model["pricing"] = {"prompt": price, "completion": price}
            return httpx.Response(200, json=entry)
        posted.append(json.loads(request.content))
        return httpx.Response(500, json={})

    charge = RecordingCharge()
    reviewer = OpenRouterReviewer(
        "synthetic-secret", "example/text", transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(OpenRouterReviewerError):
            reviewer.run_description(
                openrouter_profile("example/text"),
                DESCRIPTION_INSTRUCTION.encode(),
                packet.encode(),
                DESCRIPTION_OUTPUT_SCHEMA.encode(),
                charge=charge,
            )
    finally:
        reviewer.close()
    [body] = posted
    [(_open, worst_case), _settled] = charge.calls
    provider = cast("dict[str, object]", body["provider"])
    if priced:
        assert worst_case is not None and 0 < worst_case <= MAX_QUESTION_COST
        assert provider["max_price"] == {"prompt": 2000.0, "completion": 2000.0}
    else:
        assert worst_case is None
        assert "max_price" not in provider


@pytest.mark.parametrize(
    "model",
    (
        "mistralai/ministral-3b-2512",
        "openai/gpt-5.6-luna",
        "mistralai/mistral-small-2603",
    ),
)
@pytest.mark.parametrize(
    "result_kind", ("valid", "invented", "wrong_model", "fenced", "duplicate_keys")
)
def test_real_cover_producer_admission_http_and_strict_observer(model, result_kind):
    from mechanical_librarian.application.cover_observation import (
        OUTPUT_SCHEMA_VERSION,
        TAXONOMY,
        observe_cover_packet,
    )
    from tests.support.cover_packet_cases import _packet_case

    packet, images = _packet_case(2)
    posted = []

    def handler(request):
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json=_key())
        if request.url.path == "/api/v1/models":
            return httpx.Response(200, json=_models(model))
        body = json.loads(request.content)
        posted.append(body)
        assert body["model"] == model
        assert body["max_tokens"] == 8192
        assert body["provider"] == {
            "require_parameters": True,
            "data_collection": "deny",
        }
        assert "reasoning" not in body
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
        if result_kind == "invented":
            result["observations"][0]["candidate_reference"] = "cover_ref_" + "0" * 64
        content = json.dumps(result)
        if result_kind == "fenced":
            content = "```json\n" + content + "\n```"
        if result_kind == "duplicate_keys":
            # #2535: an invented picture first, then the valid observations;
            # the repeated member is refused, never resolved to the last one.
            content = (
                '{"observations":[{"candidate_reference":"cover_ref_'
                + "0" * 64
                + '"}],'
                + content[1:]
            )
        return httpx.Response(
            200,
            json={
                "model": "example/other" if result_kind == "wrong_model" else model,
                "choices": [{"message": {"content": content}}],
            },
        )

    reviewer = OpenRouterReviewer(
        "synthetic-secret", model, transport=httpx.MockTransport(handler)
    )
    try:
        if result_kind == "valid":
            report = observe_cover_packet(
                openrouter_cover_profile(model),
                packet.document.encode(),
                images,
                partial(reviewer.run, charge=RecordingCharge()),
            )
            assert len(json.loads(report.document)["observations"]) == 2
        else:
            with pytest.raises((ValueError, OpenRouterReviewerError)) as refused:
                observe_cover_packet(
                    openrouter_cover_profile(model),
                    packet.document.encode(),
                    images,
                    partial(reviewer.run, charge=RecordingCharge()),
                )
            if result_kind == "duplicate_keys":
                # Refused by the adapter's parse, not later by admission.
                assert isinstance(refused.value, OpenRouterReviewerError)
                assert refused.value.code == "malformed_response"
    finally:
        reviewer.close()
    assert len(posted) == 1


def test_description_profile_bytes_remain_independent_of_cover_posture():
    assert openrouter_profile("example/text") == (
        b'{"engine":"openrouter","model":"example/text","schema_version":"openrouter-reviewer-profile-v1"}'
    )
    assert openrouter_cover_profile("example/text") != openrouter_profile(
        "example/text"
    )


@pytest.mark.parametrize(
    "value",
    ["0", "0.000002", None, "NaN", "Infinity", "-1", "1000001", {"usd": "1"}, 0],
)
def test_cover_prices_are_individually_observed_without_capability_rejection(value):
    document = _models()
    document["data"][0]["pricing"] = {
        "prompt": "0.000001",
        "completion": value,
        "image": "0.01",
    }
    requests = []

    def respond(request):
        requests.append((request.method, request.url.path))
        return httpx.Response(
            200, json=_key() if request.url.path == "/api/v1/key" else document
        )

    reviewer = OpenRouterReviewer(
        "secret", "example/vision", transport=httpx.MockTransport(respond)
    )
    try:
        status = reviewer.probe()
    finally:
        reviewer.close()
    assert status.prompt_price == "0.000001"
    assert status.image_price == "0.01"
    assert status.request_price is None
    assert status.completion_price == (value if value in ("0", "0.000002") else None)
    assert status.observed_at is not None
    assert requests == [("GET", "/api/v1/key"), ("GET", "/api/v1/models")]


@pytest.mark.parametrize("field", ["prompt", "completion", "request"])
@pytest.mark.parametrize(
    "value", [None, 0, {}, "", "NaN", "Infinity", "-1", "1000001", "0" * 41]
)
def test_description_rejects_present_invalid_prices(field, value):
    document = _models()
    document["data"][0]["pricing"] = {"prompt": "0", "completion": "0", "request": "0"}
    document["data"][0]["pricing"][field] = value
    requests = []

    def respond(request):
        requests.append(request.method)
        return httpx.Response(
            200, json=_key() if request.url.path == "/api/v1/key" else document
        )

    reviewer = OpenRouterReviewer(
        "secret", "example/vision", transport=httpx.MockTransport(respond)
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="model_unavailable"):
            reviewer.probe_description()
    finally:
        reviewer.close()
    assert requests == ["GET", "GET"]


@pytest.mark.parametrize("field", ["prompt", "completion"])
def test_description_requires_both_token_prices(field):
    document = _models()
    document["data"][0]["pricing"] = {"prompt": "0", "completion": "0"}
    del document["data"][0]["pricing"][field]
    reviewer = OpenRouterReviewer(
        "secret",
        "example/vision",
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, json=_key() if request.url.path == "/api/v1/key" else document
            )
        ),
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="model_unavailable"):
            reviewer.probe_description()
    finally:
        reviewer.close()


@pytest.mark.parametrize(
    "request_price",
    ["-1", "NaN", "abc", "1000001", 0, None],
    ids=["negative", "not_a_number", "malformed", "over_bound", "non_string", "null"],
)
def test_description_probe_refuses_present_invalid_request_fee(
    request_price: object,
) -> None:
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            posted.append(request.url.path)
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json=_key())
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "example/text",
                        "architecture": {
                            "input_modalities": ["text"],
                            "output_modalities": ["text"],
                        },
                        "supported_parameters": ["structured_outputs"],
                        "pricing": {
                            "prompt": "0.000001",
                            "completion": "0.000002",
                            "request": request_price,
                        },
                    }
                ]
            },
        )

    reviewer = OpenRouterReviewer(
        "synthetic-secret", "example/text", transport=httpx.MockTransport(handler)
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="model_unavailable"):
            reviewer.probe_description()
    finally:
        reviewer.close()
    assert posted == []


@pytest.mark.parametrize(
    "answer",
    [
        "valid",
        "no_usage",
        "wrong_model",
        "duplicate",
        "not_object",
        "truncated",
        "truncated_no_usage",
        "oversized",
        "not_json",
        "timeout",
        "unsent",
    ],
)
def test_taste_build_sends_the_admitted_request_only_to_the_exact_model(
    answer: str,
) -> None:
    from mechanical_librarian.application.cover_taste_contract import (
        TASTE_OUTPUT_SCHEMA,
        TasteChargeUnknownError,
    )
    from mechanical_librarian.application.reviewer_contracts import (
        openrouter_taste_profile,
    )

    request = _taste_request()
    posted: list[dict[str, object]] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        if http_request.url.path == "/api/v1/key":
            return httpx.Response(200, json=_key())
        if http_request.url.path == "/api/v1/models":
            return httpx.Response(200, json=_models())
        posted.append(json.loads(http_request.content))
        if answer == "timeout":
            raise httpx.ReadTimeout("synthetic", request=http_request)
        if answer == "unsent":
            raise httpx.ConnectError("synthetic", request=http_request)
        if answer == "oversized":
            return httpx.Response(200, content=b" " * (1_048_576 + 1))
        if answer == "not_json":
            return httpx.Response(200, content=b"<html>")
        content = {
            "duplicate": '{"sections":{},"sections":{}}',
            "not_object": "[]",
            # Content cut at the output token limit (R6).
            "truncated": json.dumps(_TASTE_OUTPUT)[:40],
            "truncated_no_usage": json.dumps(_TASTE_OUTPUT)[:40],
        }.get(answer, json.dumps(_TASTE_OUTPUT))
        usage = answer not in {"no_usage", "truncated_no_usage"}
        return httpx.Response(
            200,
            json={
                "model": "other/model" if answer == "wrong_model" else "example/vision",
                "choices": [{"message": {"content": content}}],
                **({"usage": {"total_tokens": 10}} if usage else {}),
            },
        )

    reviewer = OpenRouterReviewer(
        "synthetic-secret", "example/vision", transport=httpx.MockTransport(handler)
    )
    profile = openrouter_taste_profile("example/vision")
    try:
        if answer in {"timeout", "oversized", "not_json"}:
            # A 200 whose body cannot be read reports no usage either.
            with pytest.raises(TasteChargeUnknownError):
                reviewer.run_taste_build(profile, request, charge=RecordingCharge())
            return
        if answer == "unsent":
            with pytest.raises(OpenRouterReviewerError, match="unreachable"):
                reviewer.run_taste_build(profile, request, charge=RecordingCharge())
            return
        if answer in {
            "wrong_model",
            "duplicate",
            "not_object",
            "truncated",
            "truncated_no_usage",
        }:
            # OpenRouter answered: the reply is an unusable profile, never a
            # provider failure, and says whether usage was reported.
            unusable = reviewer.run_taste_build(
                profile, request, charge=RecordingCharge()
            )
            assert unusable.result is None
            assert unusable.usage_reported is (answer != "truncated_no_usage")
            return
        reply = reviewer.run_taste_build(profile, request, charge=RecordingCharge())
        assert reply.result == _TASTE_OUTPUT
        assert reply.usage_reported is (answer == "valid")
        [body] = posted
        assert body["model"] == "example/vision"
        assert body["max_tokens"] == 4096
        assert body["provider"] == {
            "require_parameters": True,
            "data_collection": "deny",
        }
        assert body["response_format"] == {
            "type": "json_schema",
            "json_schema": {
                "name": "cover_taste_profile",
                "strict": True,
                "schema": json.loads(TASTE_OUTPUT_SCHEMA),
            },
        }
        [message] = cast("list[dict[str, list[dict[str, Any]]]]", body["messages"])
        text, *images = message["content"]
        assert text["text"].endswith(request.packet_document)
        assert [image["image_url"]["url"] for image in images] == list(
            request.data_urls()
        )
        # Never a PNG, path or title: only the admitted JPEGs and packet.
        assert "image/png" not in json.dumps(body)
    finally:
        reviewer.close()


def test_taste_build_refuses_another_profile_or_an_unadmitted_request() -> None:
    from mechanical_librarian.application.reviewer_contracts import (
        openrouter_profile,
        openrouter_taste_profile,
    )

    reviewer = OpenRouterReviewer(
        "synthetic-secret",
        "example/vision",
        transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="profile_mismatch"):
            reviewer.run_taste_build(
                openrouter_profile("example/vision"),
                _taste_request(),
                charge=RecordingCharge(),
            )
        with pytest.raises(OpenRouterReviewerError, match="malformed_request"):
            reviewer.run_taste_build(
                openrouter_taste_profile("example/vision"),
                SimpleNamespace(),  # type: ignore[arg-type]
                charge=RecordingCharge(),
            )
    finally:
        reviewer.close()


@pytest.mark.parametrize(
    "answer", ["valid", "no_usage", "wrong_model", "no_content", "timeout"]
)
def test_taste_judge_sends_the_admitted_request_only_to_the_exact_model(
    answer: str,
) -> None:
    """A judgement carries up to 13 sealed PNGs under its own strict schema;
    the reply text is admitted by the caller (#1372 PR 4, J3, J4)."""
    from mechanical_librarian.application.cover_taste_contract import (
        TasteChargeUnknownError,
    )
    from mechanical_librarian.application.cover_taste_judge_contract import (
        TASTE_JUDGE_OUTPUT_SCHEMA,
    )
    from mechanical_librarian.application.reviewer_contracts import (
        openrouter_taste_judge_profile,
    )
    from tests.support.cover_taste import judge_request

    request = judge_request(12)
    verdict = '{"candidate":null,"confidence":70,"decision":"abstain","rules":[2]}'
    posted: list[dict[str, object]] = []

    def handler(http_request: httpx.Request) -> httpx.Response:
        if http_request.url.path == "/api/v1/key":
            return httpx.Response(200, json=_key())
        if http_request.url.path == "/api/v1/models":
            return httpx.Response(200, json=_models())
        posted.append(json.loads(http_request.content))
        if answer == "timeout":
            raise httpx.ReadTimeout("synthetic", request=http_request)
        message = {} if answer == "no_content" else {"content": verdict}
        return httpx.Response(
            200,
            json={
                "model": "other/model" if answer == "wrong_model" else "example/vision",
                "choices": [{"message": message}],
                **({} if answer == "no_usage" else {"usage": {"total_tokens": 9}}),
            },
        )

    reviewer = OpenRouterReviewer(
        "synthetic-secret", "example/vision", transport=httpx.MockTransport(handler)
    )
    profile = openrouter_taste_judge_profile("example/vision")
    try:
        if answer == "timeout":
            with pytest.raises(TasteChargeUnknownError):
                reviewer.run_taste_judge(profile, request, charge=RecordingCharge())
            return
        reply = reviewer.run_taste_judge(profile, request, charge=RecordingCharge())
        assert reply.usage_reported is (answer != "no_usage")
        if answer in {"wrong_model", "no_content"}:
            assert reply.text is None
            return
        assert reply.text == verdict
        [body] = posted
        assert body["model"] == "example/vision"
        assert body["max_tokens"] == 512
        assert body["provider"] == {
            "require_parameters": True,
            "data_collection": "deny",
        }
        assert body["response_format"] == {
            "type": "json_schema",
            "json_schema": {
                "name": "cover_taste_verdict",
                "strict": True,
                "schema": json.loads(TASTE_JUDGE_OUTPUT_SCHEMA),
            },
        }
        [message] = cast("list[dict[str, list[dict[str, Any]]]]", body["messages"])
        text, *images = message["content"]
        assert text["text"].endswith(request.packet_document)
        urls = [image["image_url"]["url"] for image in images]
        assert len(urls) == 13
        assert urls == list(request.data_urls())
        assert all(url.startswith("data:image/png;base64,") for url in urls)
        # Only opaque references travel: never the consideration's own.
        for _opaque, real in request.references:
            assert real not in json.dumps(body)
    finally:
        reviewer.close()


def test_taste_judge_refuses_another_profile_or_an_unadmitted_request() -> None:
    from mechanical_librarian.application.reviewer_contracts import (
        openrouter_taste_judge_profile,
        openrouter_taste_profile,
    )
    from tests.support.cover_taste import judge_request

    reviewer = OpenRouterReviewer(
        "synthetic-secret",
        "example/vision",
        transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="profile_mismatch"):
            reviewer.run_taste_judge(
                openrouter_taste_profile("example/vision"),
                judge_request(),
                charge=RecordingCharge(),
            )
        with pytest.raises(OpenRouterReviewerError, match="malformed_request"):
            reviewer.run_taste_judge(
                openrouter_taste_judge_profile("example/vision"),
                SimpleNamespace(),  # type: ignore[arg-type]
                charge=RecordingCharge(),
            )
    finally:
        reviewer.close()


# --- A question counted once it is sent (#2189) -------------------------------


def _bounded(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    monotonic: Callable[[], float] = time.monotonic,
) -> BoundedTransport:
    return BoundedTransport(
        "https://openrouter.ai",
        {},
        transport=httpx.MockTransport(handler),
        timeout_seconds=30.0,
        monotonic=monotonic,
    )


_WORST_CASE = 1_000


def _usage(_response: dict[str, object]) -> int:
    return 7


def _ask(
    transport: BoundedTransport,
    sent: list[int],
    charge: RecordingCharge | None = None,
) -> dict[str, object]:
    return transport.completion(
        "/api/v1/chat/completions",
        1024,
        transport.deadline(),
        {"question": 1},
        worst_case=_WORST_CASE,
        charge=RecordingCharge() if charge is None else charge,
        usage=_usage,
        sent=lambda: sent.append(1),
    )


@pytest.mark.parametrize(
    ("status", "closed"),
    (
        (200, ("settle", 7)),
        (401, ("release", None)),
        (429, ("release", None)),
        (402, ("release", None)),
        (404, ("release", None)),
        (408, ("settle", None)),
        (500, ("settle", None)),
        (302, ("settle", None)),
    ),
)
def test_any_response_means_the_question_was_sent_once(
    status: int, closed: tuple[str, int | None]
) -> None:
    """Every response counts the question; its charge is settled at the
    reported cost on a 200, released on a 4xx other than 408, and settled
    unconfirmed otherwise (ADR-0120)."""
    sent: list[int] = []
    charge = RecordingCharge()
    transport = _bounded(lambda _request: httpx.Response(status, json={}))
    try:
        if status == 200:
            assert _ask(transport, sent, charge) == {}
        else:
            with pytest.raises(OpenRouterReviewerError):
                _ask(transport, sent, charge)
    finally:
        transport.close()
    assert sent == [1]
    assert charge.calls == [("open", _WORST_CASE), closed]


@pytest.mark.parametrize(
    ("error", "counted", "released"),
    (
        (httpx.ReadTimeout, 1, False),
        (httpx.ReadError, 1, False),
        (httpx.RemoteProtocolError, 1, False),
        (httpx.ConnectError, 0, True),
        (httpx.ConnectTimeout, 0, True),
        (httpx.WriteTimeout, 0, False),
        (httpx.PoolTimeout, 0, False),
        (httpx.LocalProtocolError, 0, False),
    ),
    ids=(
        "read_timeout",
        "read_error",
        "remote_protocol",
        "connect_error",
        "connect_timeout",
        "write_timeout",
        "pool_timeout",
        "local_protocol",
    ),
)
def test_a_transport_failure_counts_only_a_read_after_the_question_left(
    error: type[httpx.TransportError], counted: int, released: bool
) -> None:
    """A transport that reports no trace events (MockTransport) shows a sent
    question only by a failed read; a failure to connect or to write it, or
    to get a connection at all, sent nothing. Only a failure to connect
    proves nothing was charged, so only that releases the charge; any other
    loss settles it unconfirmed (ADR-0120)."""
    sent: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        raise error("synthetic", request=request)

    charge = RecordingCharge()
    transport = _bounded(handler)
    try:
        with pytest.raises(OpenRouterReviewerError):
            _ask(transport, sent, charge)
    finally:
        transport.close()
    assert sent == [1] * counted
    assert charge.calls == [
        ("open", _WORST_CASE),
        ("release", None) if released else ("settle", None),
    ]


def test_a_question_past_its_deadline_is_never_sent() -> None:
    sent: list[int] = []
    asked: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return httpx.Response(200, json={})

    transport = _bounded(handler)
    try:
        with pytest.raises(OpenRouterReviewerError, match="^timed_out$"):
            transport.completion(
                "/api/v1/chat/completions",
                1024,
                time.monotonic() - 1,
                {},
                worst_case=_WORST_CASE,
                charge=RecordingCharge(),
                usage=_usage,
                sent=lambda: sent.append(1),
            )
    finally:
        transport.close()
    assert (sent, asked) == ([], [])


class _FailingBody(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b'{"partial":'
        raise httpx.ReadError("synthetic")


@pytest.mark.parametrize(
    "failure", ("read_error", "deadline"), ids=("read_error", "deadline")
)
def test_a_body_that_fails_after_its_headers_is_counted_once(failure: str) -> None:
    """The response's headers count the question; a body that then fails or
    runs past the deadline does not count it again."""
    sent: list[int] = []
    if failure == "read_error":
        transport = _bounded(
            lambda _request: httpx.Response(200, stream=_FailingBody())
        )
        code = "unreachable"
    else:
        # The call starts at 0 (the count itself takes no time) and its body
        # arrives after the 30-second budget.
        moments = [0.0] * 7
        transport = _bounded(
            lambda _request: httpx.Response(200, json={}),
            monotonic=lambda: moments.pop(0) if moments else 31.0,
        )
        code = "timed_out"
    try:
        with pytest.raises(OpenRouterReviewerError, match=f"^{code}$"):
            _ask(transport, sent)
    finally:
        transport.close()
    assert sent == [1]


@pytest.mark.parametrize(
    ("answer", "outcome", "counted"),
    (
        ("valid", "answer", 1),
        ("unreadable", "unknown_charge", 1),
        ("refused", "rate_limited", 1),
        ("timeout", "unknown_charge", 1),
        ("unsent", "unreachable", 0),
    ),
    ids=("valid", "unreadable", "refused", "timeout", "unsent"),
)
def test_a_charged_requests_outcome_is_the_same_with_or_without_a_count(
    answer: str, outcome: str, counted: int
) -> None:
    """Counting a sent completion changes nothing a taste completion decides
    about its charge (#2279)."""
    from mechanical_librarian.application.cover_taste_contract import (
        TasteChargeUnknownError,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if answer == "timeout":
            raise httpx.ReadTimeout("synthetic", request=request)
        if answer == "unsent":
            raise httpx.ConnectError("synthetic", request=request)
        if answer == "refused":
            return httpx.Response(429)
        if answer == "unreadable":
            return httpx.Response(200, content=b"{not json")
        return httpx.Response(200, json={"usage": {}})

    def charged(on_sent: Callable[[], object] | None) -> str:
        transport = _bounded(handler)
        try:
            transport.completion(
                "/api/v1/chat/completions",
                1024,
                transport.deadline(),
                {"question": 1},
                worst_case=_WORST_CASE,
                charge=RecordingCharge(),
                usage=_usage,
                phase_seconds=30.0,
                sent=on_sent,
                taste=True,
            )
            return "answer"
        except TasteChargeUnknownError:
            return "unknown_charge"
        except OpenRouterReviewerError as error:
            return error.code
        finally:
            transport.close()

    sent: list[int] = []
    assert charged(None) == outcome
    assert charged(lambda: sent.append(1)) == outcome
    assert sent == [1] * counted


# A real socket: httpcore reports the written body by its trace event.


class _Held(http.server.BaseHTTPRequestHandler):
    """Reads the whole request, then answers 200 only once the client has
    counted it as sent, 503 if that never comes; or, `close`, answers
    nothing."""

    sent: threading.Event
    close = False

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.close:
            self.close_connection = True
            return
        counted = self.sent.wait(2.0)
        self.send_response(200 if counted else 503)
        body = b"{}"
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        return None


@contextmanager
def _server(close: bool = False) -> Iterator[tuple[str, threading.Event]]:
    event = threading.Event()
    handler = type("Handler", (_Held,), {"sent": event, "close": close})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", event
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _real(origin: str) -> BoundedTransport:
    return BoundedTransport(origin, {}, transport=None, timeout_seconds=5.0)


def test_a_question_is_counted_once_its_body_is_written() -> None:
    """The server answers only after the count, so the count came when the
    body was written, before any response: counting at the response alone
    would leave it waiting, and the answer would be refused."""
    sent: list[int] = []
    with _server() as (origin, event):

        def count() -> None:
            sent.append(1)
            event.set()

        transport = _real(origin)
        try:
            response = transport.completion(
                "/question",
                1024,
                transport.deadline(),
                {"question": 1},
                worst_case=_WORST_CASE,
                charge=RecordingCharge(),
                usage=_usage,
                sent=count,
            )
        finally:
            transport.close()
    assert (response, sent) == ({}, [1])


def test_a_slow_count_never_turns_an_answer_into_a_timeout() -> None:
    """A count can wait on a busy store. That wait is added to the deadline,
    so the answer survives however long it takes, and it is counted once."""
    now = [0.0]
    sent: list[int] = []

    def count() -> None:
        # The store is busy for longer than the whole 30-second budget.
        now[0] += 60.0
        sent.append(1)

    transport = _bounded(
        lambda _request: httpx.Response(200, json={"answer": "kept"}),
        monotonic=lambda: now[0],
    )
    try:
        response = transport.completion(
            "/api/v1/chat/completions",
            1024,
            transport.deadline(),
            {"question": 1},
            worst_case=_WORST_CASE,
            charge=RecordingCharge(),
            usage=_usage,
            sent=count,
        )
    finally:
        transport.close()
    assert (response, sent) == ({"answer": "kept"}, [1])


def test_a_slow_count_still_reads_the_refusal_it_was_sent() -> None:
    """The refusal's body is read against the deadline the count extended, so
    a count longer than the whole budget still lets it name the refusal."""
    now = [0.0]
    sent: list[int] = []

    def count() -> None:
        now[0] += 60.0
        sent.append(1)

    transport = BoundedTransport(
        "https://openrouter.ai",
        {},
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(400, content=b"named")
        ),
        timeout_seconds=30.0,
        refusal=(
            64,
            lambda _status, body: "model_unavailable" if body == b"named" else None,
        ),
        monotonic=lambda: now[0],
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="^model_unavailable$"):
            transport.completion(
                "/api/v1/chat/completions",
                1024,
                transport.deadline(),
                {"question": 1},
                worst_case=_WORST_CASE,
                charge=RecordingCharge(),
                usage=_usage,
                sent=count,
            )
    finally:
        transport.close()
    assert sent == [1]


def test_a_slow_count_never_turns_a_lost_answer_into_a_timeout() -> None:
    """A read that fails after the question was sent is named against the
    deadline the count extended: the connection was lost, it did not run
    out of time."""
    now = [0.0]
    sent: list[int] = []

    def count() -> None:
        now[0] += 60.0
        sent.append(1)

    def drop(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("dropped", request=request)

    transport = _bounded(drop, monotonic=lambda: now[0])
    try:
        with pytest.raises(OpenRouterReviewerError, match="^unreachable$"):
            transport.completion(
                "/api/v1/chat/completions",
                1024,
                transport.deadline(),
                {"question": 1},
                worst_case=_WORST_CASE,
                charge=RecordingCharge(),
                usage=_usage,
                sent=count,
            )
    finally:
        transport.close()
    assert sent == [1]


def test_a_slow_charge_open_never_turns_an_answer_into_a_timeout() -> None:
    """Opening the charge is a database write that can wait on a busy store.
    The time it takes is added to the completion's deadline, so a wait
    longer than the whole budget still lets the answer through, settled at
    its reported cost (ADR-0120)."""
    now = [0.0]

    def busy() -> None:
        now[0] += 60.0

    charge = RecordingCharge(on_open=busy)
    transport = _bounded(
        lambda _request: httpx.Response(200, json={"answer": "kept"}),
        monotonic=lambda: now[0],
    )
    try:
        response = transport.completion(
            "/api/v1/chat/completions",
            1024,
            transport.deadline(),
            {"question": 1},
            worst_case=_WORST_CASE,
            charge=charge,
            usage=_usage,
        )
    finally:
        transport.close()
    assert response == {"answer": "kept"}
    assert charge.calls == [("open", _WORST_CASE), ("settle", 7)]


def test_a_slow_count_at_the_written_body_keeps_the_answer() -> None:
    """On a real socket the count comes when the body is written, before the
    server answers; a count longer than the whole budget still keeps it."""
    sent: list[int] = []
    with _server() as (origin, event):

        def count() -> None:
            sent.append(1)
            event.set()
            time.sleep(1.5)

        transport = BoundedTransport(origin, {}, transport=None, timeout_seconds=1.0)
        try:
            response = transport.completion(
                "/question",
                1024,
                transport.deadline(),
                {"question": 1},
                worst_case=_WORST_CASE,
                charge=RecordingCharge(),
                usage=_usage,
                sent=count,
            )
        finally:
            transport.close()
    assert (response, sent) == ({}, [1])


def test_a_question_read_and_then_dropped_is_counted_once() -> None:
    sent: list[int] = []
    with _server(close=True) as (origin, _event):
        transport = _real(origin)
        try:
            with pytest.raises(
                OpenRouterReviewerError, match="^unreachable$"
            ) as caught:
                _ask(transport, sent)
        finally:
            transport.close()
    assert isinstance(caught.value.__cause__, httpx.RemoteProtocolError)
    assert sent == [1]


def test_a_question_answered_before_its_body_was_written_is_not_counted() -> None:
    """The server refuses after the headers and resets the connection, so the
    large body fails while being written; httpcore still reads the early 413,
    which must not count the question as sent."""
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(5.0)
        port = server.getsockname()[1]

        def refuse() -> None:
            connection, _address = server.accept()
            with connection:
                connection.settimeout(5.0)
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = connection.recv(65_536)
                    if not chunk:
                        return
                    head += chunk
                connection.sendall(
                    b"HTTP/1.1 413 Payload Too Large\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n"
                )
                connection.shutdown(socket.SHUT_WR)
                time.sleep(0.2)
                # Reset rather than close, so the rest of the body fails.
                connection.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )

        thread = threading.Thread(target=refuse, daemon=True)
        thread.start()
        sent: list[int] = []
        transport = _real(f"http://127.0.0.1:{port}")
        try:
            # A 4xx the provider names no reason for is its own refusal
            # (#2279).
            with pytest.raises(OpenRouterReviewerError, match="^request_refused$"):
                transport.completion(
                    "/question",
                    1024,
                    transport.deadline(),
                    # Far past what loopback socket buffers hold.
                    {"question": "a" * 32_000_000},
                    worst_case=_WORST_CASE,
                    charge=RecordingCharge(),
                    usage=_usage,
                    sent=lambda: sent.append(1),
                )
        finally:
            transport.close()
            thread.join(5)
    assert sent == []


def test_a_question_to_a_closed_port_is_not_counted() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    sent: list[int] = []
    transport = _real(f"http://127.0.0.1:{port}")
    try:
        with pytest.raises(OpenRouterReviewerError, match="^unreachable$") as caught:
            _ask(transport, sent)
    finally:
        transport.close()
    assert isinstance(caught.value.__cause__, httpx.ConnectError)
    assert sent == []


# Each runner counts only its question, never the lookups before it.


def _priced(model: str) -> dict[str, object]:
    catalogue = _models(model)
    entry = cast("list[dict[str, object]]", catalogue["data"])[0]
    entry["pricing"] = {"prompt": "0.000001", "completion": "0.000002"}
    return catalogue


def _call(
    reviewer: OpenRouterReviewer,
    task: str,
    sent: Callable[[], object],
    charge: RecordingCharge,
) -> None:
    from mechanical_librarian.application.reviewer_contracts import (
        openrouter_taste_judge_profile,
    )
    from mechanical_librarian.domain.description_advice import (
        DESCRIPTION_INSTRUCTION,
        DESCRIPTION_OUTPUT_SCHEMA,
    )
    from tests.support import lab_reviewers
    from tests.support.cover_taste import judge_request

    if task == "cover":
        reviewer.run(
            openrouter_cover_profile("example/vision"),
            b"instruction",
            b"{}",
            b"{}",
            (),
            sent=sent,
            charge=charge,
        )
    elif task == "description":
        reviewer.run_description(
            openrouter_profile("example/vision"),
            DESCRIPTION_INSTRUCTION.encode(),
            lab_reviewers.description_packet().encode(),
            DESCRIPTION_OUTPUT_SCHEMA.encode(),
            sent=sent,
            charge=charge,
        )
    else:
        reviewer.run_taste_judge(
            openrouter_taste_judge_profile("example/vision"),
            judge_request(),
            sent=sent,
            charge=charge,
        )


@pytest.mark.parametrize(
    "task",
    ("cover", "description", "taste_judge"),
    ids=("cover", "description", "taste_judge"),
)
@pytest.mark.parametrize(
    "lookup",
    ("answered", "invalid_key", "other_model"),
    ids=("answered", "invalid_key", "other_model"),
)
def test_each_runner_counts_its_question_after_the_lookups(
    monkeypatch: pytest.MonkeyPatch, task: str, lookup: str
) -> None:
    """The question is counted once, after the key and catalogue lookups,
    when its completion is posted; a lookup that refuses sends no question,
    counts nothing and opens no charge (ADR-0120)."""
    events: list[str] = []
    charge = RecordingCharge(on_open=lambda: events.append("opened"))

    def handler(request: httpx.Request) -> httpx.Response:
        events.append(request.url.path)
        if request.url.path == "/api/v1/key":
            if lookup == "invalid_key":
                return httpx.Response(401)
            return httpx.Response(200, json=_key())
        if request.url.path == "/api/v1/models":
            model = "example/other" if lookup == "other_model" else "example/vision"
            return httpx.Response(200, json=_priced(model))
        content = (
            '{"description":"Rewritten text.","disposition":"ready"}'
            if task == "description"
            else '{"result":"ok"}'
        )
        return httpx.Response(
            200,
            json={
                "model": "example/vision",
                "choices": [{"message": {"content": content}}],
                "usage": {"total_tokens": 9},
            },
        )

    monkeypatch.setattr(module, "admit_cover_review_request", lambda *_args: _Request())
    reviewer = OpenRouterReviewer(
        "synthetic-secret", "example/vision", transport=httpx.MockTransport(handler)
    )
    try:
        if lookup == "answered":
            _call(reviewer, task, lambda: events.append("sent"), charge)
        else:
            with pytest.raises(OpenRouterReviewerError):
                _call(reviewer, task, lambda: events.append("sent"), charge)
    finally:
        reviewer.close()
    assert (
        events
        == {
            "answered": [
                "/api/v1/key",
                "/api/v1/models",
                "opened",
                "/api/v1/chat/completions",
                "sent",
            ],
            "invalid_key": ["/api/v1/key"],
            "other_model": ["/api/v1/key", "/api/v1/models"],
        }[lookup]
    )
    # The reply's usage names no cost, so the question settles unconfirmed.
    assert [name for name, _amount in charge.calls] == (
        ["open", "settle"] if lookup == "answered" else []
    )
    if lookup == "answered":
        assert charge.calls[1] == ("settle", None)
        assert charge.calls[0][1] is not None and charge.calls[0][1] > 0


@pytest.mark.parametrize(
    ("usage", "cost"),
    (
        ({"cost": 0.0012}, 1_200_000),
        ({"cost": 3}, 3_000_000_000),
        ({"cost": 0.0012, "is_byok": False}, 1_200_000),
        (
            {
                "cost": 0.0001,
                "is_byok": True,
                "cost_details": {"upstream_inference_cost": 0.002},
            },
            2_100_000,
        ),
        ({"cost": 0.0001, "is_byok": True}, None),
        ({"cost": 0.0001, "is_byok": 1}, None),
        ({}, None),
        ({"cost": -0.1}, None),
        ({"cost": True}, None),
        ({"cost": "0.0012"}, None),
        ({"cost": float("nan")}, None),
        ({"cost": float("inf")}, None),
        ({"cost": 10_001}, None),
        (None, None),
    ),
)
def test_a_replys_reported_cost_settles_its_charge_once(
    usage: dict[str, object] | None, cost: int | None
) -> None:
    """The charge opens at the catalogue's worst case and settles at the
    cost the reply reports, adding the upstream cost on the owner's own
    provider key; a missing or malformed cost settles unconfirmed
    (ADR-0120)."""
    from mechanical_librarian.domain.description_advice import (
        DESCRIPTION_INSTRUCTION,
        DESCRIPTION_OUTPUT_SCHEMA,
    )
    from tests.support import lab_reviewers

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json=_key())
        if request.url.path == "/api/v1/models":
            return httpx.Response(200, json=_priced("example/vision"))
        body: dict[str, object] = {
            "model": "example/vision",
            "choices": [
                {
                    "message": {
                        "content": '{"description":"Rewritten text.",'
                        '"disposition":"ready"}'
                    }
                }
            ],
        }
        if usage is not None:
            body["usage"] = usage
        # NaN and Infinity as Python writes them, which JSON does not allow.
        return httpx.Response(200, content=json.dumps(body).encode())

    charge = RecordingCharge()
    reviewer = OpenRouterReviewer(
        "synthetic-secret", "example/vision", transport=httpx.MockTransport(handler)
    )
    try:
        reviewer.run_description(
            openrouter_profile("example/vision"),
            DESCRIPTION_INSTRUCTION.encode(),
            lab_reviewers.description_packet().encode(),
            DESCRIPTION_OUTPUT_SCHEMA.encode(),
            charge=charge,
        )
    finally:
        reviewer.close()
    [(opened, worst_case), closed] = charge.calls
    assert opened == "open" and worst_case is not None and worst_case > 0
    assert closed == ("settle", cost)
