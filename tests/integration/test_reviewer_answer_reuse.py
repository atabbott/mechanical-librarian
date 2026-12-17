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
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
)
from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterAccountStatus
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewRequest,
    canonical_json,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeReply,
)
from mechanical_librarian.application.regenerate_derived import regenerate_derived
from mechanical_librarian.application.review_pipeline import (
    ReviewPreparationPipeline,
    ReviewPreparationSupervisor,
)
from mechanical_librarian.application.reviewer_access import (
    OpenRouterFactory,
    ReviewerAccessOperations,
)
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetFacts,
)
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.integration.test_cover_taste_judge import _answer as _taste_answer
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.cover_producers import _preview, _source
from tests.support.description_advice import _description_candidate
from tests.support.ledger_partition import rewrite
from tests.unit.test_cover_packets import _observer_result
from tests.unit.test_shadow_outcome_persistence import _pipeline_configuration

MODEL = "synthetic/reviewer"
KEY = "synthetic-openrouter-key-0000"
PRODUCER = "f" * 64
# Far enough past the epoch that the taste profile has settled.
NOW = 30 * 86_400
ITEMS = ("item-1", "item-2")
TASKS = ("description_rewrite", "cover_observation", "cover_taste_judge")


@dataclass
class _Reviewer:
    """One OpenRouter client for all three tasks, counting each request."""

    model: str
    counts: Counter[str]
    description: dict[str, str] = field(default_factory=dict)

    def probe(self) -> OpenRouterAccountStatus:
        return OpenRouterAccountStatus(
            tier="paid",
            model=self.model,
            input_modalities=("text", "image"),
            output_modalities=("text",),
            structured_outputs=True,
            observed_at=1,
            prompt_price="0.000003",
            completion_price="0.000015",
            image_price="0.0048",
            request_price="0",
        )

    def probe_description(self) -> OpenRouterAccountStatus:
        return self.probe()

    def run_description(
        self, _profile: bytes, instruction: bytes, packet: bytes, schema: bytes
    ) -> str:
        self.counts["description_rewrite"] += 1
        request = ContainedReviewRequest(
            instruction.decode(), packet.decode(), schema.decode()
        )
        return canonical_json(
            {
                "request_sha256": request.digest,
                "result": {
                    "description": "A rewritten synthetic description.",
                    "disposition": "ready",
                },
            }
        )

    def run(self, *args: Any) -> str:
        self.counts["cover_observation"] += 1
        return _observer_result(*args)

    def run_taste_judge(
        self, _profile: bytes, request: AdmittedTasteJudgeRequest
    ) -> TasteJudgeReply:
        self.counts["cover_taste_judge"] += 1
        return TasteJudgeReply(_taste_answer(request), True)

    def close(self) -> None:
        return None


def _report(item: str, description: str, pictures: tuple[int, int]) -> MetadataReport:
    """A work with one source description and two cover pictures, the
    first the current cover."""
    base = _automatic_no_change_inputs("description_preserved")[0]
    providers = tuple(
        replace(
            provider,
            candidates=tuple(
                _description_candidate("catalogue", "edition-1", "work-1", description)
                for _candidate in provider.candidates
            ),
        )
        for provider in base.providers
    )
    sources = (
        _source(pictures[0], _preview(pictures[0]), incumbent=True),
        _source(pictures[1], _preview(pictures[1]), embedded=True),
    )
    return MetadataReport.create(
        target=TargetFacts("primary", "ebooks", item, base.target.fields),
        file=replace(base.file, identity=f"{ITEMS.index(item) + 1:064x}"),
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=providers,
        cover_sources=sources,
    )


