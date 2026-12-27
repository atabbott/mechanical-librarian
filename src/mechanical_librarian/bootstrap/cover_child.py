"""Private one-shot decoder process for untrusted cover image bytes."""

from __future__ import annotations

import base64
import io
import json
import os
import resource
import socket
import sys
import warnings

from PIL import Image, ImageOps, UnidentifiedImageError, features

from mechanical_librarian.adapters.child_confinement import confine_interpreter
from mechanical_librarian.adapters.cover_measures import (
    PREVIEW_BOX,
    difference_hash,
    measure_preview,
)

_MAX_ORIGINAL_BYTES = 8 * 1024 * 1024
_MAX_PREVIEW_BYTES = 1024 * 1024
_MAX_PIXELS = 16_777_216


def _limits() -> None:
    for limit, maximum in (
        (resource.RLIMIT_AS, 256 * 1024 * 1024),
        (resource.RLIMIT_CPU, 30),
        (resource.RLIMIT_NOFILE, 64),
        (resource.RLIMIT_NPROC, 1),
        (resource.RLIMIT_CORE, 0),
    ):
        try:
            soft, hard = resource.getrlimit(limit)
            accepted = maximum if hard == resource.RLIM_INFINITY else min(maximum, hard)
            resource.setrlimit(limit, (min(accepted, maximum), accepted))
        except (ValueError, OSError):
            if sys.platform.startswith("linux"):
                raise


def _deny_network(*_: object, **__: object) -> object:
    raise OSError("network is unavailable in cover decoder")


def _no_network() -> None:
    socket.socket = _deny_network  # type: ignore[assignment,misc]  # reason: deliberate monkeypatch of the socket type to deny network use in this one-shot child
    socket.create_connection = _deny_network  # type: ignore[assignment]
    socket.getaddrinfo = _deny_network  # type: ignore[assignment]


def _decode(data: bytes) -> dict[str, object]:
    if not (
        features.check("jpg") and features.check("zlib") and features.check("webp")
    ):
        return {"state": "decode_failed"}
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            image = Image.open(io.BytesIO(data))
        except UnidentifiedImageError:
            return {"state": "unsupported_format"}
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            return {"state": "oversized"}
        with image:
            if getattr(image, "n_frames", 1) != 1:
                return {"state": "animated_or_multiframe"}
            if image.format not in {"JPEG", "PNG", "WEBP"}:
                return {"state": "unsupported_format"}
            if (
                image.width > 8192
                or image.height > 8192
                or image.width * image.height > _MAX_PIXELS
            ):
                return {"state": "oversized"}
            try:
                image.load()
            except (Image.DecompressionBombError, Image.DecompressionBombWarning):
                return {"state": "oversized"}
            # Turned in place: an upright image keeps its one copy of the
            # decoded pixels, which an image inside the pixel bound needs to
            # stay inside the address-space limit.
            ImageOps.exif_transpose(image, in_place=True)
            # The reported size is the oriented one, as the preview, the hash
            # and the measures read it, so shape facts follow what is shown
            # (#1363, ADR-0093 Amendment 4).
            width, height = image.width, image.height
            # The hash and the same-art measures are computed here because
            # this is the one place the untrusted bytes are ever decoded, and
            # nowhere else may decode them again to get them. The hash reads
            # the same orientation the preview does, so a rotated original and
            # its upright twin hash alike.
            perceptual_hash = difference_hash(image)
            preview = image.convert("RGBA")
            preview.thumbnail(PREVIEW_BOX, Image.Resampling.LANCZOS)
            measures = measure_preview(preview)
            output = io.BytesIO()
            preview.save(output, "PNG", optimize=False, compress_level=9)
    encoded = output.getvalue()
    if len(encoded) > _MAX_PREVIEW_BYTES:
        return {"state": "oversized"}
    return {
        "state": "retrieved",
        "format": {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}[
            image.format
        ],
        "width": width,
        "height": height,
        "measures": measures,
        "perceptual_hash": perceptual_hash,
        "preview": base64.b64encode(encoded).decode("ascii"),
    }


def main() -> int:
    try:
        confine_interpreter()
        _limits()
        _no_network()
        data = sys.stdin.buffer.read(_MAX_ORIGINAL_BYTES + 1)
        if not data or len(data) > _MAX_ORIGINAL_BYTES:
            os.write(sys.stdout.fileno(), b'{"state":"oversized"}')
            return 0
        try:
            result = _decode(data)
        except MemoryError:
            # The pixels did not fit the address-space limit: too large, not
            # unreadable.
            result = {"state": "oversized"}
        os.write(
            sys.stdout.fileno(),
            json.dumps(result, separators=(",", ":")).encode("ascii"),
        )
        return 0
    except (
        ValueError,
        OSError,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
