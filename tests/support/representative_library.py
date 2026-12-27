"""A store shaped like a large library, and the query plans over it."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.persistence.schema import (
    _create_schema,
    _name_form_digest,
    _name_form_key,
    _pin_fingerprint,
    _review_media_health,
    _review_value_flags,
    build_partition,
)
from mechanical_librarian.application.cover_consideration import (
    SCHEMA_VERSION as COVER_CONSIDERATION_SCHEMA,
)
from mechanical_librarian.domain.automatic_decision import (
    F20_QUALIFICATION_CANDIDATE_SHA256,
    AutomaticDecision,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import (
    FileFacts,
    MetadataReport,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase, ReviewTransition
from tests.support.plain_indexes import row_digests, update_in_place
from tests.support.review_cases import _report

_WORKS = 2_000


def _representative_human_decision_count(works: int) -> int:
    return max(1, min(10, works // 8))


# An earlier build's plain indexes: none of this build's, and one of its own
# (#2149).
_EARLIER_BUILD_INDEX = (
    "CREATE INDEX earlier_build ON review_cases(proposal_set_id,report_id) "
    "WHERE report_id IS NOT NULL"
)


# Four forms of each synthetic person's name (#1522): as given, cased, in
# name order and spaced. Each four works in a row hold the four forms of one
# author and of one narrator, so the Names reads group every person.
_NAME_FORMS = (
    "Given{0} Family{0}",
    "GIVEN{0} FAMILY{0}",
    "Family{0}, Given{0}",
    "Given{0}  Family{0}",
)


def _person(number: int) -> str:
    """A synthetic name part of letters only, so a comma inverts it."""
    return "".join(chr(97 + number // 26**place % 26) for place in range(3))


def _named_fields(title: str, index: int) -> tuple[TargetField, ...]:
    """A work's fields holding two authors and a narrator, in varied forms."""
    held = {
        TargetDestination.AUTHORS: (
            _NAME_FORMS[index % 4].format(_person(index // 4)),
            f"Second Writer {_person(index % 97)}",
        ),
        TargetDestination.NARRATORS: (
            _NAME_FORMS[(index + 1) % 4].format(_person(index // 4 + 9_000)),
        ),
    }
    return tuple(
        TargetField(field.destination, TargetFieldState.VALUE, held[field.destination])
        if field.destination in held
        else field
        for field in default_target_fields(title)
    )


def _genre_fields(
    fields: tuple[TargetField, ...], index: int
) -> tuple[TargetField, ...]:
    """A work's fields holding two genres: one most works share, and one of
    fifty only every fiftieth work holds (#1347)."""
    return tuple(
        TargetField(
            field.destination,
            TargetFieldState.VALUE,
            ("Horror", f"Shelf {index % 50:02d}"),
        )
        if field.destination is TargetDestination.GENRES
        else field
        for field in fields
    )


def _representative_database(
    path: Path,
    works: int = _WORKS,
    *,
    updated_in_place: bool = False,
    names: bool = False,
    genres: bool = False,
) -> sqlite3.Connection:
    """A store of `works` works. `updated_in_place` builds it under an
    earlier build's plain indexes, then updates them to this build's in place
    as `regenerate-derived` does, changing no row (#2149). With `names` each
    work holds authors and a narrator in varied forms (#1522); with `genres`
    each holds two genres (#1347)."""
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.create_function(
        "ml_casefold",
        1,
        lambda value: value.casefold() if type(value) is str else value,
    )
    connection.create_function("ml_value_flags", 2, _review_value_flags)
    connection.create_function("ml_pin_fingerprint", 2, _pin_fingerprint)
    connection.create_function("ml_media_health", 4, _review_media_health)
    connection.create_function("ml_name_form_key", 1, _name_form_key)
    connection.create_function("ml_name_form_digest", 1, _name_form_digest)
    connection.create_function(
        "ml_cover_consideration_current", 2, lambda _document, _replay: 0
    )
    _create_schema(connection)
    if updated_in_place:
        for name in build_partition().plain_indexes:
            connection.execute(f"DROP INDEX {name}")
        connection.execute(_EARLIER_BUILD_INDEX)
    reports = []
    proposals = []
    cases = []
    domain_cases = []
    packages = []
    report_lineages = []
    current_reports = []
    transitions = []
    case_lineages = []
    case_ids = []
    work = []
    scan_id = "review_scan_" + "f" * 64
    actionable_source = _report()
    # A work whose title matches its opening matter has nothing to choose, so
    # no provider disagrees with it.
    settled_source = _report(competing=False)
    for index in range(works):
        identity = f"{index:064x}"
        item_id = f"item-{index:04d}"
        title = (
            f"Representative title {index:04d}"
            if index % 2 == 0
            else "Exact evaluator candidate"
        )
        fields = _named_fields(title, index) if names else default_target_fields(title)
        report = MetadataReport.create(
            target=TargetFacts(
                "primary",
                "books",
                item_id,
                _genre_fields(fields, index) if genres else fields,
            ),
            file=FileFacts(0, identity, f"{works + index:064x}"),
            local_claims=actionable_source.local_claims,
            local_reasons=actionable_source.local_reasons,
            providers=(
                actionable_source if index % 2 == 0 else settled_source
            ).providers,
        )
        proposal = evaluate_report(report)
        case = ReviewCase.create(proposal, report)
        domain_cases.append(case)
        report_document = report.to_json()
        report_id = report.report_id
        proposal_id = proposal.proposal_set_id
        case_id = case.review_case_id
        case_ids.append(case_id)
        reports.append(
            (
                report_id,
                "primary",
                "books",
                item_id,
                report.file.identity,
                report.file.content_digest,
                report.schema_version,
                hashlib.sha256(report_document.encode()).hexdigest(),
                report_document,
            )
        )
        proposals.append(
            (proposal_id, report_id, proposal.policy_version, proposal.to_json())
        )
        cases.append((case_id, proposal_id, report_id, case.to_json()))
        transition_id = ReviewTransition(
            "primary",
            "books",
            item_id,
            1,
            proposal_id,
            report_id,
            "admitted",
            None,
            case_id,
            "actionable",
        ).transition_id
        report_lineages.append(("primary", "books", item_id, report_id))
        current_reports.append(
            ("primary", "books", item_id, report.file.identity, report_id)
        )
        transitions.append(
            (
                transition_id,
                "primary",
                "books",
                item_id,
                1,
                None,
                case_id,
                proposal_id,
                report_id,
            )
        )
        case_lineages.append(
            (
                "primary",
                "books",
                item_id,
                proposal_id,
                report_id,
                case_id,
                transition_id,
                1,
                "admitted",
            )
        )
        packages.append(
            (
                "primary",
                "books",
                item_id,
                proposal_id,
                report_id,
                case_id,
                1,
                "admitted",
            )
        )
        failed = index % 100 == 1
        work.append(
            (
                "review_work_" + identity,
                scan_id,
                index,
                "primary",
                "books",
                "library-id",
                item_id,
                report.file.identity,
                1,
                report.file.content_digest,
                "c" * 64,
                1,
                "d" * 64,
                "provider" if failed else "complete",
                "failed" if failed else "complete",
                "provider" if failed else None,
                None if failed else proposal_id,
                None if failed else case_id,
                None if failed else "case",
                index,
            )
        )
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(
        "INSERT INTO review_preparation_scans(scan_id,connection_name,library_name,library_id,producer_fingerprint,state,requested_at,updated_at,catalogue_generation,catalogue_fingerprint,qualification_epoch,total) "
        "VALUES(?,?,?,?,?,'completed',0,0,1,?,0,?)",
        (scan_id, "primary", "books", "library-id", "c" * 64, "d" * 64, works),
    )
    connection.executemany(
        "INSERT INTO metadata_reports(report_id,connection_name,library_name,item_id,file_identity,content_digest,schema_version,document_digest,document) VALUES(?,?,?,?,?,?,?,?,?)",
        reports,
    )
    connection.executemany(
        "INSERT INTO proposal_sets(proposal_set_id,report_id,policy_version,document) VALUES(?,?,?,?)",
        proposals,
    )
    connection.executemany(
        "INSERT INTO review_cases(review_case_id,proposal_set_id,report_id,document) VALUES(?,?,?,?)",
        cases,
    )
    connection.executemany(
        "INSERT INTO current_metadata_report_lineages(connection_name,library_name,item_id,report_id) VALUES(?,?,?,?)",
        report_lineages,
    )
    connection.executemany(
        "INSERT INTO current_metadata_reports(connection_name,library_name,item_id,file_identity,report_id) VALUES(?,?,?,?,?)",
        current_reports,
    )
    connection.executemany(
        "INSERT INTO review_case_transitions(transition_id,connection_name,library_name,item_id,checkpoint,actor,from_review_case_id,to_review_case_id,proposal_set_id,report_id,kind,reason) "
        "VALUES(?,?,?,?,?,'review-admission-v1',?, ?,?,?,'admitted','actionable')",
        transitions,
    )
    connection.executemany(
        "INSERT INTO current_review_case_lineages(connection_name,library_name,item_id,proposal_set_id,report_id,review_case_id,transition_id,checkpoint,outcome) VALUES(?,?,?,?,?,?,?,?,?)",
        case_lineages,
    )
    connection.executemany(
        "INSERT INTO current_review_packages(connection_name,library_name,item_id,proposal_set_id,report_id,review_case_id,checkpoint,outcome) VALUES(?,?,?,?,?,?,?,?)",
        packages,
    )
    connection.executemany(
        "INSERT INTO review_preparation_work(work_id,scan_id,ordinal,connection_name,library_name,library_id,item_id,file_identity,source_revision,source_fingerprint,producer_fingerprint,catalogue_generation,catalogue_fingerprint,stage,state,failure_code,proposal_set_id,review_case_id,outcome,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        work,
    )
    connection.commit()
    repository = SQLiteMetadataReportRepository(connection)
    repository.enter_shadow_preview(1, ())
    automatic_count = max(1, min(20, works // 4))
    human_count = _representative_human_decision_count(works)
    cover_count = max(1, min(10, works // 8))
    shadow_documents = []
    for index, case_id in enumerate(case_ids[::2]):
        shadow_documents.append(repository.persist_shadow_outcome(case_id, index + 2))

    for index, document in enumerate(shadow_documents[:automatic_count]):
        outcome_set = json.loads(document)
        field = next(
            outcome
            for outcome in outcome_set["outcomes"]
            if outcome["destination"] == "isbn"
        )
        decision = AutomaticDecision.create(
            review_case_id=outcome_set["review_case_id"],
            report_id=outcome_set["report_id"],
            proposal_set_id=outcome_set["proposal_set_id"],
            proposal_id=field["proposal_id"],
            target_fingerprint=outcome_set["target_fingerprint"],
            destination="isbn",
            outcome="keep_current",
            candidate_id=None,
            resolved_policy_id=outcome_set["resolved_policy_id"],
            policy_generation=outcome_set["policy_generation"],
            rule_id=field["rule_id"],
            policy_category="isbn_form",
            policy_option="preserve_exact",
            qualification_manifest_sha256=F20_QUALIFICATION_CANDIDATE_SHA256,
            source_outcome_id=field["outcome_id"],
            bundle_id=None,
            occurred_at=works + index,
        )
        connection.execute(
            "INSERT INTO automatic_decisions(decision_id,review_case_id,destination,"
            "idempotency_digest,occurred_at,document,policy_generation) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                decision.decision_id,
                decision.review_case_id,
                decision.destination,
                decision.idempotency_digest,
                decision.occurred_at,
                decision.to_json(),
                decision.policy_generation,
            ),
        )
    connection.commit()

    human_start = automatic_count * 2
    human_stop = human_start + human_count * 2
    for index, case in enumerate(domain_cases[human_start:human_stop:2]):
        human_proposal = next(
            value
            for value in case.proposals
            if value["result"]["outcome"]
            in {"propose_change", "acceptable_choice", "unresolved_choice"}
            or value["manual_required"] is True
        )
        human_proposal_id = human_proposal["proposal_id"]
        human_destination = human_proposal["destination"]
        assert type(human_proposal_id) is str
        assert type(human_destination) is str
        repository.record_human_decision(
            HumanDecision.create(
                case,
                proposal_id=human_proposal_id,
                target_fingerprint=case.target_fingerprint,
                destination=human_destination,
                actor="owner",
                outcome="keep_current",
                selected_value=None,
                idempotency_key=f"scale-human-{index:04d}",
                occurred_at=works * 2 + index,
            )
        )

    for index, case in enumerate(domain_cases[1 : cover_count * 2 : 2]):
        replay_digest = f"{works * 3 + index:064x}"
        consideration_id = "cover_consideration_" + f"{works * 4 + index:064x}"
        document = json.dumps(
            {
                "consideration_id": consideration_id,
                "report_id": case.report_id,
                "report_document": connection.execute(
                    "SELECT document FROM metadata_reports WHERE report_id=?",
                    (case.report_id,),
                ).fetchone()[0],
                "replay_digest": replay_digest,
                "review_case_id": case.review_case_id,
                "schema_version": COVER_CONSIDERATION_SCHEMA,
                "supersedes_id": None,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        repository.record_cover_consideration(
            document,
            review_case_id=case.review_case_id,
            report_id=case.report_id,
            replay_digest=replay_digest,
            supersedes_id=None,
            occurred_at=works * 3 + index,
        )

    if updated_in_place:
        rows = row_digests(connection)
        build = build_partition()
        assert update_in_place(connection) == {
            table
            for _, name, table, _ in build.derived_objects
            if name in build.plain_indexes
        }
        assert row_digests(connection) == rows
    assert connection.execute(
        "SELECT count(*) FROM automatic_decisions"
    ).fetchone() == (automatic_count,)
    assert connection.execute("SELECT count(*) FROM human_decisions").fetchone()[0] > 0
    assert (
        connection.execute("SELECT count(*) FROM human_decision_events").fetchone()[0]
        > 0
    )
    assert (
        connection.execute(
            "SELECT count(*) FROM review_preparation_work WHERE state='failed'"
        ).fetchone()[0]
        > 0
    )
    assert (
        connection.execute("SELECT count(*) FROM cover_considerations").fetchone()[0]
        > 0
    )
    assert (
        connection.execute(
            "SELECT count(*) FROM cover_consideration_events"
        ).fetchone()[0]
        > 0
    )
    assert (
        connection.execute(
            "SELECT count(*) FROM review_cases case_record "
            "WHERE NOT EXISTS (SELECT 1 FROM automatic_decisions automatic "
            "WHERE automatic.review_case_id=case_record.review_case_id) "
            "AND NOT EXISTS (SELECT 1 FROM human_decisions human "
            "WHERE human.review_case_id=case_record.review_case_id)"
        ).fetchone()[0]
        > 0
    )
    return connection


def _plan(
    connection: sqlite3.Connection, sql: str, parameters: tuple[object, ...]
) -> tuple[str, ...]:
    return tuple(
        str(row[3])
        for row in connection.execute("EXPLAIN QUERY PLAN " + sql, parameters)
    )


def _traced_selects(
    connection: sqlite3.Connection, call: Callable[[], object]
) -> tuple[str, ...]:
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    try:
        call()
    finally:
        connection.set_trace_callback(None)
    return tuple(
        statement
        for statement in statements
        if statement.lstrip().upper().startswith(("SELECT", "WITH"))
    )
