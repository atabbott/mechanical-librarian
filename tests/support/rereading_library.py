"""One synthetic ebook read again through the real preparation pipeline.

`reader` prepares one work under a policy with the given field modes, through
the real `ReviewPreparationPipeline` (publication receipt, proposal, admission
and projection seams), over the same store an `OwnerStore` decides and writes
through. `Reader.read` reads the work again, at its 90-day slot (ADR-0102) or
as any ordinary preparation that starts it afresh. Only the library and the
sources are fake: each read publishes the report the test hands it, as
extraction would after reading Audiobookshelf and asking the sources. Built
for the December automatic-decisions audit and kept for its proofs (#2357).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    RESEARCH_INTERVAL_SECONDS,
    mark_preparation_work_fresh,
    next_research_slot,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    ReviewPipelineRepository,
    ReviewPreparationPipeline,
)
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import ProposalSet
from mechanical_librarian.domain.review_case import ReviewAdmissionResult
from tests.support.owner_values import OwnerStore
from tests.support.prepared_library import current_proposal

PRODUCER = "f" * 64


def profile(
    name: str, options: dict[str, str] | None = None, **modes: str
) -> MetadataPolicyProfile:
    base = MetadataPolicyProfile.builtin()
    destinations = {
        key: "unsupported" if key == "explicit" else "ask"
        for key, _ in base.destinations
    }
    destinations.update(modes)
    return MetadataPolicyProfile.create(
        name, dict(base.options) | (options or {}), destinations
    )


@dataclass
class Reader:
    """One work, its store, and the pipeline that reads it."""

    store: OwnerStore
    report: MetadataReport
    now: int = 100
    researched: list[bool] = field(default_factory=list)
    # What happens to the store while the next reading runs.
    during: Callable[[SQLiteMetadataReportRepository], object] | None = None
    pipeline: ReviewPreparationPipeline = field(init=False)

    def __post_init__(self) -> None:
        database = self.store.root / "owner.sqlite"
        root = self.store.repository

        def entry() -> CatalogueEntry:
            target = self.report.target
            return CatalogueEntry(
                target.connection,
                target.library,
                "lib-1",
                target.item,
                1,
                "Synthetic work",
                ("Ada Author",),
                True,
                False,
                "singular-supported",
                self.report.file.identity,
                "/book.epub",
                "epub",
                "books",
            )

        def extract(
            repository: ReviewPipelineRepository,
            action: PipelineAction,
            claim_next: bool,
        ) -> tuple[str, bool]:
            self.researched.append(action.research)
            concrete = cast(SQLiteMetadataReportRepository, repository)
            if self.during is not None:
                during, self.during = self.during, None
                during(concrete)
            report = self.report
            target = report.target
            current = concrete.current_optional(
                target.connection, target.library, target.item, report.file.identity
            )
            concrete.publish(
                report,
                lambda: True,
                None
                if current is None
                else MetadataReport.from_json(current).report_id,
                # The publication receipt, with the disposition production
                # passes for an ebook (bootstrap/composition.py:1075-1101).
                after_publication=lambda bound, value: (
                    bound.complete_review_extraction_publication(
                        action,
                        value.report_id,
                        self.now,
                        0,
                        None,
                        claim_next,
                        None,
                        False,
                    )
                ),
            )
            return report.report_id, True

        def propose(repository: ReviewPipelineRepository, report_id: str) -> str:
            concrete = cast(SQLiteMetadataReportRepository, repository)
            proposal = current_proposal(
                concrete, MetadataReport.from_json(concrete.get(report_id))
            )
            concrete.publish_proposal(proposal)
            return proposal.proposal_set_id

        def admit(
            repository: ReviewPipelineRepository, proposal_set_id: str
        ) -> tuple[str, str | None]:
            concrete = cast(SQLiteMetadataReportRepository, repository)
            proposal = ProposalSet.from_json(concrete.get_proposal(proposal_set_id))
            result = ReviewAdmissionResult.from_json(
                concrete.admit_review_case(proposal)
            )
            return result.status, result.review_case_id

        def project(repository: ReviewPipelineRepository, action: Any) -> str:
            concrete = cast(SQLiteMetadataReportRepository, repository)
            concrete.reconcile_case_level(action.review_case_id, self.now)
            outcome = concrete.persist_shadow_outcome(
                action.review_case_id, self.now, staged_action=action
            )
            return "stale" if outcome == "stale" else "complete"

        target = self.report.target
        self.pipeline = ReviewPreparationPipeline(
            repository_factory=lambda: open_repository(
                database, authority=root.authority
            ),
            libraries=((target.connection, target.library, "lib-1", PRODUCER),),
            discover=lambda *_: (1, "a" * 64, (entry(),)),
            extract=extract,
            providers=lambda *_: (),
            propose=propose,
            admit=admit,
            project=project,
            before_projection=lambda *_: None,
            clock=lambda: self.now,
        )

    # -- reading -----------------------------------------------------------
    def drain(self) -> int:
        target = self.report.target
        self.pipeline.request(target.connection, target.library)
        steps = 0
        while self.pipeline.run_next(1):
            steps += 1
            assert steps < 40
        return steps

    def read(self, report: MetadataReport, *, scheduled: bool) -> None:
        """Read the work again: at its 90-day slot (ADR-0102), or as any
        ordinary preparation that starts the work afresh does."""
        connection = self.store.repository._connection
        target = self.report.target
        work_id = connection.execute(
            "SELECT work_id FROM review_preparation_work"
        ).fetchone()[0]
        at = next_research_slot(work_id, self.now + RESEARCH_INTERVAL_SECONDS)
        if scheduled:
            connection.execute(
                "UPDATE review_preparation_work SET research_not_before=?", (at,)
            )
        else:
            mark_preparation_work_fresh(
                connection, target.connection, target.library, target.item
            )
        connection.commit()
        self.report = report
        self.now = at
        before = len(self.researched)
        self.drain()
        assert self.researched[before:] == [scheduled], self.researched

    # -- reading the store -------------------------------------------------
    def case_id(self) -> str:
        return self.store.repository._connection.execute(
            "SELECT review_case_id FROM current_review_case_lineages"
        ).fetchone()[0]

    def load(self):
        return self.store.load(self.case_id())

    def offered(self, destination: str) -> list[object]:
        case = self.load()
        proposal = next(v for v in case.proposals if v["destination"] == destination)
        return [a["value"]["value"] for a in proposal["result"]["alternatives"]]

    def automatic(self, destination: str) -> list[AutomaticDecision]:
        return [
            AutomaticDecision.from_json(row[0])
            for row in self.store.repository._connection.execute(
                "SELECT document FROM automatic_decisions WHERE destination=? "
                "AND review_case_id=? ORDER BY rowid",
                (destination, self.case_id()),
            )
        ]

    def queued(self, destination: str) -> AutomaticDecision | None:
        """The automatic decision the scheduler would write next."""
        pending = {
            json.loads(document)["decision_id"]
            for document in self.store.repository.pending_field_effect_decision_documents(
                100
            )
        }
        waiting = [
            value
            for value in self.automatic(destination)
            if value.decision_id in pending
        ]
        return waiting[-1] if waiting else None

    def carry_outcomes(self) -> list[tuple[str, str]]:
        return self.store.repository._connection.execute(
            "SELECT destination,outcome FROM carry_outcomes ORDER BY checked_at"
        ).fetchall()


def reader(
    tmp_path: Path,
    report: MetadataReport,
    *,
    posture: str = "automatic",
    options: dict[str, str] | None = None,
    **modes: str,
) -> Reader:
    """Prepare `report` once under a policy with these field modes."""
    store = OwnerStore(tmp_path, None)
    repository = store.repository
    repository.enter_shadow_preview(1, ())
    first = profile("Audit policy", options, **modes)
    resolved = resolve_policy(first, report.target.library)
    repository.create_metadata_policy_draft(first.canonical_json)
    repository.activate_metadata_policy(
        first.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
        2,
        expected_active_generation=1,
    )
    store.resolved = resolved
    if posture == "automatic":
        repository.activate_qualified_automatic(3)
    value = Reader(store, report)
    value.drain()
    # A book with nothing left to decide has no case to load.
    if repository._connection.execute(
        "SELECT 1 FROM current_review_case_lineages WHERE review_case_id IS NOT NULL"
    ).fetchone():
        value.load()
    return value
