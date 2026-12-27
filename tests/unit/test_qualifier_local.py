"""The model qualifier's local engine (a llama.cpp server), against fakes only.

No test reaches a model: the llama.cpp server and OpenRouter are both
``httpx`` MockTransports, and the pack is the qualifier tests' synthetic one.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripts import model_qualifier as mq
from scripts import qualifier_local as ql

from tests.support import qualifier_packs
from tests.support import qualifier_replies as base
from tests.support.qualifier_replies import (
    _DEFAULT_REPLIES,
    KEY,
    Fake,
    _code,
    _verdicts,
)

# The qualifier tests' synthetic, answered and sealed pack and key file.
key_file = base.key_file
october_covers = qualifier_packs.october_covers
october_picks = qualifier_packs.october_picks
pack = qualifier_packs.pack
sealed = base.sealed

ALIAS = "local-vision-model"
ORIGIN = "http://127.0.0.1:8080"
ALL_TASKS = "cover,description,taste-profile,suggestions"


class Server:
    """llama.cpp's server: ``/props`` and chat completions, recording posts."""

    def __init__(self, model: Path) -> None:
        self.props: dict[str, Any] = {
            "model_alias": ALIAS,
            "model_path": str(model),
            "model_ftype": "Q4_K_M",
            "build_info": "b7000-abcdef0",
            "chat_template": "{{ messages }}",
            "total_slots": 1,
            "modalities": {"vision": True, "audio": False},
            "default_generation_settings": {"n_ctx": 65536},
        }
        self.posts: list[httpx.Request] = []
        self.reply: Callable[[dict[str, Any], str], Any] = self.answer
        self.on_post: Callable[[int], None] | None = None

    def answer(self, body: dict[str, Any], content: str) -> dict[str, Any]:
        return {
            "model": ALIAS,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": content},
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    def respond(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/props":
            return httpx.Response(200, json=self.props)
        assert (request.method, request.url.path) == ("POST", "/v1/chat/completions")
        self.posts.append(request)
        if self.on_post is not None:
            self.on_post(len(self.posts))
        body = json.loads(request.content)
        name = body["response_format"]["json_schema"]["name"]
        reply = self.reply(body, _DEFAULT_REPLIES[name](body))
        return (
            reply
            if isinstance(reply, httpx.Response)
            else httpx.Response(200, json=reply)
        )

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.posts]


class Both:
    """One transport factory for both services, routed by host."""

    def __init__(self, server: Server, fake: Fake) -> None:
        self.server = server
        self.fake = fake
        self.requests: list[httpx.Request] = []

    def __call__(self) -> httpx.BaseTransport:
        def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.host == "openrouter.ai":
                return self.fake.respond(request)
            assert (request.url.host, request.url.port) == ("127.0.0.1", 8080)
            return self.server.respond(request)

        return httpx.MockTransport(respond)


@pytest.fixture
def files(tmp_path: Path) -> tuple[Path, Path]:
    model = tmp_path / "models" / "Local-Vision-Q4_K_M.gguf"
    model.parent.mkdir()
    model.write_bytes(b"GGUF synthetic model weights")
    projector = model.parent / "mmproj-Local-Vision-F16.gguf"
    projector.write_bytes(b"GGUF synthetic projector")
    return model, projector


@pytest.fixture
def server(files: tuple[Path, Path]) -> Server:
    return Server(files[0])


def _options(
    sealed: Path,
    projector: Path | None,
    *extra: str,
    key_file: Path | None = None,
    tasks: str = ALL_TASKS,
) -> list[str]:
    options = ["--pack", str(sealed), "--candidate", f"llamacpp:{ALIAS}"]
    options += ["--tasks", tasks]
    if key_file is not None:
        options += ["--openrouter-key-file", str(key_file)]
    if projector is not None:
        options += ["--local-projector-file", str(projector)]
    return [*options, *extra]


def _main(args: list[str], transport: Both) -> tuple[int, str]:
    out = io.StringIO()
    return mq.main(args, out=out, transport=transport), out.getvalue()


def _refused(args: list[str], transport: Both) -> str:
    with pytest.raises(mq.pack.PackRefused) as refusal:
        _main(args, transport)
    return str(refusal.value)


def _run(
    options: list[str], output: Path, transport: Both
) -> tuple[int, str, dict[str, Any], str]:
    _status, preflight = _main(["preflight", *options], transport)
    code, text = _main(
        ["run", *options, "--output", str(output), "--confirm", _code(preflight)],
        transport,
    )
    return code, text, json.loads((output / "result.json").read_bytes()), preflight


# ------------------------------------------------------------------ the run


def test_a_local_candidate_is_scored_on_every_task_with_its_identity(
    sealed: Path,
    key_file: Path,
    files: tuple[Path, Path],
    server: Server,
    tmp_path: Path,
) -> None:
    model, projector = files
    both = Both(server, Fake())
    run = tmp_path / "run"
    code, text, result, preflight = _run(
        _options(sealed, projector, key_file=key_file), run, both
    )
    assert code == 0, text
    assert _verdicts(result) == dict.fromkeys(mq.TASKS, "passed")
    # Every candidate request went to the local server, none to OpenRouter.
    assert len(server.posts) == 2 + 2 + 3 + 6
    assert both.fake.posts(ALIAS) == 0
    expected = {
        "alias": ALIAS,
        "build": "b7000-abcdef0",
        "chat_template_sha256": hashlib.sha256(b"{{ messages }}").hexdigest(),
        "context": 65536,
        "deadline_seconds": 600,
        "model_file": {
            "name": model.name,
            "sha256": ql.read_model_file(model, "model").sha256,
            "size": model.stat().st_size,
        },
        "origin": ORIGIN,
        "projector_file": {
            "name": projector.name,
            "sha256": ql.read_model_file(projector, "projector").sha256,
            "size": projector.stat().st_size,
        },
        "quantisation": "Q4_K_M",
        "slots": 1,
        "vision": True,
    }
    assert result["candidate"] == {
        "engine": "llamacpp",
        "model": ALIAS,
        "server": expected,
    }
    plan = json.loads((run / "plan.json").read_bytes())
    assert plan["candidate"]["server"] == expected
    # The result names files, never where they are.
    assert str(model.parent) not in (run / "result.json").read_text()
    assert f"Model file: {model.name}, Q4_K_M" in preflight
    assert f"Projector file: {projector.name}" in preflight
    assert "costs nothing" in preflight
    assert f"Prices for {ALIAS}" not in preflight
    # Local requests cost nothing: the spend is the reference's alone.
    spent = sum(
        (mq.Decimal(r["charge_usd"]) for r in _records(run, "reference")),
        mq.Decimal(0),
    )
    assert result["spent_usd"] == str(spent)
    before = (run / "result.json").read_bytes()
    assert mq.score_run(run, sealed) == result
    assert (run / "result.json").read_bytes() == before


def _records(run: Path, role: str) -> list[dict[str, Any]]:
    return [
        json.loads(path.read_bytes())
        for path in sorted((run / "requests").glob(f"*/{role}/*.json"))
    ]


def test_local_requests_carry_no_key_and_the_servers_fixed_posture(
    sealed: Path,
    key_file: Path,
    files: tuple[Path, Path],
    server: Server,
    tmp_path: Path,
) -> None:
    both = Both(server, Fake())
    code, _text, _result, _preflight = _run(
        _options(sealed, files[1], key_file=key_file), tmp_path / "run", both
    )
    assert code == 0
    for request in server.posts:
        assert "authorization" not in request.headers
        assert KEY not in request.content.decode("utf-8")
        assert not any(KEY in value for value in request.headers.values())
    bodies = server.bodies()
    for body in bodies:
        assert body["model"] == ALIAS
        assert (body["temperature"], body["seed"], body["stream"]) == (0, 0, False)
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["strict"] is True
        assert "$schema" not in json.dumps(body["response_format"])
        assert [m["role"] for m in body["messages"]] == ["user"]
    names = [b["response_format"]["json_schema"]["name"] for b in bodies]
    tokens = {
        name: body["max_tokens"] for name, body in zip(names, bodies, strict=True)
    }
    assert tokens == {
        "cover_observation": 8192,
        "description_rewrite": 8192,
        "cover_taste_profile": mq.TASTE_OUTPUT_TOKENS,
        "cover_taste_verdict": mq.TASTE_JUDGE_OUTPUT_TOKENS,
    }
    cover = bodies[names.index("cover_observation")]["messages"][0]["content"]
    assert cover[0]["type"] == "text"
    assert cover[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_a_run_needs_no_key_when_nothing_goes_to_openrouter(
    sealed: Path,
    key_file: Path,
    files: tuple[Path, Path],
    server: Server,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first"
    tasks = "cover,description,suggestions"
    code, _text, _result, _preflight = _run(
        _options(sealed, files[1], key_file=key_file, tasks=tasks),
        first,
        Both(server, Fake()),
    )
    assert code == 0
    fake = Fake()
    both = Both(server, fake)
    options = _options(sealed, files[1], "--reference-run", str(first), tasks=tasks)
    code, text, result, preflight = _run(options, tmp_path / "second", both)
    assert code == 0, text
    assert "Nothing goes to OpenRouter" in preflight
    assert fake.exchanges == []
    assert result["spent_usd"] == "0"
    assert _verdicts(result) == dict.fromkeys(tasks.split(","), "passed")
    # Taste profiles always ask the reference judge, so they need the key.
    refusal = _refused(
        ["preflight", *_options(sealed, files[1], "--reference-run", str(first))],
        both,
    )
    assert "needs your key" in refusal


# ------------------------------------------------------------ identity drift


def test_a_server_that_changes_mid_run_stops_it(
    sealed: Path,
    key_file: Path,
    files: tuple[Path, Path],
    server: Server,
    tmp_path: Path,
) -> None:
    def upgrade(count: int) -> None:
        if count == 1:
            server.props = {**server.props, "build_info": "b7001-0fedcba"}

    server.on_post = upgrade
    run = tmp_path / "run"
    code, text, result, _preflight = _run(
        _options(sealed, files[1], key_file=key_file), run, Both(server, Fake())
    )
    assert code == 2
    assert result["stopped"] == "server_changed"
    assert result["failures"] == {"server_changed": 1}
    assert len(server.posts) == 1
    assert mq._STOPPED["server_changed"] in text


@pytest.mark.parametrize("which", [0, 1], ids=["model", "projector"])
def test_a_model_file_that_changes_mid_run_stops_it(
    sealed: Path,
    key_file: Path,
    files: tuple[Path, Path],
    server: Server,
    tmp_path: Path,
    which: int,
) -> None:
    def replace_file(count: int) -> None:
        if count == 1:
            files[which].write_bytes(b"GGUF other weights, another length")

    server.on_post = replace_file
    _code_, _text, result, _preflight = _run(
        _options(sealed, files[1], key_file=key_file),
        tmp_path / "run",
        Both(server, Fake()),
    )
    assert result["stopped"] == "server_changed"


def test_a_replaced_file_with_the_same_size_and_time_stops_the_run(
    sealed: Path,
    key_file: Path,
    files: tuple[Path, Path],
    server: Server,
    tmp_path: Path,
) -> None:
    model = files[0]
    before = model.stat()

    def replace_file(count: int) -> None:
        if count == 1:
            other = model.with_suffix(".new")
            other.write_bytes(b"GGUF synthetic model weightz")  # same size
            os.utime(other, ns=(before.st_atime_ns, before.st_mtime_ns))
            other.replace(model)

    server.on_post = replace_file
    _code_, _text, result, _preflight = _run(
        _options(sealed, files[1], key_file=key_file),
        tmp_path / "run",
        Both(server, Fake()),
    )
    assert (model.stat().st_size, model.stat().st_mtime_ns) == (
        before.st_size,
        before.st_mtime_ns,
    )
    assert result["stopped"] == "server_changed"


def test_a_file_edited_in_place_with_its_time_put_back_stops_the_run(
    sealed: Path,
    key_file: Path,
    files: tuple[Path, Path],
    server: Server,
    tmp_path: Path,
) -> None:
    model = files[0]
    seen: list[os.stat_result] = []

    def edit_in_place(count: int) -> None:
        if count == 1:
            before = model.stat()
            seen.append(before)
            time.sleep(0.01)
            with model.open("r+b") as stream:
                stream.write(b"g")
            os.utime(model, ns=(before.st_atime_ns, before.st_mtime_ns))

    server.on_post = edit_in_place
    _code_, _text, result, _preflight = _run(
        _options(sealed, files[1], key_file=key_file),
        tmp_path / "run",
        Both(server, Fake()),
    )
    after = model.stat()
    (before,) = seen
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    assert after.st_ctime_ns != before.st_ctime_ns
    assert result["stopped"] == "server_changed"


def test_another_chat_template_mid_run_stops_it(
    sealed: Path,
    key_file: Path,
    files: tuple[Path, Path],
    server: Server,
    tmp_path: Path,
) -> None:
    def change_template(count: int) -> None:
        if count == 1:
            server.props = {**server.props, "chat_template": "{{ other }}"}

    server.on_post = change_template
    _code_, _text, result, _preflight = _run(
        _options(sealed, files[1], key_file=key_file),
        tmp_path / "run",
        Both(server, Fake()),
    )
    assert result["stopped"] == "server_changed"
    template = result["candidate"]["server"]["chat_template_sha256"]
    assert template == hashlib.sha256(b"{{ messages }}").hexdigest()


def test_a_file_that_changes_while_it_is_read_is_refused(
    files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    other = files[1].stat()
    monkeypatch.setattr(ql.os, "stat", lambda _path: other)
    with pytest.raises(ql.LocalRefused, match="changed while the preflight read it"):
        ql.read_model_file(files[0], "model file")


def test_the_code_covers_the_model_file(
    sealed: Path, key_file: Path, files: tuple[Path, Path], server: Server
) -> None:
    both = Both(server, Fake())
    options = _options(sealed, files[1], key_file=key_file)
    _status, first = _main(["preflight", *options], both)
    files[0].write_bytes(b"GGUF synthetic model weightz")  # same size
    _status, second = _main(["preflight", *options], both)
    server.props = {**server.props, "chat_template": "{{ other }}"}
    _status, third = _main(["preflight", *options], both)
    assert len({_code(first), _code(second), _code(third)}) == 3


# -------------------------------------------------------------- the replies


def _wrong_model(body: dict[str, Any], content: str) -> dict[str, Any]:
    return {**_good(body, content), "model": "another-model"}


def _two_choices(body: dict[str, Any], content: str) -> dict[str, Any]:
    reply = _good(body, content)
    return {**reply, "choices": reply["choices"] * 2}


def _cut_off(body: dict[str, Any], content: str) -> dict[str, Any]:
    reply = _good(body, content)
    reply["choices"][0]["finish_reason"] = "length"
    return reply


def _not_text(body: dict[str, Any], content: str) -> dict[str, Any]:
    reply = _good(body, content)
    reply["choices"][0]["message"]["content"] = [{"type": "text", "text": content}]
    return reply


def _good(body: dict[str, Any], content: str) -> dict[str, Any]:
    return Server.answer(None, body, content)  # type: ignore[arg-type]  # reason: answer reads nothing from self


@pytest.mark.parametrize(
    "reply",
    [_wrong_model, _two_choices, _cut_off, _not_text],
    ids=["wrong_model", "two_choices", "cut_off", "not_text"],
)
def test_an_unusable_reply_is_a_malformed_response(
    sealed: Path,
    key_file: Path,
    files: tuple[Path, Path],
    server: Server,
    tmp_path: Path,
    reply: Callable[[dict[str, Any], str], dict[str, Any]],
) -> None:
    server.reply = reply
    _code_, _text, result, _preflight = _run(
        _options(sealed, None, key_file=key_file, tasks="description"),
        tmp_path / "run",
        Both(server, Fake()),
    )
    assert result["tasks"]["description"]["verdict"] == "failed"
    assert result["tasks"]["description"]["failures"] == {"malformed_response": 2}


def _disconnect(_body: dict[str, Any], _content: str) -> Any:
    raise httpx.RemoteProtocolError("synthetic")


def _not_json(_body: dict[str, Any], _content: str) -> Any:
    return httpx.Response(200, content=b"not json")


def _server_error(_body: dict[str, Any], _content: str) -> Any:
    return httpx.Response(500, content=b"synthetic")


@pytest.mark.parametrize(
    ("lose", "code"),
    [
        (_disconnect, "unreachable"),
        (_not_json, "malformed_response"),
        (_server_error, "transport"),
    ],
    ids=["disconnect", "not_json", "server_error"],
)
def test_a_lost_taste_reply_is_its_own_failure_never_an_unknown_charge(
    sealed: Path,
    key_file: Path,
    files: tuple[Path, Path],
    server: Server,
    tmp_path: Path,
    lose: Callable[[dict[str, Any], str], Any],
    code: str,
) -> None:
    def reply(body: dict[str, Any], content: str) -> Any:
        if body["response_format"]["json_schema"]["name"] == "cover_taste_profile":
            return lose(body, content)
        return _good(body, content)

    server.reply = reply
    _code_, _text, result, _preflight = _run(
        _options(sealed, files[1], key_file=key_file, tasks="taste-profile"),
        tmp_path / "run",
        Both(server, Fake()),
    )
    assert result["stopped"] is None
    assert result["unknown_charges"] == 0
    assert result["tasks"]["taste-profile"]["failures"] == {code: 3}


# --------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ("value", "origin"),
    [
        ("http://127.0.0.1:8080", "http://127.0.0.1:8080"),
        ("http://127.0.0.1:8080/", "http://127.0.0.1:8080"),
        ("http://localhost:1234", "http://localhost:1234"),
        ("http://[::1]:8080", "http://[::1]:8080"),
        ("http://127.0.0.1", "http://127.0.0.1:80"),
    ],
    ids=["ipv4", "slash", "localhost", "ipv6", "default_port"],
)
def test_a_loopback_origin_is_accepted(value: str, origin: str) -> None:
    assert ql.parse_origin(value) == origin


@pytest.mark.parametrize(
    "value",
    [
        "https://127.0.0.1:8080",
        "http://192.168.1.20:8080",
        "http://example.com:8080",
        "http://user:secret@127.0.0.1:8080",
        "http://127.0.0.1:8080/v1",
        "http://127.0.0.1:8080?x=1",
        "http://127.0.0.1:8080#x",
        "file:///tmp/socket",
        "127.0.0.1:8080",
        "http://127.0.0.1:0",
        "http://127.0.0.1:99999",
        "http://xn--localhost:8080",
    ],
    ids=[
        "https",
        "private",
        "remote",
        "userinfo",
        "path",
        "query",
        "fragment",
        "file",
        "no_scheme",
        "port_zero",
        "port_too_large",
        "bad_idna",
    ],
)
def test_any_other_origin_is_refused_before_a_request(
    sealed: Path,
    files: tuple[Path, Path],
    server: Server,
    key_file: Path,
    value: str,
) -> None:
    both = Both(server, Fake())
    options = _options(sealed, files[1], "--local-server", value, key_file=key_file)
    refusal = _refused(["preflight", *options], both)
    assert refusal.startswith(f"{value} is not ")
    assert both.requests == []


@pytest.mark.parametrize(
    "value",
    ["", "two words", "tab\tname", "x" * 257, "/private/models/x.gguf", "C:\\m\\x"],
    ids=["empty", "space", "tab", "long", "path", "windows_path"],
)
def test_a_model_name_must_be_one_printable_word(value: str) -> None:
    with pytest.raises(mq.pack.PackRefused):
        mq.parse_candidate(f"llamacpp:{value}")


@pytest.mark.parametrize("seconds", ["29", "3601"], ids=["short", "long"])
def test_the_deadline_has_bounds(
    sealed: Path, files: tuple[Path, Path], server: Server, seconds: str
) -> None:
    options = _options(sealed, files[1], "--local-deadline-seconds", seconds)
    assert "between 30 and 3600" in _refused(
        ["preflight", *options], Both(server, Fake())
    )


def test_the_deadline_is_recorded(
    sealed: Path, files: tuple[Path, Path], server: Server, key_file: Path
) -> None:
    options = _options(
        sealed, files[1], "--local-deadline-seconds", "1800", key_file=key_file
    )
    _status, text = _main(["preflight", *options], Both(server, Fake()))
    assert "up to 1,800 seconds" in text


@pytest.mark.parametrize("seconds", [30, 1800], ids=["shortest", "long"])
def test_the_deadline_bounds_every_request_to_the_server(
    sealed: Path,
    files: tuple[Path, Path],
    server: Server,
    key_file: Path,
    tmp_path: Path,
    seconds: int,
) -> None:
    options = _options(
        sealed,
        files[1],
        "--local-deadline-seconds",
        str(seconds),
        key_file=key_file,
        tasks="description,taste-profile",
    )
    _run(options, tmp_path / "run", Both(server, Fake()))
    names = {body["response_format"]["json_schema"]["name"] for body in server.bodies()}
    assert {"description_rewrite", "cover_taste_profile"} <= names
    for request in server.posts:
        timeout = request.extensions["timeout"]
        assert seconds - 5 < timeout["read"] <= seconds


def test_the_preflight_refuses_a_server_it_cannot_use(
    sealed: Path, files: tuple[Path, Path], server: Server, key_file: Path
) -> None:
    both = Both(server, Fake())
    options = _options(sealed, files[1], key_file=key_file)
    server.props = {**server.props, "model_alias": "something-else"}
    assert "serves something-else" in _refused(["preflight", *options], both)
    server.props = {**server.props, "model_alias": "/private/models/x.gguf"}
    refusal = _refused(["preflight", *options], both)
    assert "has no short model name" in refusal
    assert "/private" not in refusal
    server.props = {
        **server.props,
        "model_alias": ALIAS,
        "modalities": {"vision": False},
    }
    assert "cannot read images" in _refused(["preflight", *options], both)
    server.props = {**server.props, "modalities": {"vision": True}}
    no_projector = _options(sealed, None, key_file=key_file)
    assert "--local-projector-file" in _refused(["preflight", *no_projector], both)
    server.props = {"build_info": "b1"}
    assert "not a llama.cpp server" in _refused(["preflight", *options], both)
    server.props = {**Server(files[0]).props, "chat_template": ""}
    assert "not a llama.cpp server" in _refused(["preflight", *options], both)
    server.props = {**Server(files[0]).props, "model_path": str(files[0]) + ".gone"}
    assert "could not be read" in _refused(["preflight", *options], both)
    server.props = {**Server(files[0]).props, "model_path": files[0].name}
    assert "without a full path" in _refused(["preflight", *options], both)
    assert server.posts == []


def test_a_text_only_server_still_runs_description_advice(
    sealed: Path,
    files: tuple[Path, Path],
    server: Server,
    key_file: Path,
    tmp_path: Path,
) -> None:
    server.props = {**server.props, "modalities": {"vision": False}}
    code, _text, result, _preflight = _run(
        _options(sealed, None, key_file=key_file, tasks="description"),
        tmp_path / "run",
        Both(server, Fake()),
    )
    assert code == 0
    assert result["candidate"]["server"]["projector_file"] is None


def test_a_server_that_does_not_answer_is_refused(
    sealed: Path, files: tuple[Path, Path], key_file: Path
) -> None:
    def down() -> httpx.BaseTransport:
        def respond(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused", request=request)

        return httpx.MockTransport(respond)

    with pytest.raises(mq.pack.PackRefused, match="No llama.cpp server answered"):
        mq.main(
            ["preflight", *_options(sealed, files[1], key_file=key_file)],
            out=io.StringIO(),
            transport=down,
        )


def test_the_meter_admits_only_the_identity_read_and_one_completion() -> None:
    seen: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(f"{request.method} {request.url}")
        return httpx.Response(200, json={})

    meter = ql.LocalMeter(httpx.MockTransport(respond), ORIGIN, paid=True)
    client = httpx.Client(transport=meter)
    client.get(f"{ORIGIN}/props")
    for url in (
        f"{ORIGIN}/slots",
        "http://127.0.0.1:8081/props",
        "https://openrouter.ai/api/v1/key",
    ):
        with pytest.raises(httpx.UnsupportedProtocol):
            client.get(url)
    client.post(f"{ORIGIN}/v1/chat/completions", json={})
    with pytest.raises(httpx.UnsupportedProtocol):
        client.post(f"{ORIGIN}/v1/chat/completions", json={})
    assert meter.posted and meter.charge == 0
    assert len(seen) == 2
    unpaid = ql.LocalMeter(httpx.MockTransport(respond), ORIGIN, paid=False)
    with pytest.raises(httpx.UnsupportedProtocol):
        httpx.Client(transport=unpaid).post(f"{ORIGIN}/v1/chat/completions", json={})
