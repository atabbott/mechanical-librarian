"""After a regeneration the reviewer is asked only what it has not answered.

Two synthetic works go through the real composed preparation: a description
rewrite, a cover observation and a taste judgement each, all answered by one
counting OpenRouter fake. The real `regenerate-derived` then empties every
derived table, and the next read and background pass find each answer in the
kept store (#2150, ADR-0112). Without the store (`private_root=None`, as
before this change) the same read asks every question again.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

from mechanical_librarian.adapters.persistence import (
    description_advice,
    review_preparation,
)
from mechanical_librarian.adapters.persistence.cover_artifacts import (
    CoverArtifactStore,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_repository,
)
from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
)
from mechanical_librarian.application import (
    cover_observation,
    cover_taste_judge,
    cover_taste_judge_contract,
)
from mechanical_librarian.application import description_advice as service
from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)
from mechanical_librarian.application.reviewer_contracts import (
    openrouter_cover_profile,
    openrouter_profile,
    openrouter_taste_judge_profile,
)
from mechanical_librarian.domain import description_advice as domain
from mechanical_librarian.domain.metadata_report import MetadataReport
from tests.support.description_wording import reword
from tests.support.reviewer_answer_volume import (
    ITEMS,
    KEY,
    MODEL,
    TASKS,
    _access,
    _limit,
    _report,
    _spend,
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


@pytest.mark.parametrize("workers", [1, 2], ids=["in_turn", "at_once"])
def test_two_works_with_the_same_covers_pay_for_one_cover_question(
    volume: _Volume, workers: int
) -> None:
    """Prepared at once, the second work waits for the first one's answer
    rather than ask about the same pictures (#3016)."""
    volume.reports = {
        item: _report(item, "One shared description.", (1, 2)) for item in ITEMS
    }
    volume.prices = dict.fromkeys(TASKS, 1_000)
    second = threading.Event()

    def before_answer(task: str) -> None:
        # The first cover question is answered once a second one is sent, or
        # after the time the other worker has to send it.
        if task == "cover_observation" and workers > 1:
            if volume.counts[task] == 1:
                second.wait(3)
            else:
                second.set()

    volume.before_answer = before_answer
    with volume.composed(kept=True, workers=workers):
        pass
    assert volume.published()["cover_observation"] == 2
    assert volume.taken()["cover_observation"] == 1
    assert volume.pictures == [2]
    with sqlite3.connect(volume.database) as connection:
        assert connection.execute(
            "SELECT questions,reported FROM reviewer_spending "
            "WHERE task='cover_observation'"
        ).fetchall() == [(1, 1_000)]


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


def _compressed_otherwise(volume: _Volume, item: str) -> MetadataReport:
    """``item`` read again by a build whose image library writes the same
    preview pixels as other PNG bytes; its previews are in the store."""
    report = volume.reports[item]
    artifacts = CoverArtifactStore(volume.root / "artifacts")
    sources = []
    for source in report.cover_sources:
        assert source.artifact is not None
        before = artifacts.preview(source.artifact)
        output = io.BytesIO()
        with Image.open(io.BytesIO(before)) as image:
            image.save(output, "PNG", compress_level=0)
        preview = output.getvalue()
        assert preview != before
        artifact = replace(
            source.artifact, preview_digest=hashlib.sha256(preview).hexdigest()
        )
        artifacts.stage_preview(artifact, preview)
        sources.append(replace(source, artifact=artifact))
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=tuple(sources),
    )


def test_a_cover_read_again_with_its_preview_compressed_otherwise_is_compared(
    volume: _Volume,
) -> None:
    """A Pillow update may write one cover's preview as other PNG bytes, so
    the stored reports name two previews for it (#2906). The work still
    prepares, its covers are compared from the newest report's own previews,
    and the same pixels ask the reviewer nothing again.

    Negative control: with a preview looked up by its cover alone, the two
    digests are refused and the work's preparation fails."""
    with volume.composed(kept=True):
        volume.taken()
    report = _compressed_otherwise(volume, "item-1")
    volume.reports["item-1"] = report
    with sqlite3.connect(volume.database) as connection:
        review_preparation.mark_preparation_work_fresh(
            connection, "primary", "ebooks", "item-1"
        )
    with volume.composed(kept=True):
        assert volume.taken() == dict.fromkeys(TASKS, 0)
    with sqlite3.connect(volume.database) as connection:
        assert connection.execute(
            "SELECT state,failure_code FROM review_preparation_work "
            "WHERE item_id='item-1'"
        ).fetchall() == [("complete", None)]
        assert connection.execute(
            "SELECT count(*) FROM current_review_case_lineages lineage "
            "JOIN current_cover_considerations pointer "
            "ON pointer.review_case_id=lineage.review_case_id "
            "JOIN cover_considerations c "
            "ON c.consideration_id=pointer.consideration_id WHERE c.report_id=?",
            (report.report_id,),
        ).fetchone() == (1,)


