"""A repository whose owner-triggered run has discovered each library."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from tests.support.preparation_pipeline import PRODUCER, entry


def _discovered_run(
    path: Path, libraries: tuple[tuple[str, str, int], ...]
) -> SQLiteMetadataReportRepository:
    """A repository whose owner-triggered run has discovered each library."""

    repository = open_repository(path)
    for index, (library, library_id, _works) in enumerate(libraries):
        repository.request_review_scan(
            "primary",
            library,
            library_id,
            PRODUCER,
            10 + index,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
    for index, (library, library_id, works) in enumerate(libraries):
        discovery = repository.claim_review_pipeline_action(20 + index * 2)
        assert discovery is not None and discovery.library == library
        repository.complete_review_discovery(
            discovery,
            1,
            f"{index + 1:064x}",
            tuple(
                replace(
                    entry(f"{library}-{item:05d}", f"{index:032x}{item:032x}"),
                    library=library,
                    library_id=library_id,
                )
                for item in range(works)
            ),
            21 + index * 2,
        )
    return repository
