"""A small library whose works offer and hold genre names, each finished
preparing with its current case, for the genre list tests (#1347)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.domain.genre_list import genre_name_digest, genre_name_key
from mechanical_librarian.domain.metadata_report import FileFacts, MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support import genre_reports

LIBRARY = "ebooks"
SCAN = "review_scan_" + "e" * 64


def name_token(name: str) -> str:
    """The token a name travels as."""
    return genre_name_digest(genre_name_key(name))


def genre_work_report(
    index: int, offered: tuple[str, ...], held: tuple[str, ...] | None
) -> MetadataReport:
    """Work `item-<index>` of the ebooks library: its sources offer `offered`
    as genres, and it holds `held`."""
    base = genre_reports.sourced_genre_report(
        ("catalogue", "open_library", offered, ()), current=held
    )
    return MetadataReport.create(
        target=replace(base.target, item=f"item-{index}"),
        file=FileFacts(0, f"{index + 1:064x}", f"{index + 5001:064x}"),
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
    )


def genre_store(
    root: Path, works: tuple[tuple[tuple[str, ...], tuple[str, ...] | None], ...]
) -> tuple[SQLiteMetadataReportRepository, list[tuple[MetadataReport, str]]]:
    """A store whose works each finished preparing with their current case."""
    root.mkdir(mode=0o700)
    repository = open_repository(root / "application.sqlite3")
    published = []
    for index, (offered, held) in enumerate(works):
        report = genre_work_report(index, offered, held)
        repository.publish(report, lambda: True)
        proposal = evaluate_report(report)
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        published.append((report, case_id))
    connection = repository._connection
    connection.execute(
        "INSERT INTO review_preparation_scans(scan_id,connection_name,library_name,"
        "library_id,producer_fingerprint,state,requested_at,updated_at,"
        "catalogue_generation,catalogue_fingerprint,qualification_epoch,total) "
        "VALUES(?,'primary',?,'library-id',?,'completed',0,0,1,?,0,?)",
        (SCAN, LIBRARY, "c" * 64, "d" * 64, len(works)),
    )
    for index, (report, case_id) in enumerate(published):
        proposal_id = connection.execute(
            "SELECT proposal_set_id FROM review_cases WHERE review_case_id=?",
            (case_id,),
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO review_preparation_work(work_id,scan_id,ordinal,"
            "connection_name,library_name,library_id,item_id,file_identity,"
            "source_revision,source_fingerprint,producer_fingerprint,"
            "catalogue_generation,catalogue_fingerprint,stage,state,report_id,"
            "proposal_set_id,review_case_id,outcome,updated_at) "
            "VALUES(?,?,?,'primary',?,'library-id',?,?,1,?,?,1,?,'complete',"
            "'complete',?,?,?,'case',1)",
            (
                f"review_work_{index:064x}",
                SCAN,
                index,
                LIBRARY,
                report.target.item,
                report.file.identity,
                report.file.content_digest,
                "c" * 64,
                "d" * 64,
                report.report_id,
                proposal_id,
                case_id,
            ),
        )
    connection.commit()
    return repository, published
