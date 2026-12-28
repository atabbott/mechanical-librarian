"""A qualified cover pipeline and its synthetic cover reviewer, shared by the
cover, description-advice and Kindle admission tests (#2470: builders live in
`tests/support`, never in a test module)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_repository,
)
from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterAccountStatus
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.review_pipeline import (
    ReviewPreparationPipeline,
)
from mechanical_librarian.application.review_web import MetadataReport
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from mechanical_librarian.bootstrap import composition
from tests.support.preparation_pipeline import _pipeline_configuration
from tests.support.question_charges import charged

# The OpenRouter vision model a synthetic cover reviewer runs on, and the key
# its selection is saved with.
_COVER_REVIEWER_MODEL = "synthetic/cover-reviewer"
_COVER_REVIEWER_KEY = "synthetic-openrouter-key-0000"


class _CoverOpenRouter:
    """An OpenRouter client that reports a vision model and answers each cover
    request with ``runner``."""

    def __init__(self, model: str, runner) -> None:
        self._model = model
        self._runner = runner

    def probe(self) -> OpenRouterAccountStatus:
        return OpenRouterAccountStatus(
            tier="paid",
            model=self._model,
            input_modalities=("text", "image"),
            output_modalities=("text",),
            structured_outputs=True,
            observed_at=1,
        )

    def run(
        self, profile, instruction, packet, schema, images, *, charge, sent=None
    ) -> str:
        def ask() -> str:
            if sent is not None:
                sent()
            return self._runner(profile, instruction, packet, schema, images)

        return charged(charge, ask)

    def close(self) -> None:
        return None


def _measured_record(monkeypatch: pytest.MonkeyPatch) -> None:
    from mechanical_librarian.domain import cover_qualification_policy
    from tests.support.audiobook_covers import SYNTHETIC_MEASURED_RECORD

    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )


def _test_reviewer_access(
    repository, runner=None, model: str = _COVER_REVIEWER_MODEL
) -> ReviewerAccessOperations:
    """The composed reviewer access, or, given ``runner``, one with OpenRouter
    selected for cover review whose requests ``runner`` answers."""
    if runner is None:
        review = _pipeline_configuration().review
        assert review is not None
        return composition._compose_reviewer_access(repository, review)
    access = ReviewerAccessOperations(
        repository.reviewer_access_store(),
        openrouter_factory=lambda _key, selected: cast(
            Any, _CoverOpenRouter(selected, runner)
        ),
    )
    view = access.read()
    if view.mapping is None or view.mapping.model != model:
        access.configure_openrouter(
            expected_revision=view.revision,
            api_key=_COVER_REVIEWER_KEY,
            model=model,
        )
    return access


def _run_qualified_cover_pipeline(
    repository,
    root: Path,
    report: MetadataReport,
    proposal,
    supervisor,
    *,
    repository_factory=None,
    cover_policy_reference: str | None = None,
    first_boot: bool = False,
    clock: Callable[[], int] = lambda: 10,
) -> ReviewPreparationPipeline:
    database = root / "reports.sqlite"

    def extract(bound, action, claim_next):
        bound.publish(
            report,
            lambda: True,
            after_publication=lambda current, published: (
                current.complete_review_extraction_publication(
                    action,
                    published.report_id,
                    10,
                    0,
                    None,
                    claim_next,
                    None,
                )
            ),
        )
        return report.report_id, True

    def project(bound, action):
        outcome = bound.persist_shadow_outcome(
            action.review_case_id or "",
            10,
            staged_action=action,
        )
        return "stale" if outcome == "stale" else "complete"

    pipeline = ReviewPreparationPipeline(
        repository_factory=repository_factory
        or (lambda: open_repository(database, authority=repository.authority)),
        libraries=(("primary", "ebooks", "lib-1", "f" * 64),),
        discover=lambda *_: (
            1,
            report.file.content_digest,
            (
                CatalogueEntry(
                    "primary",
                    "ebooks",
                    "lib-1",
                    "item-1",
                    1,
                    "Synthetic cover",
                    (),
                    True,
                    False,
                    "singular-supported",
                    report.file.identity,
                    "/item-1.epub",
                    "epub",
                    "books",
                ),
            ),
        ),
        extract=extract,
        providers=lambda *_: (),
        propose=lambda bound, _: (
            bound.publish_proposal(proposal),
            proposal.proposal_set_id,
        )[1],
        admit=lambda bound, _: (
            lambda value: (value["status"], value.get("review_case_id"))
        )(json.loads(bound.admit_review_case(proposal))),
        project=project,
        before_projection=supervisor._pipeline._before_projection,
        after_advance=supervisor._pipeline._after_advance,
        clock=clock,
        cover_policy_reference=cover_policy_reference,
        first_boot=first_boot,
    )
    pipeline.request("primary", "ebooks")
    return pipeline
