"""A first scan that stops part way, and the scan that takes over."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    request_matching_check,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    pipeline_scan_id,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.preparation_pipeline import PRODUCER, entry
from tests.support.review_cases import _report

SCAN_A = pipeline_scan_id("primary", "ebooks", first_boot=True)


PRODUCERS = (("primary", "ebooks", "lib-1", PRODUCER),)


@dataclass
class _Library:
    path: Path
    repository: SQLiteMetadataReportRepository
    report: MetadataReport
    case_id: str

    def reopen(self) -> None:
        self.repository.close()
        self.repository = open_repository(self.path, create=False)


def _ebook(item_id: str, file_identity: str) -> CatalogueEntry:
    return replace(entry(item_id, file_identity), library="ebooks")


def _entries(report: MetadataReport) -> tuple[CatalogueEntry, ...]:
    """The two unchanged items every discovery of the library lists."""
    return (
        _ebook(report.target.item, report.file.identity),
        _ebook("item-2", "2" * 64),
    )


def _claim(library: _Library, at: int) -> PipelineAction:
    action = library.repository.claim_review_pipeline_action(at)
    assert action is not None
    return action


def _closed_first_boot_library(path: Path, item_2_code: str = "failed") -> _Library:
    """First-boot scan A prepares item-1 and gives up on item-2.

    item-2 fails at extraction with ``item_2_code``, a permanent failure, so
    it stays listed as could not finish while A completes and its
    INITIAL_SETUP run finishes (#2198). A ``stale`` failure first rediscovers
    the library up to three times, and A then closes
    ``completed_with_failures``.
    """
    repository = open_repository(path)
    report = _report()
    repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
    library = _Library(path, repository, report, case_id)
    repository.request_review_scan(
        "primary", "ebooks", "lib-1", PRODUCER, 10, first_boot=True
    )
    discovery = _claim(library, 11)
    assert discovery.scan_id == SCAN_A
    repository.complete_review_discovery(discovery, 1, "a" * 64, _entries(report), 12)
    for at, output in (
        (13, report.report_id),
        (15, None),
        (17, proposal.proposal_set_id),
        (19, case_id),
        (21, None),
    ):
        action = _claim(library, at)
        assert action.item_id == "item-1"
        repository.advance_review_pipeline_action(action, output, at + 1)
    for at in range(23, 43):
        claimed = repository.claim_review_pipeline_action(at)
        if claimed is None:
            if _scan_states(library)[SCAN_A] != "queued":
                break
        elif claimed.stage == "discovery":
            repository.complete_review_discovery(
                claimed, 1, "a" * 64, _entries(report), at
            )
        else:
            assert (claimed.item_id, claimed.stage) == ("item-2", "extraction")
            repository.fail_review_pipeline_action(claimed, item_2_code, False, at)
    assert _scan_states(library) == {
        SCAN_A: "completed_with_failures" if item_2_code == "stale" else "completed"
    }
    return library


def _scan_states(library: _Library) -> dict[str, str]:
    return dict(
        library.repository._connection.execute(
            "SELECT scan_id,state FROM review_preparation_scans"
        ).fetchall()
    )


def _change_matching(library: _Library, at: int) -> None:
    connection = library.repository._connection
    connection.execute("BEGIN IMMEDIATE")
    request_matching_check(connection, "title_and_creator", updated_at=at)
    connection.execute("COMMIT")