@dataclass
class _Volume:
    root: Path
    counts: Counter[str] = field(default_factory=Counter)
    reports: dict[str, MetadataReport] = field(default_factory=dict)
    # The preparation clock; the comparisons' own clock is the real one.
    now: int = 10

    @property
    def database(self) -> Path:
        return self.root / "reports.sqlite"

    def stage(self, pictures: tuple[int, ...]) -> None:
        artifacts = CoverArtifactStore(self.root / "artifacts")
        for index in pictures:
            source = _source(index, _preview(index))
            assert source.artifact is not None
            artifacts.stage(
                source.artifact, f"original-{index}".encode(), _preview(index)
            )

    def access(
        self, repository: SQLiteMetadataReportRepository
    ) -> ReviewerAccessOperations:
        access = ReviewerAccessOperations(
            repository.reviewer_access_store(),
            openrouter_factory=cast(
                "OpenRouterFactory",
                lambda _key, model: _Reviewer(model, self.counts),
            ),
        )
        return access

    def configure(self, repository: SQLiteMetadataReportRepository) -> None:
        access = self.access(repository)
        for task in ("description_rewrite", "cover_observation"):
            access.configure_openrouter(
                expected_revision=access.read().revision,
                api_key=KEY,
                model=MODEL,
                task=task,
            )
        access.test_taste_model(KEY, MODEL, "cover_taste_judge")
        access.configure_openrouter(
            expected_revision=access.read().revision,
            api_key=KEY,
            model=MODEL,
            task="cover_taste_judge",
        )

    def taste_version(self, repository: SQLiteMetadataReportRepository) -> None:
        from tests.integration.test_cover_taste_judge import _first_version

        _first_version(
            cast(Any, type("L", (), {"repository": repository})()), "Calm colour."
        )

    @contextmanager
    def composed(self, *, kept: bool) -> Iterator[None]:
        """Open the store and compose preparation over it; read every work
        and run the background lane until it has nothing to do."""
        repository = open_repository(self.database, cross_thread=True)
        recovery = composition.SQLiteProviderRecoveryStore.open(
            self.root / "provider-recovery.sqlite"
        )
        supervisor = composition.create_review_pipeline(
            _pipeline_configuration(),
            self.database,
            self.root / "catalogue.sqlite",
            self.root / "artifacts",
            self.access(repository),
            database_authority=repository.authority,
            provider_recovery=recovery,
            private_root=self.root / "private" if kept else None,
        )
        try:
            pipeline = self._pipeline(repository, supervisor)
            pipeline.request("primary", "ebooks")
            for _ in range(128):
                if not pipeline.run_next(1):
                    break
            else:
                pytest.fail("preparation did not settle")
            background = cast(Any, supervisor)._background_wake
            for step in range(64):
                if not background(NOW + step, lambda: None):
                    break
            yield
        finally:
            supervisor.stop()
            repository.close()

    def _pipeline(
        self,
        repository: SQLiteMetadataReportRepository,
        supervisor: ReviewPreparationSupervisor,
    ) -> ReviewPreparationPipeline:
        inner = cast(Any, supervisor)._pipeline

        def extract(bound, action, claim_next):
            report = self.reports[action.item_id]
            current = bound._connection.execute(
                "SELECT report_id FROM current_metadata_reports WHERE item_id=?",
                (action.item_id,),
            ).fetchone()
            bound.publish(
                report,
                lambda: True,
                None if current is None else current[0],
                after_publication=lambda live, published: (
                    live.complete_review_extraction_publication(
                        action, published.report_id, 10, 0, None, claim_next, None
                    )
                ),
            )
            return report.report_id, True

        def propose(bound, report_id):
            report = MetadataReport.from_json(bound.get(report_id))
            proposal = evaluate_report(report, derived_epoch=bound.derived_epoch())
            bound.publish_proposal(proposal)
            return proposal.proposal_set_id

        def admit(bound, proposal_set_id):
            proposal = ProposalSet.from_json(bound.get_proposal(proposal_set_id))
            value = json.loads(bound.admit_review_case(proposal))
            return value["status"], value.get("review_case_id")

        def project(bound, action):
            outcome = bound.persist_shadow_outcome(
                action.review_case_id or "", 10, staged_action=action
            )
            return "stale" if outcome == "stale" else "complete"

        return ReviewPreparationPipeline(
            repository_factory=inner._repository_factory,
            libraries=(("primary", "ebooks", "lib-1", PRODUCER),),
            discover=lambda *_: (
                1,
                "a" * 64,
                tuple(
                    CatalogueEntry(
                        "primary",
                        "ebooks",
                        "lib-1",
                        item,
                        1,
                        "Synthetic work",
                        (),
                        True,
                        False,
                        "singular-supported",
                        report.file.identity,
                        f"/{item}.epub",
                        "epub",
                        "books",
                    )
                    for item, report in self.reports.items()
                ),
            ),
            extract=extract,
            providers=lambda *_: (),
            propose=propose,
            admit=admit,
            project=project,
            before_projection=inner._before_projection,
            after_advance=inner._after_advance,
            clock=lambda: self.now,
            cover_comparison=inner._cover_comparison,
        )

    def regenerate(self) -> list[str]:
        """Run `regenerate-derived` as an upgrade leaves it: the ledger names
        another derived version."""
        assert (
            rewrite(
                self.database,
                f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}",
            )
            == 1
        )
        lines: list[str] = []

        def not_configured() -> Any:
            raise FileNotFoundError

        status = cli.render(
            regenerate_derived(
                SQLiteRegenerationStore(self.database, lambda: 1_700_000_000),
                retire_pending=False,
                configuration=not_configured,
            ),
            lines.append,
        )
        assert status == 0, lines
        return lines

    def kept_rows(self) -> list[tuple[object, ...]]:
        path = self.root / "private" / "reviewer-answers.sqlite"
        if not path.exists():
            return []
        with sqlite3.connect(path) as connection:
            return connection.execute(
                "SELECT task,key,payload_digest,stored_at_us FROM reviewer_answers "
                "ORDER BY task,key"
            ).fetchall()

    def taken(self) -> dict[str, int]:
        counts = {task: self.counts[task] for task in TASKS}
        self.counts.clear()
        return counts

    def published(self) -> dict[str, int]:
        """What preparation published from the reviewer's answers: description
        candidates, comparisons holding an observation, and taste verdicts."""
        with sqlite3.connect(self.database) as connection:
            return {
                "description_rewrite": connection.execute(
                    "SELECT count(*) FROM description_advice_candidates"
                ).fetchone()[0],
                "cover_observation": connection.execute(
                    "SELECT count(*) FROM cover_considerations "
                    "WHERE json_extract(document,'$.observation_document') "
                    "IS NOT NULL"
                ).fetchone()[0],
                "cover_taste_judge": connection.execute(
                    "SELECT count(*) FROM cover_taste_verdicts"
                ).fetchone()[0],
            }

    def counted(self) -> dict[str, int]:
        """The live requests since the last regeneration, by task, as the
        upgrade notice reads them (#2155)."""
        with sqlite3.connect(self.database) as connection:
            return dict.fromkeys(TASKS, 0) | dict(
                connection.execute("SELECT task,requests FROM reviewer_requests")
            )

    def daily(self) -> list[tuple[object, ...]]:
        with sqlite3.connect(self.database) as connection:
            return connection.execute(
                "SELECT task,requests,stopped FROM reviewer_task_requests "
                "ORDER BY task,day"
            ).fetchall()


