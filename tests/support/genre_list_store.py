"""A small library whose works offer and hold genre names, each finished
preparing with its current case, for the genre list tests (#1347)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.domain.genre_list import genre_name_digest, genre_name_key
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    human_review_destinations,
    reads_held_genres,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    FileFacts,
    LocalClaim,
    MetadataReport,
)
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
from tests.support import genre_reports
from tests.support.review_cases import _report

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


def local_genre_report(index: int, names: tuple[str, ...]) -> MetadataReport:
    """Work `item-<index>` with no source and nothing to ask, whose own file
    names `names` as genres: a work a newly mapped name can make worth asking
    about."""
    base = _report(
        actionable=False,
        item=f"item-{index}",
        content_digest=f"{index % 10}",
        file_identity=f"{(index + 5) % 10}",
    )
    return MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=tuple(
            LocalClaim.create(
                kind=ClaimKind.GENRE,
                observed=name,
                canonical=name,
                excerpt=name,
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                basis="package_metadata",
            )
            for name in names
        ),
        local_reasons=base.local_reasons,
        providers=(),
    )


def genre_store(
    root: Path,
    works: tuple[tuple[tuple[str, ...], tuple[str, ...] | None], ...],
    extra: tuple[MetadataReport, ...] = (),
    *,
    cross_thread: bool = False,
    evaluate: Callable[[MetadataReport], ProposalSet] = evaluate_report,
) -> tuple[SQLiteMetadataReportRepository, list[tuple[MetadataReport, str | None]]]:
    """A store whose works each finished preparing: with their current case,
    or, where nothing was worth asking, with none (its case id is None).
    ``evaluate`` makes each work's set, the default one unless a test needs
    another, such as one a Book matching level fills."""
    root.mkdir(mode=0o700)
    repository = open_repository(
        root / "application.sqlite3", cross_thread=cross_thread
    )
    published = []
    reports = (
        *(
            genre_work_report(index, offered, held)
            for index, (offered, held) in enumerate(works)
        ),
        *extra,
    )
    for report in reports:
        repository.publish(report, lambda: True)
        proposal = evaluate(report)
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        published.append((report, case_id, proposal.proposal_set_id))
    connection = repository._connection
    connection.execute(
        "INSERT INTO review_preparation_scans(scan_id,connection_name,library_name,"
        "library_id,producer_fingerprint,state,requested_at,updated_at,"
        "catalogue_generation,catalogue_fingerprint,qualification_epoch,total) "
        "VALUES(?,'primary',?,'library-id',?,'completed',0,0,1,?,0,?)",
        (SCAN, LIBRARY, "c" * 64, "d" * 64, len(reports)),
    )
    for index, (report, case_id, proposal_id) in enumerate(published):
        connection.execute(
            "INSERT INTO review_preparation_work(work_id,scan_id,ordinal,"
            "connection_name,library_name,library_id,item_id,file_identity,"
            "source_revision,source_fingerprint,producer_fingerprint,"
            "catalogue_generation,catalogue_fingerprint,stage,state,report_id,"
            "proposal_set_id,review_case_id,outcome,updated_at) "
            "VALUES(?,?,?,'primary',?,'library-id',?,?,1,?,?,1,?,'complete',"
            "'complete',?,?,?,?,1)",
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
                "no_case" if case_id is None else "case",
            ),
        )
    connection.commit()
    return repository, [(report, case_id) for report, case_id, _ in published]


def prepare_again(
    repository: SQLiteMetadataReportRepository,
    items: tuple[str, ...],
    resolved: ResolvedMetadataPolicy | None = None,
) -> list[str]:
    """Finish preparing each work's current report again under its library's
    current genre list, and the `resolved` policy when one was saved, as the
    preparation scan does after a change restarts it: its new case is current
    and its work complete. Returns the new case ids."""
    _, reader = repository.current_genre_list(LIBRARY)
    cases = []
    for item in items:
        (report_id,) = repository._connection.execute(
            "SELECT report_id FROM current_review_packages WHERE item_id=?", (item,)
        ).fetchone()
        report = MetadataReport.from_json(repository.get(report_id))
        proposal = (
            evaluate_report(report, genre_list=reader)
            if resolved is None
            else evaluate_report(
                report,
                resolved.resolved_id,
                human_review_destinations(resolved),
                genre_list=reader,
                reads_held_genres=reads_held_genres(resolved),
            )
        )
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        with repository._connection:
            repository._connection.execute(
                "UPDATE review_preparation_work SET stage='complete',"
                "state='complete',outcome=?,review_case_id=?,proposal_set_id=? "
                "WHERE connection_name='primary' AND library_name=? AND item_id=?",
                (
                    "no_case" if case_id is None else "case",
                    case_id,
                    proposal.proposal_set_id,
                    LIBRARY,
                    item,
                ),
            )
        cases.append(case_id)
    return cases


def save_genres_policy(
    repository: SQLiteMetadataReportRepository,
    option: str,
    destination: str = "automatic",
    library: str = LIBRARY,
) -> ResolvedMetadataPolicy:
    """Save a policy whose genres take `option` and go to `destination`, every
    other field asking, as the owner's Policy save does, which prepares every
    work again (#1347 S8). Returns the library's resolution."""
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    } | {"genres": destination}
    profile = MetadataPolicyProfile.create(
        f"Genres {option} {destination}",
        dict(DEFAULT_OPTIONS) | {"genres": option},
        destinations,
    )
    resolved = resolve_policy(profile, library)
    active, generation = repository._connection.execute(
        "SELECT active_policy_id,generation FROM metadata_policy_state"
    ).fetchone()
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        active,
        ((library, resolved.resolved_id, resolved.canonical_json),),
        generation + 1,
        expected_active_generation=generation,
    )
    return resolved
