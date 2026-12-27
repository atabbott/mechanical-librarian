"""The #2277 replay over answers kept for whole sets (#2277).

Two synthetic works are compared through the real composed preparation;
their answers are then written again as a build before #2277 kept them,
one for each comparison's whole set. The replay must count the pictures
those requests held, the pictures asked once each, the answers no reviewer
kept, and no comparison whose report the policy would refuse, and print
nothing but counts and closed vocabulary.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from pathlib import Path

import pytest
from scripts import cover_observation_reuse_replay as replay

from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
)
from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)
from mechanical_librarian.application.cover_observation import (
    CURRENT_CONTRACT,
    cover_observation_answer_key,
)
from mechanical_librarian.application.reviewer_contracts import (
    openrouter_cover_profile,
)
from tests.support.reviewer_answer_volume import MODEL, _Volume, prepared_volume


def _comparisons(database: Path) -> list[dict[str, dict[str, str]]]:
    """Each current comparison's labels by picture digest."""
    with sqlite3.connect(database) as connection:
        rows = connection.execute(replay._CURRENT).fetchall()
    found = []
    for (row,) in rows:
        value = json.loads(row)
        digest_of = {
            candidate["reference"]: candidate["transport_sha256"]
            for candidate in json.loads(value["packet_document"])["candidates"]
        }
        found.append(
            {
                digest_of[observation["candidate_reference"]]: observation
                for observation in json.loads(value["observation_document"])[
                    "observations"
                ]
            }
        )
    return found


def _set_answer(
    store: SQLiteReviewerAnswerStore,
    labels: dict[str, dict[str, str]],
    model: str = MODEL,
) -> None:
    """Keep one answer for the set `labels` names, as main kept it."""
    store.put(
        "cover_observation",
        cover_observation_answer_key(
            labels, "openrouter", model, openrouter_cover_profile(model)
        ),
        canonical_json(
            {
                "observations": [
                    {
                        "candidate_reference": digest,
                        **{name: value[name] for name in CURRENT_CONTRACT.names},
                    }
                    for digest, value in labels.items()
                ],
                "schema_version": CURRENT_CONTRACT.output_schema_version,
            }
        ),
    )


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    volume = prepared_volume(tmp_path, monkeypatch, _Volume)
    with volume.composed(kept=True):
        pass
    first, second = _comparisons(volume.database)
    answers = tmp_path / "main-reviewer-answers.sqlite"
    store = SQLiteReviewerAnswerStore.open(answers)
    _set_answer(store, first)
    _set_answer(store, second)
    # A later comparison of the first work beside one picture of the second.
    extra = next(iter(second))
    _set_answer(store, {**first, extra: second[extra]})
    _set_answer(store, first, model="synthetic/other-reviewer")
    store.close()
    return answers, volume.database


def _run(answers: Path, database: Path) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    status = replay.main(
        ["--answers", str(answers), "--database", str(database)],
        stdout=stdout,
        stderr=stderr,
    )
    return status, stdout.getvalue(), stderr.getvalue()


def test_the_replay_counts_pictures_sent_before_and_after(
    stores: tuple[Path, Path],
) -> None:
    answers, database = stores
    digests = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in stores}
    status, output, errors = _run(answers, database)
    assert (status, errors) == (0, "")
    assert json.loads(output) == {
        "schema": "cover-observation-reuse-replay-v1",
        "pictures_sent_before": 7,
        "pictures_sent_after": 4,
        "unattributed_rows": 1,
        "comparisons_checked": 2,
        "decisions_changed": 0,
    }
    # Read-only: neither copy is written.
    assert {
        path: hashlib.sha256(path.read_bytes()).hexdigest() for path in stores
    } == digests


def test_an_unreadable_copy_is_refused_with_a_closed_message(
    stores: tuple[Path, Path], tmp_path: Path
) -> None:
    answers, _database = stores
    status, output, errors = _run(answers, tmp_path / "absent.sqlite3")
    assert (status, output) == (2, "")
    assert errors == "cover-observation-reuse-replay: database unreadable\n"


def test_the_output_admits_only_its_own_keys_and_counts() -> None:
    with pytest.raises(replay.Refusal):
        replay.require_aggregate({"schema": "a synthetic title"})
    with pytest.raises(replay.Refusal):
        replay.require_aggregate({"decisions_changed": -1})
