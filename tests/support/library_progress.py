"""Three libraries part way through their first preparation."""

from __future__ import annotations

from pathlib import Path

from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from tests.support.proposal_evidence import _claim as _proposal_claim
from tests.support.proposal_evidence import _fields as _proposal_fields
from tests.support.proposal_evidence import _provider as _proposal_provider
from tests.support.proposal_evidence import _report as _proposal_report
from tests.support.proposal_evidence import (
    bibliographic_report as _bibliographic_report,
)
from tests.support.proposal_evidence import (
    bibliographic_source as _bibliographic_source,
)
from tests.support.review_cases import _admit, _at, _report


def _narrator_conflict() -> MetadataReport:
    """An EPUB's conflicting narrators: excluded from attention (`review_sql`)."""
    return _proposal_report(
        title="Narrator conflict",
        fields=_proposal_fields(
            narrators=TargetField(TargetDestination.NARRATORS, TargetFieldState.MISSING)
        ),
        providers=tuple(
            _proposal_provider(
                provider,
                edition,
                (
                    _proposal_claim(
                        provider,
                        edition,
                        ClaimKind.CONTRIBUTOR,
                        narrator,
                        scope=ClaimScope.EDITION,
                        role="narrator",
                    ),
                ),
            )
            for provider, edition, narrator in (
                ("catalogue-a", "edition-a", "Nora Narrator"),
                ("catalogue-b", "edition-b", "Pia Narrator"),
            )
        ),
    )


def _three_libraries(root: Path) -> SQLiteMetadataReportRepository:
    """The Library-counts fixture (#1284), plus a second library of cases.

    `ebooks` holds a work needing attention and one no provider matched,
    `fiction` a book whose preparation stopped before its report, and `shelf`
    an EPUB whose only conflict is its narrators, which needs no attention,
    beside a work whose series does.
    """
    repository = open_repository(root / "review.sqlite")
    for report in (
        _at(_report("Needle attention work", actionable=True), "ebooks", "attention"),
        _at(_report("Settled work", "c", "d", actionable=False), "ebooks", "settled"),
        _at(_narrator_conflict(), "shelf", "narrator-conflict"),
        _at(
            _bibliographic_report(
                current_title="Mistborn Secret History",
                providers=(
                    _bibliographic_source(
                        "catalogue", "edition-1", titles=(), series="Mistborn"
                    ),
                ),
            ),
            "shelf",
            "series-attention",
        ),
    ):
        _admit(repository, report)
    catalogue = open_catalogue(root / "catalogue.sqlite", create=True)
    entry = CatalogueEntry(
        "primary",
        "fiction",
        "lib-1",
        "terminal-item",
        1,
        "Stopped terminal title",
        ("Terminal Writer",),
        True,
        False,
        "singular-supported",
        "1" * 64,
        "/synthetic.epub",
        "epub",
        "/media",
    )
    catalogue.acquire_refresh()
    generation = catalogue.publish("a" * 64, (entry,))
    repository.bind_library_catalogue(root / "catalogue.sqlite", "a" * 64)
    repository.request_review_scan("primary", "fiction", "lib-1", "f" * 64, 10)
    discovery = repository.claim_review_pipeline_action(11)
    assert discovery is not None
    repository.complete_review_discovery(discovery, generation, "a" * 64, (entry,), 12)
    action = repository.claim_review_pipeline_action(13)
    assert action is not None
    repository.fail_review_pipeline_action(
        action, "unreadable_media", False, 14, "track_1"
    )
    return repository
