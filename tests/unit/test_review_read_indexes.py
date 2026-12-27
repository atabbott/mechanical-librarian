from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tempfile
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, TypeVar, cast

import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.cover_question_check import (
    cover_answer_owed,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.review_projections import (
    _CASE_NO_CHANGE_DECISIONS_SQL,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _CURRENT_REVIEW_CASE_COUNT_SQL,
    _LATEST_PREPARATION_WORK_SQL,
    _SHADOW_OUTCOME_HISTORY_SQL,
)
from mechanical_librarian.adapters.persistence.schema import (
    _NO_UPDATE_SQL,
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
from mechanical_librarian.application.metadata_report import (
    DerivedIndexUpdateRequired,
    LedgerAltered,
    MetadataReportError,
)
from mechanical_librarian.application.review_web import (
    BrowseReviewLibrary,
    ReviewWebError,
)
from mechanical_librarian.domain.automatic_decision import (
    F20_QUALIFICATION_CANDIDATE_SHA256,
    AutomaticDecision,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import OPTION_CATALOGUE
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FileFacts,
    MetadataReport,
    ReportValueError,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
)
from mechanical_librarian.domain.name_variants import name_form_digest
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase, ReviewTransition
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from tests.architecture.test_derived_version import (
    INDEX_PINNED,
    PINNED,
    derived_digest,
    plain_index_digest,
)
from tests.support.ledger_partition import opens
from tests.support.owner_responsiveness import OwnerResponsivenessFixture
from tests.support.plain_indexes import (
    another_index_set,
    index_lists,
    row_digests,
    schema_objects,
    update_in_place,
)
from tests.support.proposal_evidence import (
    _claim as _proposal_claim,
)
from tests.support.proposal_evidence import (
    _provider as _proposal_provider,
)
from tests.support.proposal_evidence import (
    _report as _proposal_report,
)
from tests.support.review_cases import _report

_WORKS = 2_000
_READ_VM_STEP_BUDGET = 4_000_000
_READ_WALL_BUDGET_SECONDS = 1.0
_Result = TypeVar("_Result")


def _representative_owner_action_count(works: int) -> int:
    return len(range(0, works, 2))


def _representative_human_decision_count(works: int) -> int:
    return max(1, min(10, works // 8))


def _field_fact_digest(value: object) -> str:
    serialized = json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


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


def _representative_database(
    path: Path,
    works: int = _WORKS,
    *,
    updated_in_place: bool = False,
    names: bool = False,
) -> sqlite3.Connection:
    """A store of `works` works. `updated_in_place` builds it under an
    earlier build's plain indexes, then updates them to this build's in place
    as `regenerate-derived` does, changing no row (#2149). With `names` each
    work holds authors and a narrator in varied forms (#1522)."""
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.create_function(
        "ml_casefold",
        1,
        lambda value: value.casefold() if type(value) is str else value,
    )
    connection.create_function("ml_value_flags", 2, _review_value_flags)
    connection.create_function("ml_pin_fingerprint", 2, _pin_fingerprint)
    connection.create_function("ml_media_health", 3, _review_media_health)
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
        report = MetadataReport.create(
            target=TargetFacts(
                "primary",
                "books",
                item_id,
                _named_fields(title, index) if names else default_target_fields(title),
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


# Each plan and read-budget proof also holds on a store whose plain indexes
# were updated in place (#2149).
_EITHER_WAY = pytest.mark.parametrize(
    "updated_in_place", [False, True], ids=["fresh", "updated_in_place"]
)


def _plan(
    connection: sqlite3.Connection, sql: str, parameters: tuple[object, ...]
) -> tuple[str, ...]:
    return tuple(
        str(row[3])
        for row in connection.execute("EXPLAIN QUERY PLAN " + sql, parameters)
    )


def _call_with_step_limit(
    connection: sqlite3.Connection,
    maximum: int,
    call: Callable[[], _Result],
) -> tuple[_Result, int, float]:
    calls = 0

    def progress() -> int:
        nonlocal calls
        calls += 1
        return int(calls * 1_000 > maximum)

    connection.set_progress_handler(progress, 1_000)
    started = time.perf_counter()
    try:
        result = call()
    finally:
        elapsed = time.perf_counter() - started
        connection.set_progress_handler(None, 0)
    return result, calls * 1_000, elapsed


def _count_with_step_limit(
    connection: sqlite3.Connection, maximum: int
) -> tuple[tuple[int, int], int, float]:
    row, steps, elapsed = _call_with_step_limit(
        connection,
        maximum,
        lambda: connection.execute(
            _CURRENT_REVIEW_CASE_COUNT_SQL,
            (None, None, None, "", "", "", "", "", "[]", ""),
        ).fetchone(),
    )
    assert row is not None
    return (int(row[0]), int(row[1])), steps, elapsed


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


def _read_each_preparation_lineage(
    connection: sqlite3.Connection,
) -> None:
    for index in range(_WORKS):
        connection.execute(
            _LATEST_PREPARATION_WORK_SQL,
            ("primary", "books", f"item-{index:04d}"),
        ).fetchone()


def _read_each_shadow_history(connection: sqlite3.Connection) -> None:
    case_ids = tuple(
        str(row[0])
        for row in connection.execute(
            "SELECT review_case_id FROM shadow_decision_outcomes"
        )
    )
    for _ in range(2):
        for case_id in case_ids:
            connection.execute(
                _SHADOW_OUTCOME_HISTORY_SQL,
                (case_id, 100),
            ).fetchall()


def test_indexes_preserve_exact_browse_search_detail_and_history_results() -> None:
    with tempfile.TemporaryDirectory() as directory:
        connection = _representative_database(
            Path(directory) / "application.sqlite3", works=24
        )
        repository = SQLiteMetadataReportRepository(connection)
        case_id = str(
            connection.execute(
                "SELECT review_case_id FROM review_cases LIMIT 1"
            ).fetchone()[0]
        )

        def results() -> tuple[object, ...]:
            return (
                repository.read_review_library(None, 7, 3, None),
                repository.read_review_library(None, 7, 3, "needs_attention"),
                repository.read_review_library(None, 7, 3, "no_attention_needed"),
                repository.read_review_library(None, 7, 3, "not_matched"),
                repository.read_review_library("Representative title 0006", 7, 0, None),
                repository.read_review_attention(None, 7, 3),
                repository.read_review_attention("Representative title 0006", 7, 0),
                repository.read_current_review_case(case_id, 100),
                repository.get_review_case_decisions(case_id),
                repository.get_review_case_history(case_id, 100),
            )

        indexed = results()
        connection.execute("DROP INDEX review_preparation_work_lineage_history")
        connection.execute("DROP INDEX shadow_decision_outcomes_case_history")
        connection.execute("DROP INDEX human_decisions_case_destination")
        connection.execute("DROP INDEX metadata_policy_resolutions_resolved")
        connection.execute("DROP INDEX field_effects_decision")
        connection.execute("DROP INDEX field_effects_companion_decision")
        connection.execute("DROP INDEX field_effects_ready")
        connection.execute("DROP INDEX field_effects_waiting")
        connection.execute("DROP INDEX field_effects_target")
        connection.execute("DROP INDEX owner_authored_descriptions_case")
        connection.execute("DROP INDEX automatic_description_decisions_case")
        connection.execute("DROP INDEX current_review_case_lineages_case")
        connection.execute("DROP INDEX current_review_packages_case")
        connection.commit()
        assert results() == indexed
        repository.close()


@_EITHER_WAY
def test_representative_attention_expectation_counts_only_remaining_owner_actions(
    updated_in_place: bool,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        connection = _representative_database(
            Path(directory) / "application.sqlite3",
            works=24,
            updated_in_place=updated_in_place,
        )
        try:
            action_items = {
                row[0]
                for row in connection.execute(
                    "SELECT report.item_id FROM current_review_packages current "
                    "JOIN review_cases case_record "
                    "ON case_record.review_case_id=current.review_case_id "
                    "JOIN metadata_reports report ON report.report_id=case_record.report_id "
                    "JOIN review_case_field_facts fact "
                    "ON fact.review_case_id=case_record.review_case_id "
                    "WHERE fact.has_owner_decision_actions=1"
                )
            }
            recorded_items = {
                row[0]
                for row in connection.execute(
                    "SELECT report.item_id FROM human_decisions decision "
                    "JOIN review_cases case_record "
                    "ON case_record.review_case_id=decision.review_case_id "
                    "JOIN metadata_reports report ON report.report_id=case_record.report_id"
                )
            }
            assert action_items == {f"item-{index:04d}" for index in range(0, 24, 2)}
            assert recorded_items == {f"item-{index:04d}" for index in range(12, 18, 2)}
            assert _representative_owner_action_count(24) == 12
            assert _representative_human_decision_count(24) == 3
            assert _count_with_step_limit(connection, 1_000_000)[0] == (24, 9)
        finally:
            connection.close()


@pytest.mark.parametrize(
    "index_name",
    [
        "review_preparation_work_lineage_history",
        "shadow_decision_outcomes_case_history",
        "human_decisions_case_destination",
        "metadata_policy_resolutions_resolved",
        "field_effects_decision",
        "field_effects_companion_decision",
        "field_effects_ready",
        "field_effects_waiting",
        "field_effects_target",
        "owner_authored_descriptions_case",
        "automatic_description_decisions_case",
        "current_review_case_lineages_case",
        "current_review_packages_case",
        "review_cases_listing",
        "cover_considerations_case",
        "cover_considerations_currentness",
        "automatic_cover_selections_consideration",
        "cover_consideration_events_consideration_kind",
        "description_advice_candidates_attempt",
    ],
)
def test_exact_schema_requires_each_measured_index(index_name: str) -> None:
    """A missing derived index asks for `regenerate-derived`, which puts it
    back in place; a missing ledger index refuses as an altered ledger
    (#2149, #2379)."""
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "application.sqlite3"
        repository = open_repository(database)
        repository.close()

        connection = sqlite3.connect(database)
        (table,) = connection.execute(
            "SELECT tbl_name FROM sqlite_master WHERE name=?", (index_name,)
        ).fetchone()
        connection.execute(f"DROP INDEX {index_name}")
        connection.commit()
        connection.close()

        with pytest.raises(MetadataReportError) as raised:
            open_repository(database, create=False)
        if table in schema.LEDGER_TABLES:
            assert type(raised.value) is LedgerAltered
        else:
            assert type(raised.value) is DerivedIndexUpdateRequired


@_EITHER_WAY
def test_case_reads_reach_lineage_and_package_by_index(updated_in_place: bool) -> None:
    """Library rows and detail reach a case's lineage and package by index (#1211).

    Each visible Library row read its field-effect suspensions and attention
    count, and detail its suspensions, overrides and cover selection, by case
    id from tables keyed by work, so every read walked every lineage or
    package. SQLite 3.53 skipped the lineage walk only while no suspension
    existed, by leaving a join over an empty table early; SQLite 3.40.1, which
    the image ships, never did. One suspension of another connection makes
    every engine walk, so this store holds one.
    """
    with tempfile.TemporaryDirectory() as directory:
        connection = _representative_database(
            Path(directory) / "application.sqlite3",
            works=600,
            updated_in_place=updated_in_place,
        )
        connection.execute(
            "INSERT INTO field_effect_suspensions(scope,connection_name,destination,"
            "reason,updated_at,document) VALUES('connection','other','',"
            "'connection_unavailable',0,'{}')"
        )
        connection.commit()
        repository = SQLiteMetadataReportRepository(connection)
        projections = repository._review_projections
        try:
            case_ids = tuple(
                str(row[0])
                for row in connection.execute(
                    "SELECT review_case_id FROM current_review_case_lineages "
                    "WHERE item_id IN ('item-0000','item-0299','item-0598')"
                )
            )
            assert len(case_ids) == 3
            reads: tuple[Callable[[str], object], ...] = (
                projections._field_effect_capability_suspended_destinations,
                projections._field_effect_capability_suspension_causes,
                projections._override_blocked_destinations,
                projections._current_attention_count,
            )
            for read in reads:
                for case_id in case_ids:
                    steps = 0

                    def progress() -> int:
                        nonlocal steps
                        steps += 10
                        return 0

                    connection.set_progress_handler(progress, 10)
                    try:
                        read(case_id)
                    finally:
                        connection.set_progress_handler(None, 0)
                    # Indexed, each read takes a few hundred steps at any
                    # library size; walking 600 works took thousands.
                    assert steps <= 1_000, (read.__name__, steps)

            statements = _traced_selects(
                connection,
                lambda: (
                    repository.read_review_library(None, 7, 0, None),
                    repository.read_current_review_case(case_ids[0], 100),
                ),
            )
            used: set[str] = set()
            for statement in statements:
                if statement.lstrip().upper().startswith("WITH"):
                    # The page itself lists every package by design.
                    continue
                aliases = (
                    "current_review_case_lineages",
                    "current_review_packages",
                    *re.findall(
                        r"(?:current_review_case_lineages|current_review_packages) (\w+)",
                        statement,
                    ),
                )
                plan = _plan(connection, statement, ())
                assert not any(
                    re.match(rf"SCAN {alias}\b", step)
                    for alias in aliases
                    for step in plan
                ), statement
                used.update(
                    name
                    for name in (
                        "current_review_case_lineages_case",
                        "current_review_packages_case",
                    )
                    if any(f"INDEX {name} " in step for step in plan)
                )
            assert used == {
                "current_review_case_lineages_case",
                "current_review_packages_case",
            }
        finally:
            repository.close()


@_EITHER_WAY
def test_library_progress_reads_attention_facts_by_key(updated_in_place: bool) -> None:
    """Both progress statements reach a work's attention facts by key (#1335).

    The field count reaches a case's ids from their covering index after the
    facts, so it searches them by the work's key alone, or, where the planner
    leads with the facts, walks them once as its outer loop (#2116).
    """
    with tempfile.TemporaryDirectory() as directory:
        connection = _representative_database(
            Path(directory) / "application.sqlite3",
            works=24,
            updated_in_place=updated_in_place,
        )
        repository = SQLiteMetadataReportRepository(connection)
        try:
            statements = _traced_selects(
                connection, lambda: repository.read_review_library_progress(())
            )
            assert len(statements) == 2
            for statement in statements:
                plan = _plan(connection, statement, ())
                assert plan[0] == "SCAN f" or any(
                    step.startswith(
                        "SEARCH f USING PRIMARY KEY (connection_name=? AND "
                        "library_name=? AND item_id=?"
                    )
                    for step in plan
                ), statement[:40]
                assert not any(
                    re.match(r"SCAN (f|pointed)\b", step) for step in plan[1:]
                )
        finally:
            repository.close()


@_EITHER_WAY
def test_the_new_lens_reads_each_work_by_key_within_the_scale_budget(
    updated_in_place: bool,
) -> None:
    """#1351: what makes a work new is its own package position, with no probe.

    With 30 of 200 works new, Library, its New lens and the progress read
    stay inside the read budget, and progress inside half again of a Library
    page, as before the visit boundary joined the relation. The slow tier
    holds the same reads to the budget at 2,000 works.
    """
    works, new = 200, 30
    with tempfile.TemporaryDirectory() as directory:
        connection = _representative_database(
            Path(directory) / "application.sqlite3",
            works=works,
            updated_in_place=updated_in_place,
        )
        repository = SQLiteMetadataReportRepository(connection)
        try:
            seen = works - new
            connection.execute(
                "INSERT INTO library_visit VALUES(1,?,?,?,?,?,?,1000)",
                (seen, works, seen, works, works, works),
            )
            connection.commit()
            browse = BrowseReviewLibrary(repository)
            steps: dict[str, int] = {}
            for name, lens in (("Library", "all"), ("New", "new")):
                page, steps[name], _elapsed = _call_with_step_limit(
                    connection,
                    _READ_VM_STEP_BUDGET,
                    partial(
                        browse.library,
                        lens=lens,
                        search=None,
                        limit=50,
                        cursor=None,
                        now=1_000,
                    ),
                )
                assert cast("dict[str, int]", page["counts"])["new"] == new, name
                assert len(cast("list[object]", page["items"])) == (
                    50 if lens == "all" else new
                ), name
            progress, steps["progress"], _elapsed = _call_with_step_limit(
                connection, _READ_VM_STEP_BUDGET, lambda: browse.progress((), 1_000)
            )
            assert progress["totals"]["new"] == new
            assert max(steps.values()) <= _READ_VM_STEP_BUDGET, steps
            assert steps["progress"] <= steps["Library"] * 3 // 2, steps
            # Past the gap the same row reads `shown`, which is the end here.
            assert (
                browse.library(
                    lens="new", search=None, limit=50, cursor=None, now=2_800
                )["counts"]["new"]
                == 0
            )
            statements = _traced_selects(
                connection,
                lambda: (
                    browse.library(
                        lens="new", search=None, limit=50, cursor=None, now=1_000
                    ),
                    browse.progress((), 1_000),
                ),
            )
            candidates = [
                statement
                for statement in statements
                if "CANDIDATES AS MATERIALIZED (SELECT" in statement.upper()
            ]
            assert len(candidates) == 2
            for statement in candidates:
                assert "earlier" not in statement
                plan = _plan(connection, statement, ())
                assert not any("metadata_reports_2" in step for step in plan), plan
        finally:
            repository.close()


@_EITHER_WAY
def test_first_match_and_hold_reads_keep_their_lineage_walk(
    updated_in_place: bool,
) -> None:
    """The case indexes leave rowid-order lineage walks where order is visible.

    A dependency probe stops at its first match, so a covering scan over
    #1211's indexes would change which rows it reaches. The pending Resume
    read is keyed by the work in the record and walks no lineage (ADR-0108).
    """
    with tempfile.TemporaryDirectory() as directory:
        connection = _representative_database(
            Path(directory) / "application.sqlite3",
            works=20,
            updated_in_place=updated_in_place,
        )
        repository = SQLiteMetadataReportRepository(connection)
        activity = repository._field_effect_activity
        try:
            statements = _traced_selects(
                connection,
                lambda: (
                    activity.pending_owner_field_resumes(100),
                    activity.field_effect_dependencies_current(("0" * 64,)),
                ),
            )
            walks = [
                _plan(connection, statement, ())
                for statement in statements
                if "current_review_case_lineages lineage" in statement
            ]
            assert len(walks) == 2
            for plan in walks:
                assert plan[0] == "SCAN lineage", plan
                assert not any(
                    name in step
                    for name in (
                        "current_review_case_lineages_case",
                        "current_review_packages_case",
                    )
                    for step in plan
                ), plan
        finally:
            repository.close()


@_EITHER_WAY
def test_browse_probes_decision_and_policy_history_by_index(
    updated_in_place: bool,
) -> None:
    """Library, Attention, search and counts reach history by index (#1202).

    Scanning decision or policy history made every browse grow with the
    owner's decisions and policy activations. Since #1232 the attention
    membership reads persisted facts and probes neither history; what browse
    still reads of either (a page row's policy ask) it reaches by index. Plans
    depend on the schema alone (nothing is analysed), so a small store fixes
    the plan an owner-scale store gets.
    """
    with tempfile.TemporaryDirectory() as directory:
        connection = _representative_database(
            Path(directory) / "application.sqlite3",
            works=24,
            updated_in_place=updated_in_place,
        )
        repository = SQLiteMetadataReportRepository(connection)
        try:
            statements = _traced_selects(
                connection,
                lambda: (
                    repository.read_review_library(None, 7, 0, None),
                    repository.read_review_library(None, 7, 0, "needs_attention"),
                    repository.read_review_library(
                        "Representative title 0006", 7, 0, None
                    ),
                    repository.read_review_attention(None, 7, 0),
                    repository.count_current_review_cases(None),
                    repository.count_current_attention_fields(None),
                ),
            )
            membership = tuple(
                statement
                for statement in statements
                if "review_attention_facts" in statement
            )
            assert len(membership) >= 6
            # Membership and counts read no decision history. Only the
            # Attention page's flag on its own rows, the record's answer
            # withdrawn on its case or a withdrawal beside Automatic
            # (`_ASKED_BESIDE_PROPOSAL_SQL`), probes a page row's decisions,
            # and by index.
            asking = tuple(
                statement for statement in membership if "human_decisions" in statement
            )
            assert len(asking) == 1 and "AS policy_attention" in asking[0]
            probes = tuple(
                step
                for step in _plan(connection, asking[0], ())
                if re.match(r"(SEARCH|SCAN) (latest|withdrawn)\b", step)
            )
            assert probes and all(
                re.match(
                    r"SEARCH (latest|withdrawn) USING (COVERING )?INDEX "
                    r"human_decisions_case_destination\b",
                    step,
                )
                for step in probes
            )
            probing = tuple(
                statement
                for statement in statements
                if "metadata_policy_resolutions" in statement
            )
            assert probing
            for statement in probing:
                plan = _plan(connection, statement, ())
                assert any(
                    "INDEX metadata_policy_resolutions_resolved "
                    "(resolved_policy_id=? AND library_name=?)" in step
                    for step in plan
                )
            for statement in statements:
                assert not any(
                    re.match(r"SCAN (decision|policy_resolution)\b", step)
                    for step in _plan(connection, statement, ())
                )
        finally:
            repository.close()


def test_canonical_inserts_project_exact_review_and_shadow_field_facts(
    tmp_path: Path,
) -> None:
    connection = _representative_database(tmp_path / "application.sqlite3", works=8)
    review_expected = connection.execute(
        "SELECT count(*) FROM review_cases rc,json_each(rc.document,'$.results')"
    ).fetchone()
    shadow_expected = connection.execute(
        "SELECT count(*) FROM shadow_decision_outcomes shadow,"
        "json_each(shadow.document,'$.outcomes')"
    ).fetchone()

    assert (
        connection.execute("SELECT count(*) FROM review_case_field_facts").fetchone()
        == review_expected
    )
    assert (
        connection.execute("SELECT count(*) FROM shadow_outcome_field_facts").fetchone()
        == shadow_expected
    )
    connection.close()
    (tmp_path / "application.sqlite3").chmod(0o600)

    repository = open_repository(tmp_path / "application.sqlite3", create=False)
    repository.close()


def test_repository_browse_projection_does_not_repeat_report_or_case_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _representative_database(tmp_path / "application.sqlite3", works=8)
    repository = SQLiteMetadataReportRepository(connection)
    expected_library = repository.read_review_library(None, 6, 0, None)
    expected_attention = repository.read_review_attention(None, 6, 0)

    def unexpected_validation(*_args: object) -> object:
        raise AssertionError("browse repeated full canonical validation")

    for document_type in (MetadataReport, ReviewCase):
        monkeypatch.setattr(document_type, "from_json", unexpected_validation)

    assert repository.read_review_library(None, 6, 0, None) == expected_library
    assert repository.read_review_attention(None, 6, 0) == expected_attention
    repository.close()


def test_browse_projection_rejects_a_decision_document_that_disagrees_with_its_row(
    tmp_path: Path,
) -> None:
    connection = _representative_database(tmp_path / "application.sqlite3", works=8)
    decision_id, item_id = connection.execute(
        "SELECT decision.decision_id,report.item_id "
        "FROM human_decisions decision "
        "JOIN review_cases case_record "
        "ON case_record.review_case_id=decision.review_case_id "
        "JOIN metadata_reports report ON report.report_id=case_record.report_id LIMIT 1"
    ).fetchone()
    connection.execute("DROP TRIGGER human_decisions_no_update")
    connection.execute(
        "UPDATE human_decisions SET destination='corrupt-destination' "
        "WHERE decision_id=?",
        (decision_id,),
    )
    connection.commit()
    repository = SQLiteMetadataReportRepository(connection)

    with pytest.raises(ReviewWebError, match="unavailable"):
        BrowseReviewLibrary(repository).library(
            lens="all", search=item_id, limit=50, cursor=None
        )
    repository.close()


def test_browse_projection_rejects_an_automatic_decision_bound_to_another_case(
    tmp_path: Path,
) -> None:
    connection = _representative_database(tmp_path / "application.sqlite3", works=8)
    decision_id, document, item_id, relational_case_id = connection.execute(
        "SELECT decision.decision_id,decision.document,report.item_id "
        ",decision.review_case_id "
        "FROM automatic_decisions decision "
        "JOIN review_cases case_record "
        "ON case_record.review_case_id=decision.review_case_id "
        "JOIN metadata_reports report ON report.report_id=case_record.report_id LIMIT 1"
    ).fetchone()
    original = AutomaticDecision.from_json(document)
    foreign = AutomaticDecision.create(
        review_case_id="review_case_" + "f" * 64,
        report_id=original.report_id,
        proposal_set_id=original.proposal_set_id,
        proposal_id=original.proposal_id,
        target_fingerprint=original.target_fingerprint,
        destination=original.destination,
        outcome=original.outcome,
        candidate_id=original.candidate_id,
        resolved_policy_id=original.resolved_policy_id,
        policy_generation=original.policy_generation,
        rule_id=original.rule_id,
        policy_category=original.policy_category,
        policy_option=original.policy_option,
        qualification_manifest_sha256=original.qualification_manifest_sha256,
        source_outcome_id=original.source_outcome_id,
        bundle_id=original.bundle_id,
        occurred_at=original.occurred_at,
    )
    connection.execute("DROP TRIGGER automatic_decisions_no_update")
    connection.execute(
        "UPDATE automatic_decisions SET decision_id=?,destination=?,"
        "idempotency_digest=?,occurred_at=?,document=? WHERE decision_id=?",
        (
            foreign.decision_id,
            foreign.destination,
            foreign.idempotency_digest,
            foreign.occurred_at,
            foreign.to_json(),
            decision_id,
        ),
    )
    assert relational_case_id != foreign.review_case_id
    connection.commit()
    repository = SQLiteMetadataReportRepository(connection)

    with pytest.raises(ReviewWebError, match="unavailable"):
        BrowseReviewLibrary(repository).library(
            lens="all", search=item_id, limit=50, cursor=None
        )
    repository.close()


def test_relationship_bearing_case_keeps_its_historical_human_proposal_identity(
    tmp_path: Path,
) -> None:
    claims = tuple(
        _proposal_claim(
            "catalogue",
            "edition-1",
            kind,
            value,
            scope=ClaimScope.WORK,
        )
        for kind, value in (
            (ClaimKind.TITLE, "Candidate title"),
            (ClaimKind.SUBTITLE, "A Novel"),
            (ClaimKind.SERIES, "Synthetic series"),
        )
    )
    report = _proposal_report(
        providers=(_proposal_provider("catalogue", "edition-1", claims),)
    )
    proposal = evaluate_report(report)
    case = ReviewCase.create(proposal, report)
    combinations = case.relationships["bibliographic_combinations"]
    assert type(combinations) is list and combinations
    chosen = next(
        value
        for value in case.proposals
        if value["result"]["outcome"]
        in {"propose_change", "acceptable_choice", "unresolved_choice"}
    )
    repository = SQLiteMetadataReportRepository(
        _representative_database(tmp_path / "application.sqlite3", works=8)
    )
    repository.publish(report, lambda: True)
    repository.publish_proposal(proposal)
    review_case_id = json.loads(repository.admit_review_case(proposal))[
        "review_case_id"
    ]
    repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(chosen["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination=str(chosen["destination"]),
            actor="owner",
            outcome="keep_current",
            selected_value=None,
            idempotency_key="relationship-identity-0001",
            occurred_at=50,
        )
    )

    page = BrowseReviewLibrary(repository).library(
        lens="all", search="Current title", limit=50, cursor=None
    )
    item = next(
        value for value in page["items"] if value["review_case_id"] == review_case_id
    )
    assert item["review_case_id"] == review_case_id
    repository.close()


def test_visible_row_semantic_corruption_fails_closed_after_restart(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    connection = _representative_database(database, works=8)
    report_id, document = connection.execute(
        "SELECT report_id,document FROM metadata_reports ORDER BY item_id LIMIT 1"
    ).fetchone()
    value = json.loads(document)
    value["providers"] = [
        *value["providers"],
        {
            "authority": "bogus-authority",
            "lanes": [{"kind": "bogus-lane", "status": "bogus-status"}],
            "request_accounting": {"logical_requests": 1},
        },
    ]
    corrupt = json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(corrupt)
    connection.execute("DROP TRIGGER metadata_reports_no_update")
    connection.execute(
        "UPDATE metadata_reports SET document=?,document_digest=? WHERE report_id=?",
        (corrupt, hashlib.sha256(corrupt.encode("utf-8")).hexdigest(), report_id),
    )
    connection.execute(_NO_UPDATE_SQL)
    connection.commit()
    connection.close()
    database.chmod(0o600)

    repository = open_repository(database, create=False)
    with pytest.raises(ReviewWebError, match="unavailable"):
        BrowseReviewLibrary(repository).library(
            lens="all",
            search="Representative title 0000",
            limit=50,
            cursor=None,
        )
    repository.close()


def test_visible_case_must_bind_the_exact_proposal_admitted_for_its_report(
    tmp_path: Path,
) -> None:
    connection = _representative_database(tmp_path / "application.sqlite3", works=8)
    report_document, proposal_document, review_case_id = connection.execute(
        "SELECT mr.document,ps.document,rc.review_case_id FROM review_cases rc "
        "JOIN metadata_reports mr ON mr.report_id=rc.report_id "
        "JOIN proposal_sets ps ON ps.proposal_set_id=rc.proposal_set_id "
        "ORDER BY mr.item_id LIMIT 1"
    ).fetchone()
    report = MetadataReport.from_json(report_document)
    admitted = ProposalSet.from_json(proposal_document)
    alternate = evaluate_report(
        report,
        admitted.resolved_policy_id,
        {destination: "ignore" for destination in OPTION_CATALOGUE},
    )
    assert alternate.to_json() != admitted.to_json()
    alternate_case = ReviewCase.create(alternate, report)
    assert ReviewCase.from_json(alternate_case.to_json()) == alternate_case

    connection.execute("DROP TRIGGER review_cases_no_update")
    connection.execute(
        "UPDATE review_cases SET document=? WHERE review_case_id=?",
        (alternate_case.to_json(), review_case_id),
    )
    connection.commit()
    repository = SQLiteMetadataReportRepository(connection)

    with pytest.raises(ReviewWebError, match="unavailable"):
        BrowseReviewLibrary(repository).library(
            lens="all",
            search="Representative title 0000",
            limit=50,
            cursor=None,
        )
    repository.close()


def test_post_start_work_becomes_visible_only_at_complete_pipeline_boundaries(
    tmp_path: Path,
) -> None:
    connection = _representative_database(tmp_path / "application.sqlite3", works=8)
    repository = SQLiteMetadataReportRepository(connection)
    browse = BrowseReviewLibrary(repository)
    # The opening matter alone proposes a title, so the work is not matched
    # until its case is admitted, and then has nothing that asks (#1310).
    source = _report(competing=False)
    report = MetadataReport.create(
        target=TargetFacts(
            "primary",
            "books",
            "item-streamed",
            default_target_fields("Streamed work"),
        ),
        file=FileFacts(0, "f" * 64, "e" * 64),
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
    )

    repository.publish(report, lambda: True)
    report_page = browse.library(lens="all", search="Streamed", limit=50, cursor=None)
    assert report_page["counts"] == {
        "all": 1,
        "needs_attention": 0,
        "no_attention_needed": 0,
        "not_matched": 1,
        "preparation_failed": 0,
        "flagged": 0,
        "new": 0,
    }
    assert report_page["items"][0]["review_case_id"] is None

    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    repository.admit_review_case(proposal)
    case_page = browse.library(lens="all", search="Streamed", limit=50, cursor=None)
    assert case_page["counts"] == {
        "all": 1,
        "needs_attention": 0,
        "no_attention_needed": 1,
        "not_matched": 0,
        "preparation_failed": 0,
        "flagged": 0,
        "new": 0,
    }
    item = case_page["items"][0]
    assert item["review_case_id"] is not None
    assert item["attention_count"] == 0
    repository.close()


def test_projection_failure_rolls_back_the_canonical_insert(tmp_path: Path) -> None:
    connection = _representative_database(tmp_path / "application.sqlite3", works=8)
    proposal_set_id, report_id, document = connection.execute(
        "SELECT proposal_set_id,report_id,document FROM review_cases LIMIT 1"
    ).fetchone()
    value = json.loads(document)
    value["results"].append(value["results"][0])
    duplicate_destination_document = json.dumps(
        value, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    )
    review_case_id = "review_case_" + "a" * 64

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO review_cases("
            "review_case_id,proposal_set_id,report_id,document) VALUES(?,?,?,?)",
            (
                review_case_id,
                proposal_set_id,
                report_id,
                duplicate_destination_document,
            ),
        )

    assert connection.execute(
        "SELECT count(*) FROM review_cases WHERE review_case_id=?", (review_case_id,)
    ).fetchone() == (0,)
    assert connection.execute(
        "SELECT count(*) FROM review_case_field_facts WHERE review_case_id=?",
        (review_case_id,),
    ).fetchone() == (0,)
    connection.close()


def test_shadow_projection_failure_rolls_back_the_canonical_insert(
    tmp_path: Path,
) -> None:
    connection = _representative_database(tmp_path / "application.sqlite3", works=8)
    row = connection.execute(
        "SELECT review_case_id,report_id,proposal_set_id,resolved_policy_id,"
        "source_decision_set_id,evaluated_at,document "
        "FROM shadow_decision_outcomes LIMIT 1"
    ).fetchone()
    value = json.loads(row[6])
    value["outcomes"].append(value["outcomes"][0])
    duplicate_destination_document = json.dumps(
        value, ensure_ascii=True, separators=(",", ":"), sort_keys=True
    )
    outcome_set_id = "shadow_outcome_set_" + "a" * 64

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO shadow_decision_outcomes("
            "outcome_set_id,review_case_id,report_id,proposal_set_id,"
            "resolved_policy_id,source_decision_set_id,evaluated_at,document) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (outcome_set_id, *row[:6], duplicate_destination_document),
        )

    assert connection.execute(
        "SELECT count(*) FROM shadow_decision_outcomes WHERE outcome_set_id=?",
        (outcome_set_id,),
    ).fetchone() == (0,)
    assert connection.execute(
        "SELECT count(*) FROM shadow_outcome_field_facts WHERE outcome_set_id=?",
        (outcome_set_id,),
    ).fetchone() == (0,)
    connection.close()


def test_attention_uses_the_newest_shadow_disposition(tmp_path: Path) -> None:
    connection = _representative_database(tmp_path / "application.sqlite3", works=8)
    repository = SQLiteMetadataReportRepository(connection)
    before = repository.list_current_attention_documents(
        "Representative title 0000", 50, 0
    )
    destination = "title"
    older = next(item for item in before if item[2] == destination)
    assert older[4] == "abstention"
    row = connection.execute(
        "SELECT review_case_id,report_id,proposal_set_id,resolved_policy_id,"
        "source_decision_set_id,evaluated_at,document "
        "FROM shadow_decision_outcomes WHERE review_case_id=(SELECT review_case_id "
        "FROM current_review_packages WHERE item_id='item-0000')"
    ).fetchone()
    value = json.loads(row[6])
    outcome = next(
        item for item in value["outcomes"] if item["destination"] == destination
    )
    outcome["candidate_id"] = "alternative_" + "b" * 64
    outcome["disposition"] = "candidate"
    outcome["qualification_candidate_id"] = (
        "qualification_candidate_"
        + _field_fact_digest(
            {
                "action_id": outcome["action_id"],
                "candidate_id": outcome["candidate_id"],
                "catalogue_sha256": value["catalogue_sha256"],
                "citation_ids": outcome["citation_ids"],
                "combination_ids": outcome["combination_ids"],
                "rule_id": outcome["rule_id"],
            }
        )
    )
    outcome_identity = dict(outcome)
    del outcome_identity["outcome_id"]
    outcome["outcome_id"] = "shadow_outcome_" + _field_fact_digest(outcome_identity)
    value_identity = dict(value)
    del value_identity["outcome_set_id"]
    value["outcome_set_id"] = "shadow_outcome_set_" + _field_fact_digest(value_identity)
    newest_document = json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    newest = ShadowOutcomeSet.from_json(newest_document)
    assert newest.outcome_set_id == value["outcome_set_id"]
    assert older[4] != outcome["disposition"]
    connection.execute(
        "INSERT INTO shadow_decision_outcomes("
        "outcome_set_id,review_case_id,report_id,proposal_set_id,"
        "resolved_policy_id,source_decision_set_id,evaluated_at,document) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (newest.outcome_set_id, *row[:5], row[5] + 1, newest_document),
    )
    connection.commit()

    after = repository.list_current_attention_documents(
        "Representative title 0000", 50, 0
    )
    selected = next(item for item in after if item[2] == destination)
    assert selected[4] == "candidate"
    repository.close()


@pytest.mark.parametrize(
    "corruption",
    (
        "DELETE FROM review_case_field_facts WHERE (review_case_id,destination)="
        "(SELECT review_case_id,destination FROM review_case_field_facts LIMIT 1)",
        "INSERT INTO review_case_field_facts("
        "review_case_id,destination,unresolved_choice,manual_bibliographic_attention,has_owner_decision_actions) "
        "SELECT review_case_id,'unexpected',0,0,0 "
        "FROM review_cases LIMIT 1",
    ),
)
def test_restart_rejects_projection_that_disagrees_with_canonical_state(
    tmp_path: Path, corruption: str
) -> None:
    database = tmp_path / "application.sqlite3"
    connection = _representative_database(database, works=8)
    connection.execute(corruption)
    connection.commit()
    connection.close()
    database.chmod(0o600)

    with pytest.raises(
        MetadataReportError, match="database is unavailable or incompatible"
    ):
        open_repository(database, create=False)


@pytest.mark.parametrize("surface", ("library", "attention"))
def test_combined_browse_preserves_package_and_case_report_disagreement(
    tmp_path: Path, surface: str
) -> None:
    connection = _representative_database(tmp_path / "application.sqlite3", works=8)
    original, other = connection.execute(
        "SELECT report_id FROM current_review_packages ORDER BY item_id LIMIT 2"
    ).fetchall()
    connection.execute(
        "UPDATE current_review_packages SET report_id=? WHERE report_id=?",
        (other[0], original[0]),
    )
    connection.commit()
    repository = SQLiteMetadataReportRepository(connection)
    try:
        with pytest.raises(
            MetadataReportError, match=f"review {surface} is unavailable"
        ):
            if surface == "library":
                repository.read_current_library_page(None, 50, 0, None)
            else:
                repository.read_current_attention_page(None, 50, 0)
    finally:
        repository.close()


# The derived tables a preview read reaches rows of, which no preview read may
# walk whole (#2116).
_PREVIEW_TABLES = (
    "cover_considerations",
    "automatic_cover_selections",
    "cover_consideration_events",
    "description_advice_candidates",
    "field_effect_no_changes",
    "review_cases",
    "human_decisions",
)


def test_preview_reads_reach_each_derived_row_by_index(tmp_path: Path) -> None:
    """Opening a work, Library, Attention and progress read only their rows (#2116).

    Each Library row's automatic decisions scanned every cover selection, each
    detail its comparisons' events, no-changes and description candidates,
    and the listing joins read each wide case and comparison row for a few
    narrow columns. The listing joins name their covering indexes, because
    the planner keeps the wide rows' primary-key indexes otherwise.
    """
    fixture = OwnerResponsivenessFixture(tmp_path, 30, mixed=True)
    try:
        application = fixture.application
        connection = fixture.repository._connection
        case_id = fixture.cases[2].review_case_id
        reads: dict[str, Callable[[], object]] = {
            "detail": lambda: application.case_detail(case_id),
            "library": lambda: application.library(
                lens="all", search=None, limit=25, cursor=None
            ),
            "attention": lambda: application.attention(
                search=None, limit=25, cursor=None
            ),
            "progress": lambda: application.library_progress(),
        }
        steps: set[str] = set()
        for name, read in reads.items():
            for statement in _traced_selects(connection, read):
                aliases = {
                    *_PREVIEW_TABLES,
                    *(
                        alias
                        for table in _PREVIEW_TABLES
                        for alias in re.findall(rf"\b{table} (\w+)", statement)
                    ),
                }
                plan = _plan(connection, statement, ())
                assert not [
                    step
                    for step in plan
                    for alias in aliases
                    if re.match(rf"SCAN {alias}\b", step)
                ], (name, statement[:120])
                steps.update(plan)
        assert {
            "SEARCH consideration USING COVERING INDEX cover_considerations_case "
            "(review_case_id=?)",
            "SEARCH selection USING INDEX automatic_cover_selections_consideration "
            "(consideration_id=?)",
            "SEARCH event USING COVERING INDEX "
            "cover_consideration_events_consideration_kind "
            "(consideration_id=? AND kind=?)",
            "SEARCH human USING INDEX human_decisions_case_destination "
            "(review_case_id=?)",
            "SEARCH no_change USING PRIMARY KEY (decision_id=?)",
            "SEARCH c USING INDEX description_advice_candidates_attempt "
            "(attempt_id=?) LEFT-JOIN",
            "SEARCH rc USING COVERING INDEX review_cases_listing (review_case_id=?)",
            "SEARCH pointed USING COVERING INDEX cover_considerations_currentness "
            "(consideration_id=?)",
        } <= steps
    finally:
        fixture.close()


def test_document_reads_leave_the_book_matching_counts_to_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Library names and appearance read the settings document alone (#2116).

    Each Library, Attention, progress, detail and appearance read built the
    whole Settings view for a library name or the motion preference, so it
    counted Book matching's progress over every work for a value only the
    Settings view shows.
    """
    from fastapi.testclient import TestClient

    from mechanical_librarian.adapters.persistence import owner_settings
    from mechanical_librarian.adapters.persistence.documents import _canonical_json
    from mechanical_librarian.application.owner_settings import (
        OwnerSettingsOperations,
    )
    from mechanical_librarian.interfaces.web import create_review_app

    counted: list[str] = []
    original = owner_settings.matching_check_counts

    def counting(
        connection: sqlite3.Connection,
        level: str,
        libraries: tuple[tuple[str, str], ...] | None = None,
    ) -> tuple[int, int, int]:
        counted.append(level)
        return original(connection, level, libraries)

    monkeypatch.setattr(owner_settings, "matching_check_counts", counting)
    fixture = OwnerResponsivenessFixture(tmp_path, 6, mixed=True)
    try:
        application = fixture.application
        file_settings = application._settings
        assert file_settings is not None
        document = file_settings.read().document
        # The file's Settings view counts through the same method.
        assert counted == ["identifier"]
        counted.clear()
        connection = fixture.repository._connection
        connection.execute(
            "INSERT INTO owner_settings(singleton,revision,document) VALUES(1,1,?)",
            (_canonical_json(document.model_dump()),),
        )
        connection.execute(
            "INSERT INTO owner_setting_secrets(field_id,value) VALUES(?,?)",
            ("connection.primary.key", "synthetic-target-key"),
        )
        connection.commit()
        store = fixture.repository.owner_settings_store()
        application._settings = OwnerSettingsOperations(store)
        origin = fixture.review.canonical_origin
        case = fixture.cases[2]
        library = str(case.target["library"])
        routes = {
            "library": "/api/v1/library?lens=all&limit=25",
            "attention": "/api/v1/attention?limit=25",
            "progress": "/api/v1/library/progress",
            "detail": f"/api/v1/review-cases/{case.review_case_id}",
            "appearance": "/api/v1/appearance",
        }
        with TestClient(
            create_review_app(application, fixture.review),
            base_url=origin,
            headers={"Origin": origin},
        ) as client:
            assert (
                client.post(
                    "/api/v1/session/login", json={"password": "synthetic-owner"}
                ).status_code
                == 200
            )
            for name, route in routes.items():
                response = client.get(route)
                assert response.status_code == 200, name
                assert counted == [], name
            detail = client.get(routes["detail"]).json()
            assert detail["target"]["library_display_name"] == "Owner room " + library
            assert client.get(routes["appearance"]).json() == {
                "reduced_motion": "follow_system"
            }
            settings = client.get("/api/v1/settings")
            assert settings.status_code == 200
            assert counted == ["identifier"]
            assert settings.json()["matching_check"] == {
                "current_works": len(fixture.cases),
                "checking": 0,
                "failed": 0,
            }
            # A rename commits a new document; the next read shows it.
            renamed_document = document.model_copy(
                update={
                    "revision": 2,
                    "libraries": [
                        item.model_copy(update={"display_name": "Renamed room"})
                        for item in document.libraries
                    ],
                }
            )
            connection.execute(
                "UPDATE owner_settings SET revision=2,document=? WHERE singleton=1",
                (_canonical_json(renamed_document.model_dump()),),
            )
            connection.commit()
            renamed = client.get(routes["detail"]).json()
            assert renamed["target"]["library_display_name"] == "Renamed room"
            assert counted == ["identifier"]
    finally:
        fixture.close()


def test_a_cases_no_change_decisions_are_the_ones_its_no_changes_name() -> None:
    """The case-led no-change read returns what the no-change-led one did (#2116)."""
    connection = sqlite3.connect(":memory:")
    try:
        _create_schema(connection)
        cases = ("review_case_" + "a" * 64, "review_case_" + "b" * 64)

        def digest(value: str) -> str:
            return hashlib.sha256(value.encode()).hexdigest()

        def decision(number: int, case_id: str) -> str:
            decision_id = "human_decision_" + digest(f"decision-{number}")
            connection.execute(
                "INSERT INTO human_decisions(decision_id,review_case_id,proposal_id,"
                "target_fingerprint,destination,actor,outcome,"
                "selected_value_document,idempotency_digest,request_digest,"
                "occurred_at,document,connection_name,library_name,item_id,"
                "target_field_document) VALUES(?,?,?,?,'title','owner','accept',"
                "'null',?,?,0,'{}','primary','books','item','null')",
                (
                    decision_id,
                    case_id,
                    "review_proposal_" + digest(f"proposal-{number}"),
                    digest("target"),
                    digest(f"idempotency-{number}"),
                    digest(f"request-{number}"),
                ),
            )
            return decision_id

        def no_change(decision_id: str, case_id: str, origin: str) -> None:
            connection.execute(
                "INSERT INTO field_effect_no_changes(decision_id,review_case_id,"
                "report_id,connection_name,library_name,work_id,destination,"
                "target_fingerprint,target_version,origin,occurred_at,event_id) "
                "VALUES(?,?,?,'primary','books','item','title','target','1',?,0,?)",
                (
                    decision_id,
                    case_id,
                    "report_" + "0" * 64,
                    origin,
                    "event-" + decision_id,
                ),
            )

        first = decision(1, cases[0])
        decision(2, cases[0])
        no_change(first, cases[0], "human")
        no_change(decision(3, cases[1]), cases[1], "human")
        no_change(
            "automatic_decision_" + digest("automatic"), cases[0], "automatic_policy"
        )

        before = (
            "SELECT no_change.decision_id FROM field_effect_no_changes "
            "no_change JOIN human_decisions human "
            "ON human.decision_id=no_change.decision_id "
            "WHERE no_change.review_case_id=?"
        )
        results = {
            case_id: (
                set(connection.execute(before, (case_id,))),
                set(connection.execute(_CASE_NO_CHANGE_DECISIONS_SQL, (case_id,))),
            )
            for case_id in (*cases, "review_case_" + "c" * 64)
        }
        assert results == {
            cases[0]: ({(first,)}, {(first,)}),
            cases[1]: (results[cases[1]][0], results[cases[1]][0]),
            "review_case_" + "c" * 64: (set(), set()),
        }
        assert len(results[cases[1]][0]) == 1
        assert _plan(connection, _CASE_NO_CHANGE_DECISIONS_SQL, (cases[0],)) == (
            "SEARCH human USING INDEX human_decisions_case_destination "
            "(review_case_id=?)",
            "SEARCH no_change USING PRIMARY KEY (decision_id=?)",
        )
    finally:
        connection.close()


# --- The index update (#2149) ---------------------------------------------------


def _fresh_schema() -> tuple[
    list[tuple[object, ...]], dict[str, list[tuple[object, ...]]]
]:
    """A fresh schema's objects and index order under the build in force."""
    connection = sqlite3.connect(":memory:")
    try:
        schema._create_schema(connection)
        return schema_objects(connection), index_lists(connection)
    finally:
        connection.close()


def _stored(path: Path) -> tuple[object, ...]:
    connection = sqlite3.connect(path)
    try:
        return (
            schema_objects(connection),
            index_lists(connection),
            row_digests(connection),
        )
    finally:
        connection.close()


def test_an_index_update_equals_a_fresh_database(tmp_path: Path) -> None:
    """A populated store of an earlier plain-index set, updated in place,
    holds a fresh store's objects and per-table index order and the rows a
    store of this build made all along."""
    fresh = _representative_database(tmp_path / "fresh.sqlite3", works=60)
    fresh.close()
    updated = _representative_database(
        tmp_path / "updated.sqlite3", works=60, updated_in_place=True
    )
    updated.close()
    objects, order, rows = _stored(tmp_path / "updated.sqlite3")
    assert (objects, order) == _fresh_schema()
    assert rows == _stored(tmp_path / "fresh.sqlite3")[2]


def test_builds_either_side_of_an_index_change_update_each_other_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Build N+1 over build N's store, then build N over the result: each
    update equals that build's fresh schema, changes no row, and the store
    opens under that build."""

    def earlier() -> None:
        another_index_set(
            monkeypatch,
            drop=("review_cases_report", "review_preparation_work_aged_claim"),
            add=(_EARLIER_BUILD_INDEX,),
        )

    earlier()
    fixture = OwnerResponsivenessFixture(tmp_path, 12, mixed=True)
    fixture.close()
    monkeypatch.undo()
    path = fixture.database
    for build in ("later", "earlier"):
        if build == "earlier":
            earlier()
        rows = _stored(path)[2]
        connection = sqlite3.connect(path)
        try:
            assert update_in_place(connection) == {
                "review_cases",
                "review_preparation_work",
            }
        finally:
            connection.close()
        objects, order, after = _stored(path)
        assert (objects, order) == _fresh_schema(), build
        assert after == rows, build
        assert opens(path), build
        monkeypatch.undo()


def test_this_sqlite_classifies_and_pins_plain_indexes_as_the_build_does() -> None:
    """Under the SQLite running this tier, the shipped one included, both
    pins hold, so the classifier reads every index alike; and its build
    honours the index update's temporary files (#2149)."""
    assert PINNED[schema.DERIVED_VERSION][0] == derived_digest()
    assert INDEX_PINNED[max(INDEX_PINNED)][0] == plain_index_digest()
    connection = sqlite3.connect(":memory:")
    try:
        options = {row[0] for row in connection.execute("PRAGMA compile_options")}
    finally:
        connection.close()
    assert "TEMP_STORE=3" not in options, sqlite3.sqlite_version


def test_the_publish_time_cover_gate_reads_only_keyed_rows() -> None:
    """Each projection's publish-time cover check first asks whether the case
    may owe a cover answer (#2154). That gate reaches the case's lineage, the
    work's record cover row, the latest run and the outcome by key, and
    never scans a table (`human_decisions` and the other ledger tables
    included), so an ordinary projection pays only keyed reads. The keyed
    steps are pinned: without the lineage index SQLite still reports a
    `SEARCH`, by a range over the owner's answers (#2196)."""
    with tempfile.TemporaryDirectory() as directory:
        # The plans do not depend on the number of works, and 2,000 took minutes
        # to build on a hosted runner (#2196).
        connection = _representative_database(
            Path(directory) / "application.sqlite3", works=300
        )
        try:
            (case_id,) = connection.execute(
                "SELECT review_case_id FROM current_review_case_lineages "
                "WHERE item_id='item-0299'"
            ).fetchone()
            statements = _traced_selects(
                connection, lambda: cover_answer_owed(connection, case_id)
            )
            assert len(statements) == 2, statements
            steps: set[str] = set()
            for statement in statements:
                plan = _plan(connection, statement, ())
                assert plan, statement
                steps.update(plan)
                # A constant row is the episode read's COALESCE, not a table.
                assert not [
                    step
                    for step in plan
                    if step.startswith("SCAN") and step != "SCAN CONSTANT ROW"
                ], (
                    statement,
                    plan,
                )
            assert {
                "SEARCH review_case_episodes USING PRIMARY KEY (review_case_id=?)",
                "SEARCH lineage USING INDEX current_review_case_lineages_case "
                "(review_case_id=?)",
                "SEARCH record USING PRIMARY KEY (connection_name=? AND "
                "library_name=? AND item_id=? AND destination=?)",
                "SEARCH outcome USING PRIMARY KEY (answer_id=? AND "
                "review_case_id=? AND episode=?)",
            } <= steps, steps
            assert any("owner_field_answers" in sql for sql in statements)
            assert not any("human_decisions" in sql for sql in statements)
            assert cover_answer_owed(connection, case_id) is False
        finally:
            connection.close()


def test_name_variant_reads_group_in_sql_within_the_read_budget(
    tmp_path: Path,
) -> None:
    """The Names reads (#1522): one statement each, keyed by index, within
    the read budget; grouping reads no document, a works page its own rows'."""
    connection = _representative_database(
        tmp_path / "application.sqlite3", works=200, names=True
    )
    repository = SQLiteMetadataReportRepository(connection)
    try:
        narrator = _NAME_FORMS[0].format(_person(9_000))
        calls: dict[str, Callable[[], object]] = {
            "summary": repository.read_name_variant_counts,
            "authors": lambda: repository.read_name_groups(
                "primary", "books", "authors", 51, 0
            ),
            "narrators": lambda: repository.read_name_groups(
                "primary", "books", "narrators", 51, 50
            ),
            "works": lambda: repository.read_name_works(
                "primary", "books", "narrators", name_form_digest(narrator), 21, 0
            ),
        }
        results = {}
        for name, call in calls.items():
            result, steps, elapsed = _call_with_step_limit(
                connection, _READ_VM_STEP_BUDGET, call
            )
            assert steps <= _READ_VM_STEP_BUDGET, name
            assert elapsed < _READ_WALL_BUDGET_SECONDS, name
            results[name] = result
            (statement,) = _traced_selects(connection, call)
            plan = _plan(connection, statement, ())
            assert any("SEARCH nf USING PRIMARY KEY (report_id=?" in s for s in plan)
            assert not any(re.match(r"SCAN (nf|mr|facts|report|rc)\b", s) for s in plan)
            if name == "works":
                sorter, page = statement.split("page AS MATERIALIZED", 1)
                assert "document" not in sorter
                assert "report.document" in page
                assert any("SEARCH facts USING PRIMARY KEY" in s for s in plan)
            else:
                assert "document" not in statement and "json_" not in statement
        # Every four works hold four forms of one author and of one narrator.
        assert [
            (count.role, count.groups, count.works)
            for count in cast(tuple[Any, ...], results["summary"])
        ] == [("authors", 50, 200), ("narrators", 50, 200)]
        authors = cast(Any, results["authors"])
        assert (authors.total_groups, len(authors.groups)) == (50, 50)
        assert all(len(group.forms) == 4 for group in authors.groups)
        assert cast(Any, results["narrators"]).groups == ()
        works = cast(Any, results["works"])
        assert (works.form, works.total, len(works.works)) == (narrator, 1, 1)
    finally:
        repository.close()
