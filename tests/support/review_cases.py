"""Shared review-case report builder.

Seven test modules published the same synthetic report through this
builder by importing it from another module's tests. It lives here so a
cohort can build a review case without importing a sibling cohort.
`_at` moves a report to another library and item, and `_admit` publishes
one and admits its review case, for tests that read Library across several.
`_resolve_policies` settles every proposal's policy, and `_restamped` asks the
same evidence at another time.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace
from typing import TYPE_CHECKING

from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderObservation,
    ProviderStatus,
    TargetFacts,
    default_target_fields,
    provider_access_time,
)
from mechanical_librarian.domain.proposal_set import evaluate_report

if TYPE_CHECKING:
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        SQLiteMetadataReportRepository,
    )


def _report(
    title: str = "Title",
    content_digest: str = "a",
    file_identity: str = "b",
    *,
    actionable: bool = True,
    competing: bool = True,
    library: str = "ebooks",
    item: str = "item-1",
) -> MetadataReport:
    """One ebook report whose opening matter and a provider propose titles.

    The two sources disagree, so the title is a choice that asks. Without
    `competing`, the opening matter alone proposes one, which is a
    single-source choice the queue leaves out (#1310).
    """
    claims: tuple[LocalClaim, ...] = ()
    reasons = ("no_opening_claims",)
    if actionable:
        claims = (
            LocalClaim.create(
                kind=ClaimKind.TITLE,
                observed="Exact evaluator candidate",
                canonical="Exact evaluator candidate",
                excerpt="Exact evaluator candidate",
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                scope=ClaimScope.WORK,
            ),
        )
        reasons = ("opening_matter_title",)
    return MetadataReport.create(
        target=TargetFacts(
            "primary",
            library,
            item,
            default_target_fields(title),
        ),
        file=FileFacts(0, content_digest * 64, file_identity * 64),
        local_claims=claims,
        local_reasons=reasons,
        providers=(_competing_title_provider(),) if actionable and competing else (),
    )


def _competing_title_provider() -> ProviderObservation:
    candidate = "competing-edition"
    return ProviderObservation(
        "hardcover_primary",
        ProviderStatus.CANDIDATES,
        (),
        (
            ProviderCandidate(
                candidate,
                f"{candidate}-work",
                (
                    ProviderClaim.create(
                        provider="hardcover_primary",
                        candidate=candidate,
                        kind=ClaimKind.TITLE,
                        value="Competing provider title",
                        state=FieldState.VALID,
                        scope=ClaimScope.WORK,
                        applicability="not_applicable",
                        raw_order=0,
                    ),
                ),
                (),
            ),
        ),
        authority="hardcover",
    )


def record_terminal_work(
    connection: sqlite3.Connection, work_id: str, updated_at: int
) -> None:
    """End one enrolled work on the recorded terminal outcome, evidence and all.

    A completed work names the outcome it ended on, and a recorded one names
    the report its evidence is in, so a fixture that set only `state='complete'`
    describes a row the schema no longer has. Publishing one synthetic report
    beside the work is what makes the completion real (#966).
    """
    report = _report(title=f"Recorded {work_id[-8:]}", file_identity=work_id[-1])
    document = report.to_json()
    connection.execute(
        "INSERT OR IGNORE INTO metadata_reports(report_id,connection_name,library_name,"
        "item_id,file_identity,content_digest,schema_version,document_digest,document) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (
            report.report_id,
            report.target.connection,
            report.target.library,
            report.target.item,
            report.file.identity,
            report.file.content_digest,
            report.schema_version,
            hashlib.sha256(document.encode()).hexdigest(),
            document,
        ),
    )
    connection.execute(
        "UPDATE review_preparation_work SET stage='complete',state='complete',"
        "report_id=?,outcome='evidence_only',updated_at=? WHERE work_id=?",
        (report.report_id, updated_at, work_id),
    )


def _at(source: MetadataReport, library: str, item: str) -> MetadataReport:
    return MetadataReport.create(
        target=TargetFacts(
            source.target.connection, library, item, source.target.fields
        ),
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        cover_sources=source.cover_sources,
    )


def _admit(repository: SQLiteMetadataReportRepository, report: MetadataReport) -> None:
    repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    repository.admit_review_case(proposal)


def _resolve_policies(
    repository: SQLiteMetadataReportRepository, ask_library: str
) -> None:
    """Resolve every proposal's policy: one library asks, the rest automate."""
    connection = repository._connection
    destinations = (
        "title_layout",
        "contributor_names",
        "series",
        "description_fill",
        "isbn_form",
        "genres",
        "language_rendering",
        "subtitle",
    )
    for library, resolved in connection.execute(
        "SELECT DISTINCT mr.library_name,json_extract(p.document,'$.resolved_policy_id') "
        "FROM proposal_sets p JOIN metadata_reports mr USING(report_id)"
    ).fetchall():
        mode = "ask" if library == ask_library else "automatic"
        connection.execute(
            "INSERT INTO metadata_policy_resolutions"
            "(generation,library_name,resolved_policy_id,document) VALUES(1,?,?,?)",
            (
                library,
                resolved,
                json.dumps({"destinations": dict.fromkeys(destinations, mode)}),
            ),
        )
    connection.commit()


def _restamped(report: MetadataReport, accessed: int) -> MetadataReport:
    """The same evidence, asked live at another time: a new report id."""
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=tuple(
            replace(value, accessed_at=provider_access_time(accessed))
            for value in report.providers
        ),
        cover_sources=report.cover_sources,
        audio=report.audio,
        companion=report.companion,
        library_languages=report.library_languages,
    )
