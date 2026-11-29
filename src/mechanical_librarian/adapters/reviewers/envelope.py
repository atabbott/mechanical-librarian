"""The completed cover-observation envelope every engine's adapter returns."""

from __future__ import annotations

import hashlib

from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)


def cover_envelope(
    profile: bytes,
    request_digest: str,
    packet: bytes,
    images: tuple[tuple[str, str, bytes], ...],
    result: dict[str, object],
) -> str:
    """Bind one parsed cover reply to the profile, request, packet and
    images it answered; the caller's admission validates it."""
    image_binding = canonical_json(
        [
            {"reference": reference, "sha256": digest}
            for reference, digest, _payload in images
        ]
    )
    execution_identity = canonical_json(
        {
            "profile_sha256": hashlib.sha256(profile).hexdigest(),
            "request_sha256": request_digest,
        }
    )
    return canonical_json(
        {
            "attempt_evidence": [{"dispatched": True}],
            "execution_sha256": hashlib.sha256(
                execution_identity.encode("utf-8")
            ).hexdigest(),
            "image_binding_sha256": hashlib.sha256(
                image_binding.encode("utf-8")
            ).hexdigest(),
            "image_count": len(images),
            "input_sha256": hashlib.sha256(packet).hexdigest(),
            "request_sha256": request_digest,
            "result": result,
            "result_sha256": hashlib.sha256(
                canonical_json(result).encode("utf-8")
            ).hexdigest(),
            "schema_version": "cover-contained-reviewer-result-v1",
            "status": "completed",
        }
    )


__all__ = ["cover_envelope"]
