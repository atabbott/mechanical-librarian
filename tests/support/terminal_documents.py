"""A finished preparation, as the store keeps it."""

from __future__ import annotations

import json


def _terminal_document(status: str, failure_root: str | None) -> str:
    return json.dumps(
        {
            "attempt": 1,
            "failure_root": failure_root,
            "item": "synthetic-item",
            "lane": "extraction",
            "library": "Synthetic library",
            "recovery_attempt": 0,
            "schema_version": "review-terminal-work-v1",
            "status": status,
            "work_id": "review_work_" + "a" * 64,
        }
    )