def test_a_reworded_instruction_asks_only_new_questions(
    volume: _Volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release that rewords the description instruction uses each kept
    answer to the old one, naming what wrote it, and asks a book whose
    source text changed in the new wording (#2973, ADR-0112)."""
    rows = _first_read_and_regeneration(volume)
    before = domain.DESCRIPTION_INSTRUCTION
    reword(monkeypatch)
    with volume.composed(kept=True):
        pass
    assert volume.taken() == volume.counted() == dict.fromkeys(TASKS, 0)
    assert volume.published() == dict.fromkeys(TASKS, 2)
    assert volume.kept_rows() == rows
    assert _instructions(volume) == {before}

    volume.regenerate()
    volume.reports["item-1"] = _report(
        "item-1", "A changed synthetic description.", (1, 2)
    )
    with volume.composed(kept=True):
        pass
    assert volume.taken() == {**dict.fromkeys(TASKS, 0), "description_rewrite": 1}
    assert _instructions(volume) == {before, domain.DESCRIPTION_INSTRUCTION}


def test_a_wording_a_release_does_not_list_is_asked_again(
    volume: _Volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: without the earlier wording listed, every description is
    asked and paid for again."""
    _first_read_and_regeneration(volume)
    reword(monkeypatch, listed=False)
    with volume.composed(kept=True):
        pass
    assert volume.taken() == {**dict.fromkeys(TASKS, 0), "description_rewrite": 2}


def test_a_question_the_product_repeats_itself_uses_its_kept_answer(
    volume: _Volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build that did not list the earlier wording left the descriptions
    unasked at the daily limit. When the limit resets, a build that lists it
    uses the kept answer: only the owner's Retry pays again (#2973)."""
    listed = domain.DESCRIPTION_WORDINGS
    _first_read_and_regeneration(volume)
    reword(monkeypatch, listed=False)
    volume.description_daily_requests = 1
    with volume.composed(kept=True):
        pass
    assert volume.taken() == dict.fromkeys(TASKS, 0)
    with sqlite3.connect(volume.database) as connection:
        # An earlier day's: attempts carry the wall clock, not the volume's.
        assert (
            connection.execute(
                "UPDATE description_advice_attempts SET created_at=10,updated_at=10 "
                "WHERE state='failed' AND failure='daily_limit'"
            ).rowcount
            == 2
        )

    wordings = (*domain.DESCRIPTION_WORDINGS, *listed)
    for module in (domain, description_advice, service):
        monkeypatch.setattr(module, "DESCRIPTION_WORDINGS", wordings)
    volume.description_daily_requests = 5_000
    volume.now += 30 * 86_400
    for _ in range(2):
        with volume.composed(kept=True):
            pass
        assert volume.taken() == dict.fromkeys(TASKS, 0)
    assert volume.published()["description_rewrite"] == 2


@pytest.mark.parametrize("refused_by", ["daily", "credit"])
def test_an_owners_retry_repeated_after_a_refusal_still_asks(
    volume: _Volume, refused_by: str
) -> None:
    """The owner's Retry asks for a new answer. One refused at the daily limit
    or without credit is repeated by the product, and is still the owner's: it
    never gets back the kept answer it was pressed to replace (#2973)."""
    with volume.composed(kept=True):
        pass
    assert volume.taken() == dict.fromkeys(TASKS, 2)
    failure = "daily_limit" if refused_by == "daily" else "unavailable"
    if refused_by == "daily":
        volume.description_daily_requests = 2
    else:
        volume.refusal[0] = "quota_exhausted"
    _retry_one_description(volume)
    with volume.composed(kept=True):
        pass
    volume.taken()
    with sqlite3.connect(volume.database) as connection:
        # An earlier day's: attempts carry the wall clock, not the volume's.
        assert (
            connection.execute(
                "UPDATE description_advice_attempts SET created_at=10,updated_at=10 "
                "WHERE state='failed' AND failure=?",
                (failure,),
            ).rowcount
            == 1
        )

    volume.description_daily_requests = 5_000
    volume.refusal[0] = None
    volume.now += 30 * 86_400
    if refused_by == "credit":
        _release_hold(volume)
    asked = 0
    for _ in range(3):
        with volume.composed(kept=True):
            pass
        asked += volume.taken()["description_rewrite"]
    assert asked == 1


def _retry_one_description(volume: _Volume) -> None:
    repository = open_repository(volume.database, cross_thread=True)
    try:
        (case_id,) = repository._connection.execute(
            "SELECT review_case_id FROM current_description_advice ORDER BY 1"
        ).fetchone()
        repository.description_advice_store().request_retry(case_id, int(time.time()))
    finally:
        repository.close()


def _release_hold(volume: _Volume) -> None:
    """End the service's pause as an answer from it does."""
    repository = open_repository(volume.database, cross_thread=True)
    try:
        store = repository.reviewer_access_store()
        revision = store.read()[0].revision
        assert store.release_hold("openrouter", revision, volume.now)
    finally:
        repository.close()


def test_a_cover_suggestion_kept_under_an_earlier_schema_is_used(
    volume: _Volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2861 bounded the schema's confidence; suggestions kept before it are
    still used (#2973)."""
    with monkeypatch.context() as earlier:
        earlier.setattr(
            cover_taste_judge_contract,
            "TASTE_JUDGE_SCHEMA_SHA256",
            cover_taste_judge_contract._EARLIER_SCHEMAS[0],
        )
        rows = _first_read_and_regeneration(volume)
    with volume.composed(kept=True):
        pass
    assert volume.taken() == dict.fromkeys(TASKS, 0)
    assert volume.published() == dict.fromkeys(TASKS, 2)
    assert volume.kept_rows() == rows


def _instructions(volume: _Volume) -> set[str]:
    """The wording each stored description answered."""
    known = {
        hashlib.sha256(wording.instruction.encode()).hexdigest(): wording.instruction
        for wording in domain.DESCRIPTION_WORDINGS
    }
    with sqlite3.connect(volume.database) as connection:
        return {
            known[digest]
            for (digest,) in connection.execute(
                "SELECT json_extract(document,'$.instruction_digest') "
                "FROM description_advice_candidates"
            )
        }


_PROFILES = {
    "description_rewrite": openrouter_profile,
    "cover_observation": openrouter_cover_profile,
    "cover_taste_judge": openrouter_taste_judge_profile,
}


@pytest.mark.parametrize("task", TASKS)
def test_a_family_moved_to_a_newer_model_asks_nothing_again(
    volume: _Volume, task: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release that runs the owner's family on a newer model uses what the
    earlier model answered, and each stored result names the model that
    wrote it; the store still opens (#2973, ADR-0112)."""
    rows = _first_read_and_regeneration(volume)
    newer = "synthetic/newer-reviewer"
    _select(volume, task, newer)

    def earlier(asked: str, _engine: str, model: str) -> tuple[tuple[str, bytes], ...]:
        return ((MODEL, _PROFILES[asked](MODEL)),) if model == newer else ()

    for module in (service, description_advice, cover_observation, cover_taste_judge):
        monkeypatch.setattr(module, "earlier_reviewers", earlier)
    for _ in range(2):
        with volume.composed(kept=True):
            pass
        assert volume.taken() == volume.counted() == dict.fromkeys(TASKS, 0)
        assert volume.published() == dict.fromkeys(TASKS, 2)
    assert volume.kept_rows() == rows
    with sqlite3.connect(volume.database) as connection:
        assert set(
            connection.execute(
                "SELECT attempt.model,json_extract(candidate.document,'$.model') "
                "FROM description_advice_attempts attempt "
                "JOIN description_advice_candidates candidate "
                "ON candidate.attempt_id=attempt.attempt_id"
            )
        ) == {(MODEL, MODEL)}
        assert set(
            connection.execute(
                "SELECT judgement.model,json_extract(verdict.document,'$.model') "
                "FROM cover_taste_judgements judgement JOIN cover_taste_verdicts "
                "verdict ON verdict.judgement_id=judgement.judgement_id"
            )
        ) == {(MODEL, MODEL)}


def _select(volume: _Volume, task: str, model: str) -> None:
    repository = open_repository(volume.database, cross_thread=True)
    try:
        access = volume.access(repository)
        access.configure_openrouter(
            expected_revision=access.read().revision,
            api_key=KEY,
            model=model,
            task=task,  # type: ignore[arg-type]  # reason: a reviewer task
        )
    finally:
        repository.close()


def _change(volume: _Volume, change: str) -> str:
    """Make one change a reviewer answer depends on; returns the task that
    must ask again."""
    if change != "taste_rules":
        task = {
            "description_model": "description_rewrite",
            "cover_model": "cover_observation",
        }[change]
        _select(volume, task, "synthetic/other-reviewer")
        return task
    repository = open_repository(volume.database, cross_thread=True)
    try:
        repository._connection.execute(
            "INSERT INTO cover_taste_profile_versions "
            "SELECT 2,NULL,0,json_set(document,'$.version',2,"
            "'$.rules[0].text','Warm colour.') "
            "FROM cover_taste_profile_versions WHERE version=1"
        )
        repository._connection.commit()
        return "cover_taste_judge"
    finally:
        repository.close()


@pytest.mark.parametrize("change", ("description_model", "cover_model", "taste_rules"))
def test_a_model_or_rules_the_owner_changed_ask_only_their_task(
    volume: _Volume, change: str
) -> None:
    _first_read_and_regeneration(volume)
    task = _change(volume, change)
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
