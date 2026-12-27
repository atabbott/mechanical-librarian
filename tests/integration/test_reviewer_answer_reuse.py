"""After a regeneration the reviewer is asked only what it has not answered.

Two synthetic works go through the real composed preparation: a description
rewrite, a cover observation and a taste judgement each, all answered by one
counting OpenRouter fake. The real `regenerate-derived` then empties every
derived table, and the next read and background pass find each answer in the
kept store (#2150, ADR-0112). Without the store (`private_root=None`, as
before this change) the same read asks every question again.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_repository,
)
from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
)
from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)
from tests.support.reviewer_answer_volume import (
    KEY,
    TASKS,
    _report,
    _Volume,
    prepared_volume,
)


@pytest.fixture
def volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Volume:
    return prepared_volume(tmp_path, monkeypatch, _Volume)


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "store_absent"])
def test_a_regeneration_asks_the_reviewer_nothing_again(
    volume: _Volume, kept: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    with volume.composed(kept=kept):
        pass
    first = volume.taken()
    rows = volume.kept_rows()
    daily = volume.daily()
    assert first == {
        "description_rewrite": 2,
        "cover_observation": 2,
        "cover_taste_judge": 2,
    }
    # One description, two pictures and one verdict for each work.
    assert len(rows) == (8 if kept else 0)
    assert volume.published() == first
    assert volume.counted() == first
    # Each paid request is counted toward its task's daily limit (#2773).
    assert daily == [
        ("cover_observation", 2, None),
        ("cover_taste_judge", 2, None),
        ("description_rewrite", 2, None),
    ]

    volume.regenerate()
    assert volume.counted() == dict.fromkeys(TASKS, 0)
    assert volume.kept_rows() == rows
    # The regeneration dropped everything published from the answers, so the
    # second read has to publish it again.
    assert volume.published() == dict.fromkeys(TASKS, 0)
    with volume.composed(kept=kept):
        pass
    again = volume.taken()
    assert volume.published() == first
    # A kept answer adds nothing to the notice's count; a live one adds one.
    assert volume.counted() == again
    if kept:
        assert again == dict.fromkeys(TASKS, 0)
        # A kept answer is not a paid request, and the regeneration kept the
        # ledger's count: each day's count is the first read's (#2773).
        assert volume.daily() == daily
    else:
        assert again == first
        # The regeneration reset no day's count: the second read's requests
        # are added to the first's.
        assert volume.daily() == [(task, 4, stopped) for task, _, stopped in daily]
    assert volume.kept_rows() == rows
    assert "reviewer_answer_store" not in capsys.readouterr().err


def _first_read_and_regeneration(volume: _Volume) -> list[tuple[object, ...]]:
    with volume.composed(kept=True):
        pass
    assert volume.taken() == dict.fromkeys(TASKS, 2)
    volume.regenerate()
    return volume.kept_rows()


def test_one_changed_description_asks_one_description_only(volume: _Volume) -> None:
    """A new report id for the changed work must not ask its cover again:
    the cover and taste keys hold pictures, not the report's references."""
    _first_read_and_regeneration(volume)
    volume.reports["item-1"] = _report(
        "item-1", "A changed synthetic description.", (1, 2)
    )
    with volume.composed(kept=True):
        pass
    assert (
        volume.taken()
        == volume.counted()
        == {
            "description_rewrite": 1,
            "cover_observation": 0,
            "cover_taste_judge": 0,
        }
    )


def test_a_work_gaining_a_picture_asks_about_that_picture_alone(
    volume: _Volume,
) -> None:
    """Its comparison sends one request holding the new picture, counted
    once; losing a picture again sends nothing (#2277)."""
    _first_read_and_regeneration(volume)
    volume.pictures.clear()
    volume.stage((5,))
    volume.reports["item-1"] = _report(
        "item-1", "A first synthetic description.", (1, 2, 5)
    )
    with volume.composed(kept=True):
        pass
    assert volume.taken()["cover_observation"] == 1
    assert volume.pictures == [1]
    assert volume.counted()["cover_observation"] == 1
    # The first read's two requests and this one.
    assert volume.daily()[0] == ("cover_observation", 3, None)

    volume.reports["item-1"] = _report(
        "item-1", "A first synthetic description.", (1, 2)
    )
    with volume.composed(kept=True):
        pass
    assert volume.taken()["cover_observation"] == 0
    assert volume.pictures == [1]


