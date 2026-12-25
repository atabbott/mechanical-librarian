"""A contained cover reviewer's completed answer, shared by the tests that
compose cover comparisons with a fake reviewer."""

from __future__ import annotations

import hashlib
import json

from mechanical_librarian.application.contained_reviewer_contract import (
    admit_cover_review_request,
    canonical_json,
)
from mechanical_librarian.application.cover_observation import (
    OUTPUT_SCHEMA_VERSION,
    TAXONOMY,
)


def _observer_result(
    profile: bytes,
    instruction: bytes,
    packet: bytes,
    schema: bytes,
    images: tuple[tuple[str, str, bytes], ...],
    *,
    mutate: object | None = None,
) -> str:
    admitted = admit_cover_review_request(
        instruction.decode(), packet.decode(), schema.decode(), images
    )
    candidates = json.loads(packet)["candidates"]
    defaults = {name: values[0][0] for name, values in TAXONOMY}
    result: dict[str, object] = {
        "observations": [
            {
                "candidate_reference": value["reference"],
                **defaults,
                "composition": "minimal" if index % 2 else "dense",
                "medium": "illustrated" if index % 2 else "photographic",
                "promotional_text": "absent",
                "tie_in_branding": "unknown",
            }
            for index, value in enumerate(candidates, start=1)
        ],
        "schema_version": OUTPUT_SCHEMA_VERSION,
    }
    if mutate is not None:
        assert callable(mutate)
        mutate(result)
    image_binding = canonical_json(
        [
            {"reference": reference, "sha256": digest}
            for reference, digest, _payload in images
        ]
    )
    execution_identity = canonical_json(
        {
            "profile_sha256": hashlib.sha256(profile).hexdigest(),
            "request_sha256": admitted.digest,
        }
    )
    return canonical_json(
        {
            "attempt_evidence": [{"dispatched": True}],
            "execution_sha256": hashlib.sha256(execution_identity.encode()).hexdigest(),
            "image_binding_sha256": hashlib.sha256(image_binding.encode()).hexdigest(),
            "image_count": len(images),
            "input_sha256": hashlib.sha256(packet).hexdigest(),
            "request_sha256": admitted.digest,
            "result": result,
            "result_sha256": hashlib.sha256(
                canonical_json(result).encode()
            ).hexdigest(),
            "schema_version": "cover-contained-reviewer-result-v1",
            "status": "completed",
        }
    )
