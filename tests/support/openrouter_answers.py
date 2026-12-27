"""Recorded OpenRouter answers for a taste request."""

from __future__ import annotations


def _key() -> dict[str, object]:
    return {"data": {"is_free_tier": True}}


def _models(
    model: str = "example/vision",
    *,
    supported_parameters: tuple[str, ...] = ("structured_outputs",),
) -> dict[str, object]:
    return {
        "data": [
            {
                "id": model,
                "architecture": {
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["text"],
                },
                "supported_parameters": list(supported_parameters),
            }
        ]
    }


def _taste_request():
    import hashlib as _hashlib

    from mechanical_librarian.application.contained_reviewer_contract import (
        canonical_json,
    )
    from mechanical_librarian.application.cover_taste_contract import (
        COVER_TASTE_BUILD_PACKET_SCHEMA,
        TasteBuildImage,
        admit_taste_build_request,
        taste_transport_jpeg,
    )
    from mechanical_librarian.domain.cover_taste import taste_budget
    from tests.support.cover_taste import canonical, stored_preview

    images = []
    for index in range(2):
        png = canonical(stored_preview(index)).payload
        reference = "taste_image_" + _hashlib.sha256(bytes([index])).hexdigest()
        images.append(TasteBuildImage(reference, png, taste_transport_jpeg(png)))
    packet = canonical_json(
        {
            # Packet v2: an owner rule kept and a removed text (#1372 PR 2).
            "budget": taste_budget(("Calm serif type.",)),
            "kept": [{"section": "drawn_to", "text": "Calm serif type."}],
            "left_out": ["Glossy finish."],
            "decisions": [
                {
                    "images": [
                        {
                            "current": index == 1,
                            "group": "AB"[index],
                            "height": 900,
                            "reference": image.reference,
                            "role": "chosen" if index == 0 else "passed_over",
                            "shape": "fits",
                            "width": 600,
                        }
                        for index, image in enumerate(images)
                    ],
                    "medium": "ebook",
                }
            ],
            "schema_version": COVER_TASTE_BUILD_PACKET_SCHEMA,
        }
    )
    return admit_taste_build_request(packet, tuple(images))


_TASTE_OUTPUT = {
    "sections": {
        "drawn_to": ["Bold art."],
        "avoid": [],
        "trade_offs": [],
        "keep_or_switch": [],
    }
}