def _change(volume: _Volume, change: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """Make one change a reviewer answer depends on; returns the task that
    must ask again."""
    if change == "instruction":
        # A new build's instruction, everywhere the build reads it.
        from mechanical_librarian.adapters.persistence import description_advice
        from mechanical_librarian.adapters.reviewers import lab, openrouter
        from mechanical_librarian.application import description_advice as service
        from mechanical_librarian.domain import description_advice as domain

        changed = domain.DESCRIPTION_INSTRUCTION + " Keep it short."
        for module in (domain, service, description_advice, openrouter, lab):
            monkeypatch.setattr(module, "DESCRIPTION_INSTRUCTION", changed)
        return "description_rewrite"
    repository = open_repository(volume.database, cross_thread=True)
    try:
        if change == "taste_rules":
            repository._connection.execute(
                "INSERT INTO cover_taste_profile_versions "
                "SELECT 2,NULL,0,json_set(document,'$.version',2,"
                "'$.rules[0].text','Warm colour.') "
                "FROM cover_taste_profile_versions WHERE version=1"
            )
            repository._connection.commit()
            return "cover_taste_judge"
        task = {
            "description_model": "description_rewrite",
            "cover_model": "cover_observation",
        }[change]
        access = volume.access(repository)
        access.configure_openrouter(
            expected_revision=access.read().revision,
            api_key=KEY,
            model="synthetic/other-reviewer",
            task=task,  # type: ignore[arg-type]  # reason: both are reviewer tasks
        )
        return task
    finally:
        repository.close()


@pytest.mark.parametrize(
    "change", ("description_model", "cover_model", "instruction", "taste_rules")
)
def test_a_changed_model_instruction_or_profile_asks_only_its_task(
    volume: _Volume, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _first_read_and_regeneration(volume)
    task = _change(volume, change, monkeypatch)
    with volume.composed(kept=True):
        pass
    assert volume.taken() == {name: 2 if name == task else 0 for name in TASKS}


def _planted(task: str, kept: str) -> str:
    """An answer that inflates cleanly under its digest but fails admission:
    for the taste judge, a choice of a picture that was never sent."""
    if task == "cover_taste_judge":
        return canonical_json(
            {
                "candidate": "f" * 64,
                "confidence": 61,
                "decision": "choose",
                "rules": [1],
            }
        )
    value = json.loads(kept)
    if task == "description_rewrite":
        value["request_sha256"] = "0" * 64
    else:
        value["observations"][0]["placeholder"] = "planted label"
    return canonical_json(value)


@pytest.mark.parametrize("task", TASKS)
def test_a_kept_answer_that_fails_admission_is_asked_again_with_one_event(
    volume: _Volume, task: str, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = _first_read_and_regeneration(volume)
    path = volume.root / "private" / "reviewer-answers.sqlite"
    store = SQLiteReviewerAnswerStore.open(path)
    ((key,),) = [(row[1],) for row in rows if row[0] == task][:1]
    planted = _planted(task, store.get(task, key) or "")  # type: ignore[arg-type]  # reason: task is one of the three
    store.put(task, key, planted)  # type: ignore[arg-type]  # reason: task is one of the three
    store.close()
    capsys.readouterr()

    with volume.composed(kept=True):
        pass
    assert volume.taken() == {name: 1 if name == task else 0 for name in TASKS}
    captured = capsys.readouterr().err
    events = [
        json.loads(line)
        for line in captured.splitlines()
        if '"reviewer_answer_store"' in line
    ]
    assert events == [
        {
            "event": "reviewer_answer_store",
            "level": "warning",
            "reviewer_task": task,
            "store_fault": "answer_refused",
        }
    ]
    assert "planted" not in captured and "f" * 64 not in captured
    # The live answer replaced the refused one under the same key.
    store = SQLiteReviewerAnswerStore.open(path)
    assert store.get(task, key) not in {None, planted}  # type: ignore[arg-type]  # reason: task is one of the three
    store.close()
    if task == "cover_taste_judge":
        # A judged-again verdict is stored, and counted as a request.
        with sqlite3.connect(volume.database) as connection:
            assert connection.execute(
                "SELECT count(*) FROM cover_taste_verdicts"
            ).fetchone() == (2,)
        assert volume.daily() == [
            ("cover_observation", 2, None),
            ("cover_taste_judge", 3, None),
            ("description_rewrite", 2, None),
        ]


def test_a_refused_store_file_costs_requests_and_one_event(
    volume: _Volume, capsys: pytest.CaptureFixture[str]
) -> None:
    path = volume.root / "private" / "reviewer-answers.sqlite"
    path.write_bytes(b"not a reviewer-answer database")
    path.chmod(0o600)
    capsys.readouterr()
    with volume.composed(kept=True):
        pass
    assert volume.taken() == dict.fromkeys(TASKS, 2)
    assert path.read_bytes() == b"not a reviewer-answer database"
    events = [
        json.loads(line)
        for line in capsys.readouterr().err.splitlines()
        if '"reviewer_answer_store"' in line
    ]
    assert events == [
        {
            "event": "reviewer_answer_store",
            "level": "warning",
            "store_fault": "unavailable",
        }
    ]


def test_under_a_monthly_limit_only_the_real_request_is_held_and_counted(
    volume: _Volume,
) -> None:
    """ADR-0120 decision 13 with #2277: after a regeneration under a limit,
    a comparison answered wholly from kept observations is neither held
    nor counted, and neither is a kept description; a work that gained a
    picture holds one question, counted once, and once released it sends
    the one request holding that picture alone."""
    from tests.integration.test_reviewer_spending_held import _access, _limit, _spend

    volume.prices = dict.fromkeys(TASKS, 450_000_000)
    _first_read_and_regeneration(volume)
    view = _limit(volume, 10)
    # All but $0.05: the stand-in question no longer fits.
    _spend(volume, 9_950_000_000 - view.used)
    volume.pictures.clear()
    volume.stage((5,))
    volume.reports["item-1"] = _report(
        "item-1", "A first synthetic description.", (1, 2, 5)
    )
    with volume.composed(kept=True):
        pass
    assert volume.taken() == dict.fromkeys(TASKS, 0)
    waiting = _access(volume, lambda access: access.spending()).waiting
    assert waiting is not None
    assert (waiting.cover_observation, waiting.description_rewrite) == (1, 0)
    assert waiting.fits is False
    _limit(volume, 20)
    with volume.composed(kept=True):
        pass
    assert volume.taken()["cover_observation"] == 1
    assert volume.pictures == [1]
