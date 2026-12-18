"""A cover observation the reviewer already made is put back, not asked again.

The kept answer names each picture by its digest, so a report read again
under another id, whose packet names the same pictures by other references,
reuses it; a kept answer that does not bind to the pictures sent is deleted
and asked again (#2150, ADR-0112).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
)
from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)
from mechanical_librarian.application.cover_observation import (
    cover_observation_answer_key,
    observe_cover_packet,
)
from mechanical_librarian.application.cover_packets import prepare_cover_packet
from mechanical_librarian.domain.metadata_report import (
    FileFacts,
    MetadataReport,
    TargetFacts,
    default_target_fields,
)
from tests.support.cover_producers import _preview, _source
from tests.support.cover_reviewer_results import _observer_result

_PROFILE = b"synthetic-profile"


def _packet(
    title: str, count: int = 3
) -> tuple[bytes, tuple[tuple[str, str, bytes], ...]]:
    """One packet over the same `count` pictures, in a report titled `title`."""
    payloads = tuple(_preview(index) for index in range(1, count + 1))
    sources = tuple(
        _source(index, payload) for index, payload in enumerate(payloads, 1)
    )
    report = MetadataReport.create(
        target=TargetFacts("synthetic", "books", "item", default_target_fields(title)),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(),
        local_reasons=("no_opening_claims",),
        providers=(),
        cover_sources=tuple(sorted(sources, key=lambda value: value.source_id)),
    )
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }
    packet = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: by_artifact[artifact]
    )
    return packet.document.encode(), tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )


class _Reviewer:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *args: object) -> str:
        self.calls += 1
        return _observer_result(*args)  # type: ignore[arg-type]  # reason: the reviewer's five arguments, forwarded


def _observe(
    store: SQLiteReviewerAnswerStore, title: str, reviewer: _Reviewer
) -> dict[str, object]:
    packet, images = _packet(title)
    key = cover_observation_answer_key(
        images, "openrouter", "synthetic/vision", _PROFILE
    )
    return json.loads(
        observe_cover_packet(
            _PROFILE, packet, images, reviewer, kept=(store, key)
        ).document
    )


def _events(captured: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in captured.splitlines() if line]


@pytest.fixture
def store(tmp_path: Path):
    value = SQLiteReviewerAnswerStore.open(tmp_path / "reviewer-answers.sqlite")
    try:
        yield value
    finally:
        value.close()


def test_a_kept_observation_is_reused_under_another_reports_references(
    store: SQLiteReviewerAnswerStore,
) -> None:
    asked = _Reviewer()
    live = _observe(store, "A synthetic title", asked)
    assert asked.calls == 1
    assert store._connection.execute(
        "SELECT count(*) FROM reviewer_answers"
    ).fetchone() == (1,)

    silent = _Reviewer()
    reused = _observe(store, "Another synthetic title", silent)
    assert silent.calls == 0
    assert reused["cover_packet_reference"] != live["cover_packet_reference"]
    # Exactly the report a live answer to the second packet assembles.
    packet, images = _packet("Another synthetic title")
    assert reused == json.loads(
        observe_cover_packet(_PROFILE, packet, images, _Reviewer()).document
    )


def _plant(store: SQLiteReviewerAnswerStore, change: str) -> str:
    """Keep a first answer, then rewrite it as `change` says; returns its key."""
    _observe(store, "A synthetic title", _Reviewer())
    ((key, kept),) = [
        (key, store.get("cover_observation", key))
        for (key,) in store._connection.execute("SELECT key FROM reviewer_answers")
    ]
    value = json.loads(kept or "")
    observations = value["observations"]
    if change == "absent_picture":
        observations[0]["candidate_reference"] = "f" * 64
    elif change == "missing_picture":
        observations.pop()
    elif change == "extra_picture":
        observations.append({**observations[0], "candidate_reference": "f" * 64})
    elif change == "unhashable_reference":
        observations[0]["candidate_reference"] = ["f" * 64]
    elif change == "wrong_label":
        observations[0]["placeholder"] = "planted label"
    else:
        value = {"planted": True}
    store.put("cover_observation", key, canonical_json(value))
    return key


@pytest.mark.parametrize(
    "change",
    (
        "absent_picture",
        "missing_picture",
        "extra_picture",
        "unhashable_reference",
        "wrong_label",
        "shape",
    ),
)
def test_a_kept_observation_that_does_not_bind_is_deleted_and_asked_again(
    store: SQLiteReviewerAnswerStore,
    change: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = _plant(store, change)
    capsys.readouterr()
    asked = _Reviewer()
    _observe(store, "Another synthetic title", asked)
    assert asked.calls == 1
    captured = capsys.readouterr().err
    assert "planted" not in captured
    assert _events(captured) == [
        {
            "event": "reviewer_answer_store",
            "level": "warning",
            "reviewer_task": "cover_observation",
            "store_fault": "answer_refused",
        }
    ]
    # The live answer was kept in its place, and is used next time.
    assert "planted" not in (store.get("cover_observation", key) or "planted")
    silent = _Reviewer()
    _observe(store, "A third synthetic title", silent)
    assert silent.calls == 0


def test_without_a_store_every_observation_is_asked() -> None:
    packet, images = _packet("A synthetic title")
    asked = _Reviewer()
    for _ in range(2):
        observe_cover_packet(_PROFILE, packet, images, asked)
    assert asked.calls == 2
