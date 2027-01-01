"""A volume of two synthetic works read through the real composed
preparation, with one counting OpenRouter fake answering every reviewer
task. Shared by the reviewer answer reuse and reviewer change tests."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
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
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterFailure,
    OpenRouterReviewerError,
    QuestionCharge,
)
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetFacts,
)
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.cover_producers import _preview, _source
from tests.support.cover_reviewer_results import _observer_result
from tests.support.cover_taste import _answer as _taste_answer
from tests.support.cover_taste import _first_version
from tests.support.description_advice import _description_candidate
from tests.support.ledger_partition import rewrite
from tests.support.preparation_pipeline import _pipeline_configuration
from tests.support.question_charges import charged

MODEL = "synthetic/reviewer"
KEY = "synthetic-openrouter-key-0000"
PRODUCER = "f" * 64
# Far enough past the epoch that the taste profile has settled.
NOW = 30 * 86_400
ITEMS = ("item-1", "item-2")
TASKS = ("description_rewrite", "cover_observation", "cover_taste_judge")


@dataclass
class _Reviewer:
    """One OpenRouter client for all three tasks, counting each request;
    each question is sent before it is answered. While ``refusal`` holds a
    code, the service refuses every question with it, as an account out of
    credit does (#2279)."""

    model: str
    counts: Counter[str]
    description: dict[str, str] = field(default_factory=dict)
    refusal: list[OpenRouterFailure | None] = field(default_factory=lambda: [None])
    # The pictures each cover question held, in order asked.
    pictures: list[int] = field(default_factory=list)
    # Each task's worst case and reported cost, in nanodollars, when its
    # questions are priced (ADR-0120); unpriced otherwise.
    prices: dict[str, int] | None = None
    # Called with the task once its question is sent, before it is answered.
    before_answer: Callable[[str], None] = lambda _task: None

    def _asked[Answer](
        self,
        task: str,
        charge: QuestionCharge,
        sent: Callable[[], object] | None,
        answer: Callable[[], Answer],
    ) -> Answer:
        """One question, sent once its charge opened."""

        def ask() -> Answer:
            # A refused question was still sent (#2189).
            if sent is not None:
                sent()
            self.counts[task] += 1
            self.before_answer(task)
            if self.refusal[0] is not None:
                raise OpenRouterReviewerError(self.refusal[0])
            return answer()

        if self.prices is None:
            return charged(charge, ask)
        return charged(
            charge, ask, worst_case=self.prices[task], cost=self.prices[task]
        )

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
        self,
        _profile: bytes,
        instruction: bytes,
        packet: bytes,
        schema: bytes,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str:
        request = ContainedReviewRequest(
            instruction.decode(), packet.decode(), schema.decode()
        )
        answer = canonical_json(
            {
                "request_sha256": request.digest,
                "result": {
                    "description": "A rewritten synthetic description.",
                    "disposition": "ready",
                },
            }
        )
        return self._asked("description_rewrite", charge, sent, lambda: answer)

    def run(
        self,
        *args: Any,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str:
        self.pictures.append(len(args[4]))
        return self._asked(
            "cover_observation", charge, sent, lambda: _observer_result(*args)
        )

    def run_taste_judge(
        self,
        _profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> TasteJudgeReply:
        return self._asked(
            "cover_taste_judge",
            charge,
            sent,
            lambda: TasteJudgeReply(_taste_answer(request), True),
        )

    def close(self) -> None:
        return None


def _report(item: str, description: str, pictures: tuple[int, ...]) -> MetadataReport:
    """A work with one source description and its cover pictures: the
    current cover, an embedded one, and any more from a provider."""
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
        *(_source(index, _preview(index)) for index in pictures[2:]),
    )
    return MetadataReport.create(
        target=TargetFacts("primary", "ebooks", item, base.target.fields),
        file=replace(base.file, identity=f"{ITEMS.index(item) + 1:064x}"),
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=providers,
        cover_sources=tuple(sorted(sources, key=lambda value: value.source_id)),
    )


@dataclass
class _Volume:
    root: Path
    counts: Counter[str] = field(default_factory=Counter)
    reports: dict[str, MetadataReport] = field(default_factory=dict)
    # The preparation clock; the comparisons' own clock is the real one.
    now: int = 10
    # The code the reviewer's service refuses every question with, if any.
    refusal: list[OpenRouterFailure | None] = field(default_factory=lambda: [None])
    # The pictures each cover question held (#2277).
    pictures: list[int] = field(default_factory=list)
    # Reviewer access's daily limits on covers and descriptions (#2773).
    cover_daily_requests: int = 5_000
    description_daily_requests: int = 5_000
    # Each task's price, as the reviewer's `prices` (ADR-0120).
    prices: dict[str, int] | None = None
    # What the reviewer does between a question and its answer (#3016).
    before_answer: Callable[[str], None] = lambda _task: None
    # The questions asked while the last composition's preparation read,
    # before any background wake.
    reading: int = 0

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
                lambda _key, model: _Reviewer(
                    model,
                    self.counts,
                    refusal=self.refusal,
                    pictures=self.pictures,
                    prices=self.prices,
                    before_answer=self.before_answer,
                ),
            ),
            clock=lambda: self.now,
            cover_daily_requests=self.cover_daily_requests,
            description_daily_requests=self.description_daily_requests,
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
        _first_version(
            cast(Any, type("L", (), {"repository": repository})()), "Calm colour."
        )

    @contextmanager
    def composed(
        self, *, kept: bool, steps: int | None = None, workers: int = 1
    ) -> Iterator[None]:
        """Open the store and compose preparation over it; read every work
        and run the background lane until it has nothing to do. With
        ``steps``, stop after that many preparation steps, as a process
        stopped in the middle of a read, with no background wake. What the
        reviewer was asked while preparation read is kept in ``reading``.
        With more ``workers``, that many threads prepare at once after the
        library was read, as the supervisor's lanes do."""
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
            admission=repository.operation_admission,
        )
        try:
            pipeline = self._pipeline(repository, supervisor)
            pipeline.request("primary", "ebooks")
            if workers > 1:
                assert pipeline.run_next(1)
                with ThreadPoolExecutor(workers) as pool:
                    lanes = [
                        pool.submit(
                            lambda: all(iter(lambda: pipeline.run_next(1), False))
                        )
                        for _ in range(workers)
                    ]
                assert all(lane.result() for lane in lanes)
            for _ in range(128 if steps is None else steps):
                if not pipeline.run_next(1):
                    break
            else:
                if steps is None:
                    pytest.fail("preparation did not settle")
            self.reading = sum(self.counts.values())
            if steps is not None:
                yield
                return
            background = cast(Any, supervisor)._background_wake
            for step in range(64):
                if not background(NOW + step, lambda: None, False):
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
                "SELECT report_id FROM current_metadata_reports "
                "WHERE item_id=? AND file_identity=?",
                (action.item_id, report.file.identity),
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

    def daily(self, *, limits: bool = False) -> list[tuple[object, ...]]:
        """Each task's count per UTC day, in the ledger; with ``limits``, by
        day, with when each limited day first refused a request and when its
        descriptions were asked again (#2773)."""
        columns = (
            "task,day,requests,reached_at,resumed_at"
            if limits
            else "task,requests,stopped"
        )
        with sqlite3.connect(self.database) as connection:
            return connection.execute(
                f"SELECT {columns} FROM reviewer_task_requests ORDER BY task,day"
            ).fetchall()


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


# Under a monthly limit (ADR-0120): the operations over the volume's own
# database, a limit in whole dollars, and a question already paid for.
def _access(volume: _Volume, act: Callable[[ReviewerAccessOperations], Any]) -> Any:
    repository = open_repository(volume.database, cross_thread=True)
    try:
        return act(volume.access(repository))
    finally:
        repository.close()


def _limit(volume: _Volume, dollars: int | None) -> Any:
    view = _access(volume, lambda access: access.spending())
    return _access(
        volume, lambda access: access.set_monthly_limit(dollars, view.revision)
    )


def _spend(volume: _Volume, amount: int) -> None:
    """A question the month already paid for, settled at ``amount``."""
    repository = open_repository(volume.database, cross_thread=True)
    try:
        store = repository.reviewer_access_store()
        opened = store.open_question(
            "description_rewrite",
            "openrouter",
            "synthetic/other",
            store.read()[0].revision,
            volume.now,
            5_000,
            amount,
            early=True,
            exempt=True,
        )
        assert not isinstance(opened, str)
        store.settle_question(opened.charge_id, amount)
        repository._connection.commit()
    finally:
        repository.close()