@pytest.fixture
def volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Volume:
    return prepared_volume(tmp_path, monkeypatch, _Volume)


def prepared_volume[V: _Volume](
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: type[V]
) -> V:
    """Two works and a configured reviewer, before the first read, in a
    volume of ``kind``."""
    # The seeded profile version is an owner edit without a build's history,
    # which the version check (tested in `test_cover_taste_persistence`)
    # refuses at reopen; only the judge's answers are under test here. A
    # "build" seed is not an option: the table's CHECK ties a NULL build_id to
    # source 'edit', and a real build row needs seeded owner cover choices,
    # which would change what this harness counts. Whether production admits
    # the profile is out of scope here; the version tests own that check.
    monkeypatch.setattr(schema, "validate_cover_taste_versions", lambda _c: None)
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "private").mkdir(mode=0o700)
    value = kind(root)
    value.reports = {
        "item-1": _report("item-1", "A first synthetic description.", (1, 2)),
        "item-2": _report("item-2", "A second synthetic description.", (3, 4)),
    }
    value.stage((1, 2, 3, 4))
    repository = open_repository(value.database, cross_thread=True)
    try:
        value.configure(repository)
        value.taste_version(repository)
        repository._connection.commit()
    finally:
        repository.close()
    value.counts.clear()
    return value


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
    assert len(rows) == (6 if kept else 0)
    assert volume.published() == first
    assert volume.counted() == first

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
        # A kept taste answer is not a paid request: the day's count is the
        # first read's.
        assert volume.daily() == daily
    else:
        assert again == first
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
        assert volume.daily() == [("cover_taste_judge", 3, None)]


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
