"""The model qualifier's local engine: a llama.cpp server on this machine.

Qualifier tooling only, never a product reviewer (ADR-0110 Amendment 1). The
adapter is the product's lab boundary (`LabReviewer`: the same four task
calls, request admission, reply shaping and bounded transport) with the
OpenAI-compatible chat completions body that llama.cpp's server accepts and
the reply schema as its structured output. The server is reached over
loopback only, so the pack never leaves the machine; it is sent no key.

What answered is recorded with every score: the server build, the model's
alias, file (name, size, SHA-256) and quantisation, the vision projector file,
the context size and slot count. Before every request the server and both
files are checked again, and any change stops the run.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from mechanical_librarian.adapters.reviewers.lab import Images, LabReviewer
from mechanical_librarian.adapters.reviewers.schema_subset import SchemaSubset
from mechanical_librarian.adapters.reviewers.transport import BoundedTransport
from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)
from mechanical_librarian.application.reviewer_contracts import (
    LAB_OUTPUT_TOKENS,
    OpenRouterReviewerError,
    QuestionCharge,
)
from mechanical_librarian.application.reviewer_spending import LabUsage
from mechanical_librarian.domain.reviewer_access import ReviewerTask

ENGINE = "llamacpp"
DEFAULT_ORIGIN = "http://127.0.0.1:8080"
DEFAULT_DEADLINE_SECONDS = 600
MIN_DEADLINE_SECONDS = 30
MAX_DEADLINE_SECONDS = 3600
PROFILE_SCHEMA = "llamacpp-qualifier-profile-v1"
# The server's own settings for every request: greedy and seeded, so one
# identity answers the same pack the same way.
TEMPERATURE = 0
SEED = 0
COMPLETION_PATH = "/v1/chat/completions"
PROPS_PATH = "/props"
# llama.cpp turns every keyword of the product's schemas into its grammar
# but `$schema` (measured on all four, 24 Dec); admission still checks the
# full schema.
LLAMACPP_SCHEMA = SchemaSubset(frozenset({"$schema"}))
_MAX_PROPS = 1_048_576
_HASH_CHUNK = 8 * 1024 * 1024
_LOOPBACK_NAMES = frozenset({"localhost"})
# Kinds of qualifier request and the product task each one is.
TASK_OF_KIND: dict[str, ReviewerTask] = {
    "cover": "cover_observation",
    "description": "description_rewrite",
    "build": "cover_taste_build",
    "judge": "cover_taste_judge",
}


class LocalRefused(Exception):
    """A refusal the owner reads: what is wrong and what to do."""


class ServerChanged(Exception):
    """The server or a model file is no longer what the plan recorded."""


def parse_origin(value: str) -> str:
    """The one loopback ``http`` origin the engine may reach, normalised."""
    refused = LocalRefused(
        f"{value} is not a local server address. Give the address the server "
        "prints, such as http://127.0.0.1:8080, with no path."
    )
    try:
        url = httpx.URL(value)
        # Reading the host decodes it; ValueError covers a name IDNA refuses.
        host = url.host
    except (httpx.InvalidURL, TypeError, ValueError) as error:
        raise refused from error
    if (
        url.scheme != "http"
        or (url.port is not None and not 1 <= url.port <= 65_535)
        or url.userinfo
        or url.query
        or url.fragment
        or url.path not in ("", "/")
        or not host
    ):
        raise refused
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host in _LOOPBACK_NAMES
    if not loopback:
        raise LocalRefused(
            f"{value} is not on this machine. Use a server on 127.0.0.1, ::1 or "
            "localhost, so your pack stays here."
        )
    port = url.port or 80
    shown = f"[{host}]" if ":" in host else host
    return f"http://{shown}:{port}"


def _short_name(value: str) -> bool:
    # A slash or backslash would put a path in the plan and the result.
    return (
        1 <= len(value) <= 256
        and value.isprintable()
        and value == "".join(value.split())
        and "/" not in value
        and "\\" not in value
    )


def parse_alias(value: str) -> str:
    if not _short_name(value):
        raise LocalRefused(
            f"{value} cannot be used as a model name. Start the server with "
            "--alias NAME, where NAME has no spaces or slashes, and pass "
            "llamacpp:NAME."
        )
    return value


def parse_deadline(value: int) -> int:
    if not MIN_DEADLINE_SECONDS <= value <= MAX_DEADLINE_SECONDS:
        raise LocalRefused(
            f"--local-deadline-seconds must be between {MIN_DEADLINE_SECONDS} "
            f"and {MAX_DEADLINE_SECONDS}."
        )
    return value


# ------------------------------------------------------------------ identity


@dataclass(frozen=True)
class ModelFile:
    path: Path
    name: str
    size: int
    sha256: str
    # Device, inode, size, modification and change time: a replacement or an
    # edit changes one of them even when it keeps the size and the mtime.
    stamp: tuple[int, int, int, int, int]

    def document(self) -> dict[str, Any]:
        return {"name": self.name, "sha256": self.sha256, "size": self.size}

    def unchanged(self) -> bool:
        try:
            return _stamp(os.stat(self.path)) == self.stamp
        except OSError:
            return False


def _stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def read_model_file(path: Path, what: str) -> ModelFile:
    """Name, size and SHA-256 of a model file, read in full."""
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError as error:
        raise LocalRefused(
            f"The {what} {path} could not be read. Run the server on this machine "
            "with files you can read, because the run records each file's size "
            "and SHA-256."
        ) from error
    digest = hashlib.sha256()
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise LocalRefused(
                f"The {what} {path} is not a file. Use the .gguf file itself, "
                "not a folder."
            )
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            while chunk := stream.read(_HASH_CHUNK):
                digest.update(chunk)
        stamp = _stamp(info)
        # The hash is the file's only if nothing changed it, or put another
        # file at its path, while it was read.
        try:
            same = _stamp(os.fstat(descriptor)) == stamp == _stamp(os.stat(path))
        except OSError:
            same = False
    finally:
        os.close(descriptor)
    if not same:
        raise LocalRefused(
            f"The {what} {path} changed while the preflight read it. Wait until "
            "any download or copy of it has finished, then run the preflight again."
        )
    return ModelFile(path, path.name, info.st_size, digest.hexdigest(), stamp)


def _props_view(props: dict[str, Any]) -> dict[str, Any]:
    """The parts of ``/props`` the identity binds; ``ValueError`` when the
    server is not a llama.cpp server this engine understands."""
    settings = props.get("default_generation_settings")
    modalities = props.get("modalities")
    template = props.get("chat_template")
    view = {
        "alias": props.get("model_alias"),
        "build": props.get("build_info"),
        # The template turns each request into the model's prompt, so another
        # one is another candidate; only its digest is recorded.
        "chat_template_sha256": hashlib.sha256(
            template.encode("utf-8", "surrogatepass")
        ).hexdigest()
        if type(template) is str and template
        else None,
        "context": settings.get("n_ctx") if type(settings) is dict else None,
        "model_path": props.get("model_path"),
        "quantisation": props.get("model_ftype"),
        "slots": props.get("total_slots"),
        "vision": modalities.get("vision") if type(modalities) is dict else None,
    }
    if not (
        all(
            type(view[k]) is str and view[k]
            for k in ("alias", "build", "chat_template_sha256", "model_path")
        )
        and type(view["quantisation"]) is str
        and all(type(view[k]) is int for k in ("context", "slots"))
        and type(view["vision"]) is bool
    ):
        raise ValueError("not a llama.cpp server")
    return view


@dataclass(frozen=True)
class LocalServer:
    """One llama.cpp server and the model it serves, as the plan recorded."""

    origin: str
    deadline_seconds: int
    props: dict[str, Any]
    model: ModelFile
    projector: ModelFile | None

    def document(self) -> dict[str, Any]:
        """The identity bound into the plan and the result: no path."""
        return {
            "alias": self.props["alias"],
            "build": self.props["build"],
            "chat_template_sha256": self.props["chat_template_sha256"],
            "context": self.props["context"],
            "deadline_seconds": self.deadline_seconds,
            "model_file": self.model.document(),
            "origin": self.origin,
            "projector_file": None
            if self.projector is None
            else self.projector.document(),
            "quantisation": self.props["quantisation"],
            "slots": self.props["slots"],
            "vision": self.props["vision"],
        }

    @property
    def identity_sha256(self) -> str:
        return hashlib.sha256(
            canonical_json(self.document()).encode("utf-8")
        ).hexdigest()

    def profile(self, task: ReviewerTask) -> bytes:
        """The qualifier's binding of one task to this identity and posture."""
        return canonical_json(
            {
                "engine": ENGINE,
                "identity_sha256": self.identity_sha256,
                "max_tokens": LAB_OUTPUT_TOKENS[task],
                "model": self.props["alias"],
                "schema_version": PROFILE_SCHEMA,
                "seed": SEED,
                "task": task,
                "temperature": TEMPERATURE,
            }
        ).encode("utf-8")

    def confirm(self, props: dict[str, Any]) -> None:
        """Raise `ServerChanged` unless the server and files still match."""
        try:
            view = _props_view(props)
        except ValueError:
            raise ServerChanged from None
        files = (
            (self.model,) if self.projector is None else (self.model, self.projector)
        )
        if view != self.props or not all(item.unchanged() for item in files):
            raise ServerChanged


