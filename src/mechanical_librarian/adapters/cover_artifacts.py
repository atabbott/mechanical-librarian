"""Isolated, deterministic decoding for the small admitted cover formats."""

from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

from mechanical_librarian.adapters.child_confinement import protect_spawning_process
from mechanical_librarian.domain.cover_evidence import (
    DECODER_REJECTED_STATES,
    CoverArtifact,
    CoverEvidenceError,
    CoverSourceState,
)
from mechanical_librarian.domain.cover_rules import CoverMeasures

_MAX_ORIGINAL_BYTES = 8 * 1024 * 1024
_MAX_PREVIEW_BYTES = 1024 * 1024
# The child's whole answer: its base64 preview and the facts beside it.
_MAX_ANSWER_BYTES = _MAX_PREVIEW_BYTES * 2
_WALL_SECONDS = 60
# How long the answer may take to reach its end once the child has exited.
_DRAIN_SECONDS = 5.0


class CoverDecodeError(RuntimeError):
    pass


class CoverDecodeTimeout(CoverDecodeError):
    pass


class CoverDecodeRejected(CoverDecodeError):
    """The hostile image is unsupported or outside the closed bounds."""

    def __init__(
        self, state: CoverSourceState = CoverSourceState.DECODE_FAILED
    ) -> None:
        self.state = state
        super().__init__("cover decode rejected")


@dataclass(frozen=True, slots=True)
class DecodedCover:
    artifact: CoverArtifact
    preview: bytes


def _drain(
    descriptor: int, answer: bytearray, process: subprocess.Popen[bytes]
) -> None:
    """Read the child's answer, at most one read past its bound.

    A child that answers past the bound is stopped there: its answer is never
    buffered, and the caller refuses what was read.
    """
    try:
        while len(answer) <= _MAX_ANSWER_BYTES and (
            chunk := os.read(descriptor, 65_536)
        ):
            answer += chunk
    finally:
        os.close(descriptor)
    if len(answer) > _MAX_ANSWER_BYTES:
        process.kill()


def decode_cover(original: bytes, *, deadline: float | None = None) -> DecodedCover:
    """Decode one bounded image in a fresh child with no inherited environment."""
    if (
        type(original) is not bytes
        or not original
        or len(original) > _MAX_ORIGINAL_BYTES
    ):
        raise CoverDecodeRejected(CoverSourceState.OVERSIZED)
    timeout = (
        _WALL_SECONDS
        if deadline is None
        else min(
            _WALL_SECONDS,
            max(0.0, deadline - time.monotonic()),
        )
    )
    if timeout <= 0:
        raise CoverDecodeTimeout("cover decode timed out")
    stdout = bytearray()
    try:
        answer, child_stdout = os.pipe()
    except OSError as error:
        raise CoverDecodeError("cover decoder is unavailable") from error
    try:
        protect_spawning_process()
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                "-m",
                "mechanical_librarian.bootstrap.cover_child",
            ],
            stdin=subprocess.PIPE,
            stdout=child_stdout,
            stderr=subprocess.DEVNULL,
            env={
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONUTF8": "1",
            },
            cwd="/",
            start_new_session=True,
        )
    except BaseException as error:
        os.close(answer)
        if isinstance(error, OSError):
            raise CoverDecodeError("cover decoder is unavailable") from error
        raise
    finally:
        os.close(child_stdout)
    reader = threading.Thread(
        target=_drain, args=(answer, stdout, process), daemon=True
    )
    reader_started = False
    try:
        reader.start()
        reader_started = True
        process.communicate(original, timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise CoverDecodeTimeout("cover decode timed out") from error
    except (OSError, RuntimeError) as error:
        # RuntimeError: the reader thread could not be started.
        raise CoverDecodeError("cover decoder is unavailable") from error
    finally:
        # Only a child not yet reaped still owns its process group's number.
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except OSError:
                pass
            process.wait()
        if process.stdin is not None and not process.stdin.closed:
            process.stdin.close()
        if reader_started:
            reader.join(_DRAIN_SECONDS)
        else:
            os.close(answer)
    if process.returncode != 0 or reader.is_alive() or len(stdout) > _MAX_ANSWER_BYTES:
        raise CoverDecodeRejected(CoverSourceState.DECODE_FAILED)
    try:
        value = json.loads(stdout)
        if type(value) is not dict or type(value.get("state")) is not str:
            raise ValueError
        state = CoverSourceState(value["state"])
        if state is not CoverSourceState.RETRIEVED:
            # The decoder refuses in its own states only; any other statement
            # is a decoder fault, never a fact about the cover.
            if state not in DECODER_REJECTED_STATES:
                raise ValueError
            raise CoverDecodeRejected(state)
        if set(value) != {
            "state",
            "format",
            "height",
            "measures",
            "perceptual_hash",
            "preview",
            "width",
        }:
            raise ValueError
        preview = base64.b64decode(value["preview"], validate=True)
        measures = CoverMeasures.from_data(value["measures"])
        if (
            type(value["format"]) is not str
            or type(value["width"]) is not int
            or type(value["height"]) is not int
            or type(value["perceptual_hash"]) is not str
            or len(preview) > _MAX_PREVIEW_BYTES
        ):
            raise ValueError
    except CoverDecodeRejected:
        raise
    except (ValueError, TypeError, RecursionError) as error:
        raise CoverDecodeRejected(CoverSourceState.DECODE_FAILED) from error
    try:
        artifact = CoverArtifact.create(
            original,
            preview,
            value["format"],
            value["width"],
            value["height"],
            value["perceptual_hash"],
            measures,
        )
    except CoverEvidenceError as error:
        # The hash is the child's own statement about bytes this process never
        # decodes, so a malformed one is a rejected decode rather than a fault
        # in the report the caller is assembling. Malformed measures are
        # refused the same way, above.
        raise CoverDecodeRejected(CoverSourceState.DECODE_FAILED) from error
    return DecodedCover(artifact, preview)


__all__ = [
    "CoverDecodeError",
    "CoverDecodeRejected",
    "CoverDecodeTimeout",
    "DecodedCover",
    "decode_cover",
]
