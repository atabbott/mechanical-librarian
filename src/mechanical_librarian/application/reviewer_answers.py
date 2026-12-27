"""The reviewer's earlier answers, kept for reuse (#2150, ADR-0112).

Preparation asks this store before it sends a reviewer request and keeps an
answer once it has been admitted. A kept answer is untrusted: each task puts
it through the same admission as a live reply before anything uses it, and
deletes it when that refuses it. Losing the store costs only requests, so no
method raises into a caller: every fault is a miss or a skipped write and one
value-free `reviewer_answer_store` event.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from typing import Literal, Protocol

from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)

ReviewerAnswerTask = Literal[
    "description_rewrite", "cover_observation", "cover_taste_judge"
]
# Every key names its derivation, so a change to it misses cleanly.
ANSWER_KEY_VERSION = "reviewer-answer-key-v1"


class ReviewerAnswerStore(Protocol):
    def get(self, task: ReviewerAnswerTask, key: str) -> str | None: ...

    def put(self, task: ReviewerAnswerTask, key: str, document: str) -> None: ...

    def discard(self, task: ReviewerAnswerTask, key: str, document: str) -> None: ...

    def kept(self, task: ReviewerAnswerTask) -> Iterator[tuple[int, str, str]]:
        """Every verified answer `task` holds, as (time kept in microseconds,
        key, answer), read in pages and writing nothing."""
        ...


def reviewer_answer_key(
    task: ReviewerAnswerTask,
    question: dict[str, object],
    engine: str,
    model: str,
    profile: bytes,
) -> str:
    """The SHA-256 of one task's question and the reviewer that answers it.

    `question` holds only what the reviewer is asked about; no case, report,
    attempt or epoch id, settings revision or random value belongs in it.
    """
    return hashlib.sha256(
        canonical_json(
            {
                **question,
                "engine": engine,
                "model": model,
                "profile_sha256": hashlib.sha256(profile).hexdigest(),
                "task": task,
                "v": ANSWER_KEY_VERSION,
            }
        ).encode("utf-8")
    ).hexdigest()


__all__ = [
    "ANSWER_KEY_VERSION",
    "ReviewerAnswerStore",
    "ReviewerAnswerTask",
    "reviewer_answer_key",
]