def _read_props(
    transport: httpx.BaseTransport, origin: str, deadline_seconds: int
) -> dict[str, Any]:
    http = BoundedTransport(
        origin, {}, transport=transport, timeout_seconds=float(deadline_seconds)
    )
    try:
        return http.json_request(PROPS_PATH, _MAX_PROPS, http.deadline())
    finally:
        http.close()


def probe_server(
    transport: httpx.BaseTransport,
    origin: str,
    alias: str,
    projector: Path | None,
    deadline_seconds: int,
    images: bool,
) -> LocalServer:
    """Read the server's identity and hash the files it names; no request
    that runs the model is made."""
    meter = LocalMeter(transport, origin, paid=False)
    try:
        props = _read_props(meter, origin, deadline_seconds)
    except OpenRouterReviewerError as error:
        raise LocalRefused(
            f"No llama.cpp server answered at {origin}. Start it, wait until it "
            "says it is listening, then run the preflight again."
        ) from error
    try:
        view = _props_view(props)
    except ValueError:
        raise LocalRefused(
            f"The server at {origin} is not a llama.cpp server this tool can "
            "read. Use llama-server from llama.cpp."
        ) from None
    if not _short_name(view["alias"]):
        # llama-server names a model by its file path when started without
        # --alias; the path is not repeated here or recorded.
        raise LocalRefused(
            f"The server at {origin} has no short model name. Start it again "
            "with --alias NAME, where NAME has no spaces or slashes, and pass "
            "llamacpp:NAME."
        )
    if view["alias"] != alias:
        raise LocalRefused(
            f"The server at {origin} serves {view['alias']}, not {alias}. Pass "
            f"llamacpp:{view['alias']}, or restart the server with --alias {alias}."
        )
    if images and not view["vision"]:
        raise LocalRefused(
            f"The server at {origin} cannot read images. Start it with --mmproj "
            "and the model's projector file, or leave cover, taste-profile and "
            "suggestions out of --tasks."
        )
    if images and projector is None:
        raise LocalRefused(
            "Pass --local-projector-file with the file you gave the server's "
            "--mmproj, so the run records it."
        )
    model_path = Path(view["model_path"])
    if not model_path.is_absolute():
        # A relative path would be opened from this folder, not the server's.
        raise LocalRefused(
            f"The server at {origin} names its model file {model_path} without "
            "a full path. Start it again with the full path after -m."
        )
    model = read_model_file(model_path, "model file")
    seen = None if projector is None else read_model_file(projector, "projector file")
    return LocalServer(origin, deadline_seconds, view, model, seen)


