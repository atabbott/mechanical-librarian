"""Which cover a History entry shows, and the binder its route reads (#2276).

`history_cover_choice` is the one rule History names a picture by and the
route serves by, so each refusal here holds for both. The binder's own
refusals are proved over a store double; the real store and app are in
`tests/integration/test_history_cover_picture_route.py`.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.application.review_covers import history_choice_preview
from mechanical_librarian.application.review_web import (
    ReviewWebError,
    history_cover_choice,
)
from mechanical_librarian.domain.cover_automatic_decision import SCHEMA_VERSION
from tests.unit.test_cover_activation import _selected_cover

_A, _B, _C = ("a" * 64, "b" * 64, "c" * 64)
_CASE = "review_case_" + "1" * 64
_CONSIDERATION = "cover_consideration_" + "2" * 64
_DECISION = "human_decision_" + "3" * 64


def _candidate(
    artifact: str,
    preview: str | None,
    *,
    incumbent: bool = False,
    kind: str = "candidate",
    reference: str = "cover_ref_x",
) -> dict[str, object]:
    return {
        "artifact_id": artifact,
        "candidate_kind": kind,
        "incumbent": incumbent,
        "preview_sha256": preview,
        "reference": reference,
    }


_CANDIDATES = (
    _candidate("cover_current", _A, incumbent=True, reference="cover_ref_1"),
    _candidate("cover_other", _B, reference="cover_ref_2"),
)


@pytest.mark.parametrize(
    ("kind", "outcome", "artifact", "reference", "expected"),
    (
        pytest.param("selected", "accept", "cover_other", None, _B, id="accept"),
        pytest.param("kept_incumbent", "keep_current", None, None, _A, id="keep"),
        pytest.param(
            "selected", None, "cover_other", "cover_ref_2", _B, id="automatic"
        ),
        pytest.param(
            "selected",
            None,
            "cover_other",
            "cover_ref_1",
            None,
            id="automatic_other_ref",
        ),
        pytest.param(
            "kept_incumbent", None, None, "cover_ref_1", None, id="automatic_kept"
        ),
        pytest.param("selected", "keep_current", None, None, None, id="selected_keep"),
        pytest.param(
            "kept_incumbent", "accept", "cover_other", None, None, id="kept_accept"
        ),
        pytest.param("selected", "accept", None, None, None, id="accept_no_value"),
        pytest.param("selected", "accept", "cover_gone", None, None, id="no_match"),
        pytest.param("no_action", "reject", None, None, None, id="no_action"),
        pytest.param("stale", "accept", "cover_other", None, None, id="stale"),
        pytest.param("superseded", None, None, None, None, id="superseded"),
        pytest.param("automatic_prepared", None, None, None, None, id="prepared"),
        pytest.param(
            "owner_retry_prepared", None, None, None, None, id="retry_prepared"
        ),
    ),
)
def test_the_rule_shows_only_the_cover_chosen_or_kept(
    kind: str,
    outcome: str | None,
    artifact: str | None,
    reference: str | None,
    expected: str | None,
) -> None:
    assert history_cover_choice(_CANDIDATES, kind, outcome, artifact, reference) == (
        expected
    )


@pytest.mark.parametrize(
    "candidates",
    (
        pytest.param(
            (_candidate("cover_other", _B), _candidate("cover_other", _C)),
            id="several",
        ),
        pytest.param((_candidate("cover_other", None),), id="decoder_refused"),
        pytest.param((_candidate("cover_other", _B, kind="retained"),), id="retained"),
        pytest.param((_candidate("cover_other", "B" * 64),), id="not_a_digest"),
        pytest.param((), id="none"),
    ),
)
def test_no_single_readable_candidate_shows_nothing(
    candidates: tuple[dict[str, object], ...],
) -> None:
    assert (
        history_cover_choice(candidates, "selected", "accept", "cover_other", None)
        is None
    )


def test_a_retained_or_shared_incumbent_keep_shows_nothing() -> None:
    assert (
        history_cover_choice(
            (_candidate("cover_x", _A, incumbent=True, kind="retained"),),
            "kept_incumbent",
            "keep_current",
            None,
            None,
        )
        is None
    )
    assert (
        history_cover_choice(
            (
                _candidate("cover_x", _A, incumbent=True),
                _candidate("cover_y", _B, incumbent=True),
            ),
            "kept_incumbent",
            "keep_current",
            None,
            None,
        )
        is None
    )


class _Store:
    def __init__(self, row: tuple[str, str, str] | None | Exception) -> None:
        self.row = row
        self.asked: list[tuple[str, str, str]] = []

    def read_history_cover_choice(
        self, review_case_id: str, consideration_id: str, decision_id: str
    ) -> tuple[str, str, str] | None:
        self.asked.append((review_case_id, consideration_id, decision_id))
        if isinstance(self.row, Exception):
            raise self.row
        return self.row


def _bound(store: _Store, *ids: str) -> str:
    return history_choice_preview(store, *(ids or (_CASE, _CONSIDERATION, _DECISION)))  # type: ignore[arg-type]


def _refused(store: _Store, code: str, *ids: str) -> None:
    with pytest.raises(ReviewWebError) as raised:
        _bound(store, *ids)
    assert raised.value.code == code


@pytest.mark.parametrize(
    "ids",
    (
        (_CASE.upper(), _CONSIDERATION, _DECISION),
        (_CASE, _CONSIDERATION, "automatic_choice_" + "3" * 64),
        (_CASE, _DECISION, _CONSIDERATION),
        (_CASE, _CONSIDERATION, _A),
        (_CASE + "0", _CONSIDERATION, _DECISION),
    ),
)
def test_a_malformed_id_is_missing_before_the_store_is_read(
    ids: tuple[str, str, str],
) -> None:
    store = _Store(None)
    _refused(store, "missing", *ids)
    assert store.asked == []


def test_absence_is_missing_and_a_store_fault_unavailable() -> None:
    _refused(_Store(None), "missing")
    _refused(_Store(RuntimeError("synthetic")), "unavailable")
    # An owner decision History cannot read is joined to nothing.
    _refused(_Store(("selected", json.dumps({"candidates": []}), "{}")), "missing")
    # Evidence History could not read either.
    _refused(_Store(("selected", "not json", "{}")), "unavailable")
    automatic = json.dumps({"schema_version": SCHEMA_VERSION})
    _refused(
        _Store(("selected", json.dumps({"candidates": []}), automatic)), "unavailable"
    )


def test_the_binder_reads_the_owner_choice_by_the_same_rule() -> None:
    """A real owner accept: the binder serves its chosen candidate's preview,
    and nothing for the same choice over a retained, unreadable or missing
    candidate, or with its event kind disagreeing."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        selected = _selected_cover(root)
        try:
            decision = selected.decision.to_json()
            chosen: dict[str, Any] = dict(selected.selected)
            candidates = selected.consideration["candidates"]

            def store(kind: str, *replace: dict[str, Any]) -> _Store:
                rows = [
                    {**row, **next(iter(replace), {})}
                    if row["artifact_id"] == chosen["artifact_id"]
                    else row
                    for row in candidates
                ]
                return _Store((kind, json.dumps({"candidates": rows}), decision))

            assert _bound(store("selected")) == chosen["preview_sha256"]
            _refused(store("kept_incumbent"), "missing")
            _refused(store("no_action"), "missing")
            _refused(store("selected", {"candidate_kind": "retained"}), "missing")
            _refused(store("selected", {"preview_sha256": None}), "missing")
            _refused(store("selected", {"artifact_id": "cover_" + _C}), "missing")
        finally:
            selected.repository.close()