# ------------------------------------------------------------------ transport


class LocalMeter(httpx.BaseTransport):
    """Admit only the identity read and, when paid, one completion, all to
    the plan's origin. A local completion costs nothing."""

    def __init__(
        self, delegate: httpx.BaseTransport, origin: str, *, paid: bool
    ) -> None:
        self._delegate = delegate
        self._origin = httpx.URL(origin)
        self._paid = paid
        self.posted = False
        self.charge: Decimal | None = Decimal(0)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (url.scheme, url.host, url.port or 80) != (
            self._origin.scheme,
            self._origin.host,
            self._origin.port or 80,
        ):
            raise httpx.UnsupportedProtocol("unsupported local exchange")
        if request.method == "GET" and url.path == PROPS_PATH:
            return self._delegate.handle_request(request)
        if request.method != "POST" or url.path != COMPLETION_PATH:
            raise httpx.UnsupportedProtocol("unsupported local exchange")
        if not self._paid or self.posted:
            raise httpx.UnsupportedProtocol("completion not authorised")
        self.posted = True
        return self._delegate.handle_request(request)

    def close(self) -> None:
        self._delegate.close()


# ------------------------------------------------------------------- adapter


class LlamaCppReviewer(LabReviewer):
    """The lab boundary over llama.cpp's chat completions, for one server."""

    engine = "openai"  # unused: profiles and identity are the server's own
    completion_path = COMPLETION_PATH
    schema_subset = LLAMACPP_SCHEMA

    def __init__(
        self,
        server: LocalServer,
        *,
        transport: httpx.BaseTransport,
    ) -> None:
        # The lab constructor reads a key and the family table; a local
        # server has neither, so only the boundary it builds is kept.
        self._server = server
        self._model = server.props["alias"]
        self._http = BoundedTransport(
            server.origin,
            {},
            transport=transport,
            timeout_seconds=float(server.deadline_seconds),
        )

    def check(self) -> None:
        """Confirm the server and its files are still the plan's."""
        self._server.confirm(
            self._http.json_request(PROPS_PATH, _MAX_PROPS, self._http.deadline())
        )

    def _profile(self, profile: bytes, task: ReviewerTask) -> None:
        if profile != self._server.profile(task):
            raise OpenRouterReviewerError("profile_mismatch")

    def body(
        self,
        text: str,
        images: Images,
        max_tokens: int,
        schema_name: str,
        schema: object,
    ) -> dict[str, object]:
        content: list[dict[str, object]] = [{"type": "text", "text": text}]
        content.extend(
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{media_type};base64,"
                    + base64.b64encode(payload).decode("ascii")
                },
            }
            for media_type, payload in images
        )
        return {
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": content}],
            "model": self._model,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": schema_name, "schema": schema, "strict": True},
            },
            "seed": SEED,
            "stream": False,
            "temperature": TEMPERATURE,
        }

    def reply_text(self, response: dict[str, object]) -> str | None:
        """The one message text of a reply that stopped by itself."""
        choices = response.get("choices")
        if type(choices) is not list or len(choices) != 1:
            return None
        choice = choices[0]
        if type(choice) is not dict or choice.get("finish_reason") != "stop":
            return None
        message = choice.get("message")
        text = message.get("content") if type(message) is dict else None
        return text if type(text) is str else None

    def worst_case(
        self, text: str, images: Images, schema: object, output: int
    ) -> int | None:
        """A local server charges nothing, so no price applies."""
        return None

    @staticmethod
    def usage(response: dict[str, object]) -> LabUsage | None:
        return None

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
        """The lab's taste completion with the server's own deadline as its
        phase bound: a local model may need longer than a lab's 300 s.

        Nothing a local server answers is charged, so a lost or unreadable
        reply is the transport failure it is, never an unknown charge."""
        seconds = float(self._server.deadline_seconds)
        body, worst_case = self._request(
            instruction + "\nSealed packet:\n" + packet_document,
            images,
            task,
            schema_name,
            output_schema,
        )
        response = self._http.completion(
            self.completion_path,
            1_048_576,
            time.monotonic() + seconds,
            body,
            worst_case=worst_case,
            charge=charge,
            usage=self._cost,
            phase_seconds=seconds,
            sent=sent,
        )
        return self._usable(response), type(response.get("usage")) is dict


def reviewer(server: LocalServer, transport: httpx.BaseTransport) -> LlamaCppReviewer:
    """One request's adapter, after the server and files are checked again."""
    adapter = LlamaCppReviewer(server, transport=transport)
    try:
        adapter.check()
    except BaseException:
        adapter.close()
        raise
    return adapter
