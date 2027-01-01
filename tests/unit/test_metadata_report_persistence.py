"""Metadata-report SQLite persistence: schema admission, binding, and
transaction boundaries.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest

import mechanical_librarian.adapters.persistence.binding as persistence_binding
import mechanical_librarian.adapters.persistence.database_creation as database_creation
import mechanical_librarian.adapters.persistence.metadata_reports as persistence_reports
import mechanical_librarian.adapters.persistence.schema as persistence_schema
from mechanical_librarian.adapters.persistence.activity_documents import (
    ActivityDocuments,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_report import (
    LedgerRebuildRequired,
    MetadataReportError,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    SCHEMA_VERSION as COVER_AUTOMATIC_DECISION_SCHEMA,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.human_decision import COVER_SELECTION_AUTHORITY_SCHEMA
from mechanical_librarian.domain.metadata_report import (
    AudioDiscoveryTitle,
    FileFacts,
    MetadataReport,
    TargetFacts,
    default_target_fields,
)
from mechanical_librarian.domain.reviewer_access import REVIEWER_ACCESS_SCHEMA
from tests.support.metadata_report_schemas import (
    PRE_2038_COVER_SELECTION_AUTHORITIES_SQL,
    PRIOR_ATTENTION_FACT_OBJECTS,
    PRIOR_ATTENTION_FACT_SOURCE_SQL,
    PRIOR_AUTOMATIC_DECISIONS_SQL,
    PRIOR_CURRENT_REVIEW_PACKAGES_SQL,
    PRIOR_FOLLOWS_HUMAN_DECISIONS_SQL,
    PRIOR_HUMAN_DECISIONS_SQL,
    PRIOR_REPORT_BROWSE_FACTS_INSERT_SQL,
    PRIOR_REPORT_BROWSE_FACTS_SQL,
    PRIOR_REVIEW_CASE_EPISODES_SQL,
    PRIOR_REVIEW_CASE_FIELD_FACTS_INSERT_SQL,
    PRIOR_REVIEW_PREPARATION_PRESENTATION_SQL,
    PRIOR_REVIEW_SCANS_SQL,
    PRIOR_REVIEW_TRANSITIONS_SQL,
    PRIOR_REVIEW_WORK_SQL,
    create_legacy_schema,
    create_prior_schema,
    forged_latin_work_report_json,
    leave_hot_journal,
    pre_2038_attention_objects,
    prior_report_browse_fact_pairs,
    set_pre_2038_schema,
    synthetic_latin_work_report,
    synthetic_reordered_work_report,
    synthetic_report,
    undo_2038_tables,
    undo_2252_field_facts,
    undo_2833_pending_retry,
)
from tests.support.report_schema_version import (
    CURRENT_REPORT_SCHEMA,
    PREVIOUS_REPORT_SCHEMA,
)


def test_publication_currentness_runs_once_before_the_writer_lock() -> None:
    with tempfile.TemporaryDirectory() as directory:
        repository = open_repository(Path(directory) / "reports.sqlite")
        calls: list[None] = []

        def currentness() -> bool:
            calls.append(None)
            return True

        try:
            repository.publish(synthetic_report(), currentness)
        finally:
            repository.close()

    assert 1 == len(calls)


def test_package_assertion_rolls_back_a_package_pointer_race() -> None:
    with tempfile.TemporaryDirectory() as directory:
        repository = open_repository(Path(directory) / "reports.sqlite")
        source = synthetic_report("Source")
        successor = synthetic_report("Successor")
        try:
            repository.publish(source, lambda: True)
            repository._connection.execute("PRAGMA ignore_check_constraints=ON")
            repository._connection.execute(
                "UPDATE current_review_packages SET outcome='hostile'"
            )
            repository._connection.execute("PRAGMA ignore_check_constraints=OFF")

            with pytest.raises(MetadataReportError, match="review package is invalid"):
                repository.publish(
                    successor,
                    lambda: True,
                    source.report_id,
                    expected_package=(
                        None,
                        source.report_id,
                        None,
                        None,
                        "report_only",
                    ),
                )

            assert source.to_json() == repository.current(
                source.target.connection,
                source.target.library,
                source.target.item,
                source.file.identity,
            )
            with pytest.raises(MetadataReportError, match="review package is invalid"):
                repository.current_review_package(
                    source.target.connection, source.target.library, source.target.item
                )
            assert (
                repository._connection.execute(
                    "SELECT report_id FROM metadata_reports WHERE report_id=?",
                    (successor.report_id,),
                ).fetchone()
                is None
            )
        finally:
            repository.close()


def test_absent_field_effect_consent_remains_a_semantic_absence() -> None:
    with tempfile.TemporaryDirectory() as directory:
        repository = open_repository(Path(directory) / "reports.sqlite")
        try:
            with pytest.raises(FieldEffectError) as raised:
                repository.current_field_effect_consent("primary", "ebooks", "title")
        finally:
            repository.close()

    assert raised.value.code == "consent"


def test_only_the_request_connection_holds_the_larger_page_cache(
    tmp_path: Path,
) -> None:
    """Browse reads stay in SQLite's cache; workers keep the default (#2116)."""
    path = tmp_path / "reports.sqlite"
    root = open_repository(path, request_cache=True)
    dependent = open_repository(path, create=False, authority=root.authority)
    try:
        sizes = [
            repository._connection.execute("PRAGMA cache_size").fetchone()[0]
            for repository in (root, dependent)
        ]
    finally:
        dependent.close()
        root.close()
    default = sqlite3.connect(":memory:").execute("PRAGMA cache_size").fetchone()[0]
    assert default != -64 * 1024
    assert sizes == [-64 * 1024, default]


def test_slow_external_currentness_does_not_hold_the_publication_lock() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        slow = open_repository(path, cross_thread=True)
        fast = open_repository(
            path,
            create=False,
            cross_thread=True,
            authority=slow.authority,
        )
        entered = threading.Event()
        release = threading.Event()
        fast_completed = threading.Event()
        errors: list[tuple[str, Exception]] = []

        def slow_currentness() -> bool:
            entered.set()
            release.wait(5)
            return True

        def publish_slow() -> None:
            try:
                slow.publish(synthetic_report("Slow title"), slow_currentness)
            except Exception as error:
                errors.append(("slow", error))

        def publish_fast() -> None:
            try:
                fast.publish(synthetic_report("Fast title"), lambda: True)
            except Exception as error:
                errors.append(("fast", error))
            finally:
                fast_completed.set()

        slow_thread = threading.Thread(target=publish_slow)
        fast_thread = threading.Thread(target=publish_fast)
        slow_thread.start()
        assert entered.wait(1)
        fast_thread.start()
        try:
            assert fast_completed.wait(1)
        finally:
            release.set()
            slow_thread.join(5)
            fast_thread.join(5)
            fast.close()
            slow.close()

        assert not slow_thread.is_alive()
        assert not fast_thread.is_alive()
        assert [name for name, _ in errors] == ["slow"]
        assert isinstance(errors[0][1], MetadataReportError)


@pytest.mark.parametrize(
    ("kind", "prepare"),
    (
        (
            "legacy v1",
            create_legacy_schema,
        ),
        (
            "previous v9",
            create_prior_schema,
        ),
        (
            "current report schema with stale proposal policy",
            lambda connection: create_prior_schema(
                connection,
                CURRENT_REPORT_SCHEMA,
                "fixed-conservative-v6",
            ),
        ),
        (
            "previous v12",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v12",
            ),
        ),
        (
            "previous v17",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v17",
            ),
        ),
        (
            "previous v18",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v18",
            ),
        ),
        (
            "previous v19",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v19",
            ),
        ),
        (
            "previous v20",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v20",
            ),
        ),
        (
            "previous v21",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v21",
            ),
        ),
        (
            "previous v22",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v22",
            ),
        ),
        (
            "immediate previous v23",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v23",
            ),
        ),
        (
            "immediate previous v24",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v24",
            ),
        ),
        (
            "previous v25",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v25",
            ),
        ),
        (
            "immediate previous v26",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v26",
            ),
        ),
        (
            "immediate previous v27",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v27",
            ),
        ),
        (
            "immediate previous v28",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v28",
            ),
        ),
        (
            "immediate previous v30",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v30",
            ),
        ),
        (
            "previous v31",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v31",
            ),
        ),
        (
            "previous v32",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v32",
            ),
        ),
        (
            "previous v33",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v33",
            ),
        ),
        (
            "immediate previous v35",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v35",
            ),
        ),
        (
            "previous v49",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v49",
            ),
        ),
        (
            "previous v50",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v50",
            ),
        ),
        (
            "previous v51",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v51",
            ),
        ),
        (
            "previous v52",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v52",
            ),
        ),
        (
            "previous v53",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v53",
            ),
        ),
        (
            "previous v54",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v54",
            ),
        ),
        (
            "previous v55",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v55",
            ),
        ),
        (
            "previous v56",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v56",
            ),
        ),
        (
            "previous v57",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v57",
            ),
        ),
        (
            "previous v58",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v58",
            ),
        ),
        (
            "previous v59",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v59",
            ),
        ),
        (
            "previous v60",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v60",
            ),
        ),
        (
            "previous v67",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v67",
            ),
        ),
        (
            "previous v71",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v71",
            ),
        ),
        (
            "previous v72",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v72",
            ),
        ),
        (
            "previous v73",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v73",
            ),
        ),
        (
            "previous v74",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v74",
            ),
        ),
        (
            "previous v75",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v75",
            ),
        ),
        (
            "previous v76",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v76",
            ),
        ),
        (
            "previous v77",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v77",
            ),
        ),
        (
            "previous v78",
            lambda connection: create_prior_schema(
                connection,
                "metadata-report-v78",
            ),
        ),
        (
            "immediate previous v79",
            lambda connection: create_prior_schema(
                connection,
                PREVIOUS_REPORT_SCHEMA,
            ),
        ),
        (
            "previous proposal policy v3",
            lambda connection: create_prior_schema(
                connection,
                CURRENT_REPORT_SCHEMA,
                "fixed-conservative-v3",
            ),
        ),
        (
            "previous proposal policy v4",
            lambda connection: create_prior_schema(
                connection,
                CURRENT_REPORT_SCHEMA,
                "fixed-conservative-v4",
            ),
        ),
        (
            "previous proposal policy v5",
            lambda connection: create_prior_schema(
                connection,
                CURRENT_REPORT_SCHEMA,
                "fixed-conservative-v5",
            ),
        ),
        (
            "immediate previous proposal policy v7",
            lambda connection: create_prior_schema(
                connection,
                CURRENT_REPORT_SCHEMA,
                "fixed-conservative-v7",
            ),
        ),
        (
            "F09k report schema",
            lambda connection: (
                connection.execute(
                    persistence_schema._REPORTS_SQL.replace(
                        "= 'metadata-report-v6'",
                        "= 'metadata-report-v5'",
                    )
                ),
                connection.execute(persistence_schema._CURRENT_SQL),
                connection.execute(persistence_schema._NO_UPDATE_SQL),
                connection.execute(persistence_schema._NO_DELETE_SQL),
            ),
        ),
        (
            "F09i document bound",
            lambda connection: (
                connection.execute(
                    persistence_schema._REPORTS_SQL.replace(
                        "BETWEEN 2 AND 2097152", "BETWEEN 2 AND 262144"
                    )
                ),
                connection.execute(persistence_schema._CURRENT_SQL),
                connection.execute(persistence_schema._NO_UPDATE_SQL),
                connection.execute(persistence_schema._NO_DELETE_SQL),
            ),
        ),
        (
            "F09j one mebibyte bound",
            lambda connection: (
                connection.execute(
                    persistence_schema._REPORTS_SQL.replace(
                        "BETWEEN 2 AND 2097152", "BETWEEN 2 AND 1048576"
                    )
                ),
                connection.execute(persistence_schema._CURRENT_SQL),
                connection.execute(persistence_schema._NO_UPDATE_SQL),
                connection.execute(persistence_schema._NO_DELETE_SQL),
            ),
        ),
        (
            "intermediate extra column",
            lambda connection: (
                connection.execute(persistence_schema._REPORTS_SQL),
                connection.execute(
                    "ALTER TABLE metadata_reports ADD COLUMN intermediate TEXT"
                ),
            ),
        ),
    ),
)
def test_legacy_and_intermediate_schemas_are_rejected_without_mutation(
    kind: str, prepare: Callable[[sqlite3.Connection], object]
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        connection = sqlite3.connect(path)
        prepare(connection)
        connection.commit()
        connection.close()
        before = path.read_bytes()
        with pytest.raises(MetadataReportError):
            open_repository(path)
        assert path.read_bytes() == before


def test_clean_database_has_exact_current_tables_and_replays() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        first = synthetic_report()
        assert repository.publish(first, lambda: True) == first.to_json()
        assert repository.publish(first, lambda: True) == first.to_json()
        second = synthetic_report("Changed title")
        repository.publish(second, lambda: True, first.report_id)
        repository.close()

        connection = sqlite3.connect(path)
        tables = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name"
        ).fetchall()
        schema_version = connection.execute(
            "SELECT schema_version FROM metadata_reports"
        ).fetchone()
        rows = connection.execute(
            "SELECT report_id FROM metadata_reports ORDER BY report_id"
        ).fetchall()
        current = connection.execute(
            "SELECT report_id FROM current_metadata_reports"
        ).fetchone()
        connection.close()
        assert tables == [
            ("automatic_cover_pointers",),
            ("automatic_cover_selections",),
            ("automatic_decisions",),
            ("automatic_description_decisions",),
            ("automatic_safety_state",),
            ("browse_fact_identity",),
            ("carry_outcomes",),
            ("change_numbers",),
            ("cover_automatic_held",),
            ("cover_consideration_events",),
            ("cover_considerations",),
            ("cover_taste_builds",),
            ("cover_taste_judgements",),
            ("cover_taste_profile_versions",),
            ("cover_taste_verdicts",),
            ("current_cover_considerations",),
            ("current_description_advice",),
            ("current_description_decisions",),
            ("current_metadata_report_lineages",),
            ("current_metadata_reports",),
            ("current_review_case_lineages",),
            ("current_review_packages",),
            ("derived_regenerations",),
            ("description_advice_attempts",),
            ("description_advice_candidates",),
            ("description_preparation_pending",),
            ("field_effect_actions",),
            ("field_effect_authorities",),
            ("field_effect_cleanups",),
            ("field_effect_consent_libraries",),
            ("field_effect_consents",),
            ("field_effect_control",),
            ("field_effect_events",),
            ("field_effect_hold_steps",),
            ("field_effect_no_changes",),
            ("field_effect_suspensions",),
            ("field_effects",),
            ("genre_answer_application_works",),
            ("genre_answer_applications",),
            ("genre_list_changes",),
            ("human_decision_events",),
            ("human_decisions",),
            ("identifier_import_events",),
            ("identifier_imports",),
            ("ledger_meta",),
            ("level_decision_notes",),
            ("level_proposal_sets",),
            ("library_visit",),
            ("metadata_policy_drafts",),
            ("metadata_policy_resolutions",),
            ("metadata_policy_state",),
            ("metadata_policy_transition_items",),
            ("metadata_policy_transitions",),
            ("metadata_report_browse_authors",),
            ("metadata_report_browse_facts",),
            ("metadata_report_cover_references",),
            ("metadata_report_genre_names",),
            ("metadata_report_media_health",),
            ("metadata_report_name_forms",),
            ("metadata_report_value_flags",),
            ("metadata_reports",),
            ("owner_answer_ordinal",),
            ("owner_authored_description_questions",),
            ("owner_authored_descriptions",),
            ("owner_cover_pointers",),
            ("owner_cover_selections",),
            ("owner_field_answers",),
            ("owner_field_events",),
            ("owner_library_edits",),
            ("owner_links",),
            ("owner_setting_secrets",),
            ("owner_settings",),
            ("proposal_set_browse_facts",),
            ("proposal_set_genre_lists",),
            ("proposal_sets",),
            ("provider_recovery_outbox",),
            ("regeneration_notice_dismissals",),
            ("regeneration_set_aside",),
            ("retained_cover_bindings",),
            ("retained_cover_listings",),
            ("retained_cover_removals",),
            ("review_attention_facts",),
            ("review_case_episodes",),
            ("review_case_field_facts",),
            ("review_case_level_offers",),
            ("review_case_level_reconciliation",),
            ("review_case_transitions",),
            ("review_cases",),
            ("review_preparation_absences",),
            ("review_preparation_connection_conditions",),
            ("review_preparation_control",),
            ("review_preparation_owner_control",),
            ("review_preparation_presentation",),
            ("review_preparation_scans",),
            ("review_preparation_work",),
            ("reviewer_access",),
            ("reviewer_access_secrets",),
            ("reviewer_open_charges",),
            ("reviewer_question_bounds",),
            ("reviewer_requests",),
            ("reviewer_service_holds",),
            ("reviewer_spending",),
            ("reviewer_spending_limit",),
            ("reviewer_spending_state",),
            ("reviewer_task_requests",),
            ("reviewer_unconfirmed_runs",),
            ("shadow_decision_outcomes",),
            ("shadow_outcome_field_facts",),
        ]
        assert len(rows) == 2
        assert schema_version == (CURRENT_REPORT_SCHEMA,)
        assert current == (second.report_id,)

        reopened = open_repository(path)
        assert reopened.get(first.report_id) == first.to_json()
        assert (
            reopened.current("primary", "ebooks", "item-1", "a" * 64)
            == second.to_json()
        )
        reopened.close()


def test_latin_work_lineages_survive_sqlite_publication_and_reopen() -> None:
    report = synthetic_latin_work_report()
    with tempfile.TemporaryDirectory() as directory:
        repository = open_repository(Path(directory) / "reports.sqlite")
        try:
            assert report.to_json() == repository.publish(report, lambda: True)
            replayed = MetadataReport.from_json(repository.get(report.report_id))
        finally:
            repository.close()

    assert replayed == report
    assert replayed.providers[0].dispatch_lineage == (
        report.providers[0].dispatch_lineage
    )
    assert replayed.providers[0].transformation_lineage == (
        report.providers[0].transformation_lineage
    )


def test_reordered_work_authors_survive_sqlite_publication_and_reopen() -> None:
    report = synthetic_reordered_work_report()
    with tempfile.TemporaryDirectory() as directory:
        repository = open_repository(Path(directory) / "reports.sqlite")
        try:
            assert report.to_json() == repository.publish(report, lambda: True)
            replayed = MetadataReport.from_json(repository.get(report.report_id))
        finally:
            repository.close()

    assert replayed == report
    assert replayed.providers[0].transformation_lineage is None


def test_sqlite_replay_rejects_latin_work_lineage_mismatch() -> None:
    report = synthetic_latin_work_report()
    forged_id, forged_json = forged_latin_work_report_json()
    with tempfile.TemporaryDirectory() as directory:
        repository = open_repository(Path(directory) / "reports.sqlite")
        try:
            repository._connection.execute(
                "INSERT INTO metadata_reports(report_id,connection_name,library_name,item_id,file_identity,content_digest,schema_version,document_digest,document) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    forged_id,
                    report.target.connection,
                    report.target.library,
                    report.target.item,
                    report.file.identity,
                    report.file.content_digest,
                    report.schema_version,
                    hashlib.sha256(forged_json.encode()).hexdigest(),
                    forged_json,
                ),
            )

            with pytest.raises(
                MetadataReportError, match="persisted report is invalid"
            ):
                repository.get(forged_id)
        finally:
            repository.close()


def test_provider_recovery_outbox_rejects_digest_corruption_on_restart() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        report = synthetic_report()
        repository.publish(report, lambda: True)
        outbox_id = persistence_schema._provider_recovery_outbox_id(
            report.target.connection,
            report.target.library,
            report.target.item,
            None,
            report.report_id,
            None,
            None,
            "report_only",
        )
        repository._connection.execute(
            "INSERT INTO provider_recovery_outbox(outbox_id,connection_name,"
            "library_name,item_id,proposal_set_id,report_id,review_case_id,"
            "checkpoint,outcome,created_at,delivered_at) "
            "VALUES(?,?,?,?,NULL,?,NULL,NULL,'report_only',1,NULL)",
            (
                outbox_id,
                report.target.connection,
                report.target.library,
                report.target.item,
                report.report_id,
            ),
        )
        repository._connection.commit()
        repository.close()
        open_repository(path).close()

        connection = sqlite3.connect(path)
        connection.execute(
            "UPDATE provider_recovery_outbox SET outbox_id=?",
            ("recovery_outbox_" + "0" * 64,),
        )
        connection.commit()
        connection.close()
        with pytest.raises(MetadataReportError, match="outbox"):
            open_repository(path)


def test_same_candidate_replay_converges_after_a_stale_null_baseline() -> None:
    with tempfile.TemporaryDirectory() as directory:
        repository = open_repository(Path(directory) / "reports.sqlite")
        report = synthetic_report()
        repository.publish(report, lambda: True)
        assert (
            repository.publish(report, lambda: True, expected_current=None)
            == report.to_json()
        )
        changed = synthetic_report("Changed title")
        with pytest.raises(MetadataReportError, match="current report changed"):
            repository.publish(changed, lambda: True, expected_current=None)
        repository.close()


def test_preexisting_unknown_database_is_rejected_without_change() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "old.sqlite"
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE legacy(value TEXT)")
        connection.commit()
        connection.close()
        before = path.read_bytes()
        with pytest.raises(MetadataReportError):
            open_repository(path)
        assert path.read_bytes() == before


@pytest.mark.parametrize("populated", (False, True), ids=("empty", "populated"))
def test_the_dd568e2_episode_and_follows_schema_is_rejected_without_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, populated: bool
) -> None:
    """A store from dd568e2 floored an episode by field effect row and
    admitted `follows` on a keep only: it needs a clean rebuild and is
    refused before anything is written (ADR-0013, #1973)."""
    from tests.support.policy_impact_cases import _case_report

    path = tmp_path / "prior-episodes.sqlite"
    with monkeypatch.context() as prior:
        set_pre_2038_schema(prior)
        prior.setattr(
            persistence_schema,
            "_REVIEW_CASE_EPISODES_SQL",
            PRIOR_REVIEW_CASE_EPISODES_SQL,
        )
        prior.setattr(
            persistence_schema,
            "_HUMAN_DECISIONS_SQL",
            PRIOR_FOLLOWS_HUMAN_DECISIONS_SQL,
        )
        repository = open_repository(path)
        if populated:
            repository.publish(_case_report(1), lambda: True)
        undo_2038_tables(repository._connection)
        repository.close()
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        open_repository(path, create=False)
    assert path.read_bytes() == before


def test_prior_shadow_outcome_schema_is_rejected_without_change(tmp_path, monkeypatch):
    from contextlib import closing

    from mechanical_librarian.adapters.persistence import schema

    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures/shadow-outcome-v9.json").read_text()
    )
    assert fixture["source_sha"] == "08ae544e20ea79037f7e4a1d5f66b482554ed1dc"
    cover_fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures/cover-authority-v2.json").read_text()
    )
    path = tmp_path / "prior-shadow.sqlite"
    predecessor = json.loads(
        (
            Path(__file__).parents[1]
            / "support/proposal_predecessors/fixed-conservative-v32.json"
        ).read_text()
    )
    with monkeypatch.context() as old:
        set_pre_2038_schema(old)
        old.setattr(
            persistence_schema,
            "_COVER_CONSIDERATIONS_SQL",
            json.loads(
                (
                    Path(__file__).parents[1]
                    / "fixtures/cover-consideration-embedded-report.json"
                ).read_text()
            )["cover_considerations_sql"],
        )
        old.setattr(
            persistence_schema, "_PROPOSAL_SETS_SQL", predecessor["proposal_sets_ddl"]
        )
        # The producer predates #1245's report discriminator.
        old.setattr(
            persistence_schema,
            "_REPORTS_SQL",
            persistence_schema._REPORTS_SQL.replace(
                f"= '{CURRENT_REPORT_SCHEMA}'", "= 'metadata-report-v49'"
            ),
        )
        # Reconstruct the frozen producer's reviewer table too; never update
        # its historical inventory digest to the current schema.
        old.setattr(
            schema,
            "_REVIEWER_ACCESS_SQL",
            "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1),revision INTEGER NOT NULL CHECK(revision>=1),document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 262144))",
        )
        old.setattr(
            schema,
            "_SHADOW_DECISION_OUTCOMES_SQL",
            fixture["shadow_decision_outcomes_sql"],
        )
        old.setattr(
            schema,
            "_REVIEW_CASE_FIELD_FACTS_INSERT_SQL",
            PRIOR_REVIEW_CASE_FIELD_FACTS_INSERT_SQL,
        )
        old.setattr(schema, "_HUMAN_DECISIONS_SQL", PRIOR_HUMAN_DECISIONS_SQL)
        old.setattr(schema, "_REVIEW_TRANSITIONS_SQL", PRIOR_REVIEW_TRANSITIONS_SQL)
        old.setattr(schema, "_AUTOMATIC_DECISIONS_SQL", PRIOR_AUTOMATIC_DECISIONS_SQL)
        old.setattr(
            schema,
            "_REVIEW_PREPARATION_PRESENTATION_SQL",
            PRIOR_REVIEW_PREPARATION_PRESENTATION_SQL,
        )
        old.setattr(schema, "_ATTENTION_FACT_OBJECTS", PRIOR_ATTENTION_FACT_OBJECTS)
        old.setattr(
            schema, "_ATTENTION_FACT_SOURCE_SQL", PRIOR_ATTENTION_FACT_SOURCE_SQL
        )
        old.setattr(schema, "_REVIEW_WORK_SQL", PRIOR_REVIEW_WORK_SQL)
        old.setattr(schema, "_REVIEW_SCANS_SQL", PRIOR_REVIEW_SCANS_SQL)
        old.setattr(
            schema, "_CURRENT_REVIEW_PACKAGES_SQL", PRIOR_CURRENT_REVIEW_PACKAGES_SQL
        )
        old.setattr(schema, "_PACKAGE_POSITION_OBJECTS", ())
        with closing(open_repository(path)) as repository:
            undo_2038_tables(
                repository._connection, cover_fixture["cover_selection_authorities_sql"]
            )
            # The producer predates #1199's report browse facts, #1202's
            # history indexes, #1204's indexes, #1211's case indexes, #1232's
            # attention facts, #1363's retained cover tables and #1355's
            # level storage.
            repository._connection.executescript(
                "".join(
                    f"DROP {kind.upper()} {name};"
                    for kind, name, _ in reversed(
                        pre_2038_attention_objects(
                            persistence_schema._ATTENTION_FACT_OBJECTS
                        )
                    )
                )
                + "DROP TABLE retained_cover_listings;"
                "DROP TABLE retained_cover_removals;"
                "DROP TABLE retained_cover_bindings;"
                "DROP TABLE cover_automatic_held;"
                "DROP TABLE cover_taste_verdicts;"
                "DROP TABLE cover_taste_judgements;"
                "DROP TABLE cover_taste_profile_versions;"
                "DROP TABLE cover_taste_builds;"
                "DROP TABLE reviewer_task_requests;"
                "DROP TABLE reviewer_spending;"
                "DROP TABLE reviewer_spending_limit;"
                "DROP TABLE reviewer_spending_state;"
                "DROP TABLE reviewer_question_bounds;"
                "DROP TABLE reviewer_unconfirmed_runs;"
                "DROP TABLE reviewer_open_charges;"
                "DROP TABLE reviewer_service_holds;"
                "DROP TABLE library_visit;"
                "DROP VIEW current_owner_links;"
                "DROP TABLE owner_links;"
                "DROP TABLE identifier_import_events;"
                "DROP TABLE identifier_imports;"
                "DROP TRIGGER metadata_reports_project_browse_facts;"
                "DROP TABLE metadata_report_browse_authors;"
                "DROP TABLE metadata_report_value_flags;"
                "DROP TABLE metadata_report_name_forms;"
                "DROP TABLE metadata_report_media_health;"
                "DROP TABLE metadata_report_genre_names;"
                "DROP TABLE metadata_report_browse_facts;"
                "DROP TRIGGER proposal_sets_project_browse_facts;"
                "DROP TABLE proposal_set_browse_facts;"
                "DROP TABLE proposal_set_genre_lists;"
                "DROP TABLE browse_fact_identity;"
                "DROP INDEX human_decisions_case_destination;"
                "DROP INDEX metadata_policy_resolutions_resolved;"
                "DROP INDEX field_effects_decision;"
                "DROP INDEX field_effects_companion_decision;"
                "DROP INDEX field_effects_ready;"
                "DROP INDEX field_effects_waiting;"
                "DROP INDEX field_effects_target;"
                "DROP INDEX description_decisions_case;"
                "DROP INDEX current_review_case_lineages_case;"
                "DROP INDEX current_review_packages_case;"
                "DROP INDEX review_cases_listing;"
                "DROP INDEX cover_considerations_case;"
                "DROP INDEX cover_considerations_currentness;"
                "DROP INDEX cover_consideration_events_consideration_kind;"
                "DROP INDEX description_advice_candidates_attempt;"
                "DROP TABLE review_case_episodes;"
                "DROP TABLE review_case_level_offers;"
                "DROP TABLE level_decision_notes;"
                "DROP TABLE level_proposal_sets;"
                "DROP TABLE review_case_level_reconciliation;"
                "ALTER TABLE review_preparation_control DROP COLUMN work_identity_level;"
            )
            undo_2252_field_facts(repository._connection)
            undo_2833_pending_retry(repository._connection)
            rows = repository._connection.execute(
                "SELECT type,name,sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name"
            ).fetchall()
            assert len(rows) == 104
            assert (
                hashlib.sha256(
                    json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
                ).hexdigest()
                == fixture["schema_inventory_sha256"]
            )
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        open_repository(path, create=False)
    assert before == path.read_bytes()


def test_preview_digest_requires_exact_report_binding() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        artifact = CoverArtifact.create(b"source", b"preview", "image/png", 1, 1)
        source = CoverSource(
            cover_source_id(CoverSourceKind.EPUB, "cover"),
            CoverSourceKind.EPUB,
            CoverSourceState.RETRIEVED,
            artifact,
        )
        report = synthetic_report()
        report = MetadataReport.create(
            target=report.target,
            file=report.file,
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=report.providers,
            cover_sources=(source,),
        )
        repository = open_repository(path)
        repository.publish(report, lambda: True)
        assert artifact.preview_digest == repository.preview_digest(
            report.report_id, artifact.artifact_id, artifact.preview_variant
        )
        assert repository.artifact_is_referenced(artifact.original_digest)
        repository._connection.execute(
            "DROP TRIGGER metadata_report_cover_references_no_delete"
        )
        repository._connection.execute(
            "DELETE FROM metadata_report_cover_references WHERE report_id=?",
            (report.report_id,),
        )
        with pytest.raises(MetadataReportError, match="cover references"):
            repository.artifact_is_referenced(artifact.original_digest)
        with pytest.raises(MetadataReportError):
            repository.preview_digest(
                report.report_id, "cover_" + "0" * 64, artifact.preview_variant
            )
        repository.close()


def test_corrupt_document_and_envelope_disagreement_fail_closed() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        report = synthetic_report()
        repository.publish(report, lambda: True)
        repository._connection.execute("DROP TRIGGER metadata_reports_no_update")
        repository._connection.execute("UPDATE metadata_reports SET document='{}'")
        with pytest.raises(MetadataReportError):
            repository.get(report.report_id)
        repository._connection.execute(
            "UPDATE metadata_reports SET document=?,document_digest=?",
            (report.to_json(), hashlib.sha256(report.to_json().encode()).hexdigest()),
        )
        repository._connection.execute(
            "UPDATE metadata_reports SET connection_name='other'"
        )
        with pytest.raises(MetadataReportError):
            repository.get(report.report_id)
        unsafe = json.loads(report.to_json())
        unsafe["local"]["claims"][0]["canonical"] = "/Users/private/title"
        document = json.dumps(
            unsafe, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        repository._connection.execute(
            "UPDATE metadata_reports SET connection_name=?,document=?,document_digest=?",
            ("primary", document, hashlib.sha256(document.encode()).hexdigest()),
        )
        with pytest.raises(MetadataReportError):
            repository.get(report.report_id)
        repository.close()


@pytest.mark.parametrize(
    "statement",
    (
        "CREATE VIEW unexpected_view AS SELECT report_id FROM metadata_reports",
        "CREATE INDEX unexpected_index ON metadata_reports(connection_name)",
    ),
    ids=("view", "index"),
)
def test_existing_schema_rejects_unexpected_objects_without_mutation(
    statement: str,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        repository.publish(synthetic_report(), lambda: True)
        repository.close()
        connection = sqlite3.connect(path)
        connection.execute(statement)
        connection.commit()
        expected_objects = connection.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name"
        ).fetchall()
        expected_counts = connection.execute(
            "SELECT (SELECT COUNT(*) FROM metadata_reports),(SELECT COUNT(*) FROM current_metadata_reports)"
        ).fetchone()
        connection.close()
        before = path.read_bytes()
        with pytest.raises(MetadataReportError):
            open_repository(path)
        assert path.read_bytes() == before
        connection = sqlite3.connect(path)
        assert (
            connection.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name"
            ).fetchall()
            == expected_objects
        )
        assert (
            connection.execute(
                "SELECT (SELECT COUNT(*) FROM metadata_reports),(SELECT COUNT(*) FROM current_metadata_reports)"
            ).fetchone()
            == expected_counts
        )
        connection.close()


def test_candidate_cleanup_ignores_unrelated_malformed_history() -> None:
    with tempfile.TemporaryDirectory() as directory:
        repository = open_repository(Path(directory) / "reports.sqlite")
        report = synthetic_report()
        repository.publish(report, lambda: True)
        repository._connection.execute("DROP TRIGGER metadata_reports_no_update")
        repository._connection.execute(
            "UPDATE metadata_reports SET document='{}',document_digest=? WHERE report_id=?",
            (hashlib.sha256(b"{}").hexdigest(), report.report_id),
        )
        assert not repository.artifact_is_referenced("0" * 64)
        repository.close()


# `sqlite_sequence` is not here: the package positions' AUTOINCREMENT puts it in
# the exact schema (#1351).
@pytest.mark.parametrize(
    "kind",
    ("analyze", "arbitrary"),
)
def test_existing_schema_rejects_persistent_sqlite_master_system_objects_without_mutation(
    kind: str,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        repository.publish(synthetic_report(), lambda: True)
        repository.close()
        connection = sqlite3.connect(path)
        if kind == "analyze":
            connection.execute("ANALYZE")
        else:
            connection.execute("CREATE TABLE fixture_extra(value TEXT)")
            connection.execute("PRAGMA writable_schema=ON")
            connection.execute(
                "UPDATE sqlite_master SET name='sqlite_fixture_extra',tbl_name='sqlite_fixture_extra',sql='CREATE TABLE sqlite_fixture_extra(value TEXT)' WHERE name='fixture_extra'"
            )
            connection.execute("PRAGMA writable_schema=OFF")
        connection.commit()
        expected_objects = connection.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
        ).fetchall()
        expected_counts = connection.execute(
            "SELECT (SELECT COUNT(*) FROM metadata_reports),(SELECT COUNT(*) FROM current_metadata_reports)"
        ).fetchone()
        connection.close()
        before = path.read_bytes()
        with pytest.raises(MetadataReportError):
            open_repository(path)
        assert path.read_bytes() == before
        connection = sqlite3.connect(path)
        assert (
            connection.execute(
                "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
            ).fetchall()
            == expected_objects
        )
        assert (
            connection.execute(
                "SELECT (SELECT COUNT(*) FROM metadata_reports),(SELECT COUNT(*) FROM current_metadata_reports)"
            ).fetchone()
            == expected_counts
        )
        connection.close()


def test_exact_schema_isolates_unselected_history_and_validates_selected_rows_and_pointers() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        primary = synthetic_report()
        other = MetadataReport.create(
            target=TargetFacts(
                "secondary", "ebooks", "item-2", default_target_fields("Other title")
            ),
            file=FileFacts(0, "c" * 64, "d" * 64),
            local_claims=(),
            local_reasons=("no_opening_claims",),
            providers=(),
        )
        repository.publish(primary, lambda: True)
        repository.publish(other, lambda: True)
        repository.close()
        connection = sqlite3.connect(path)
        connection.execute("DROP TRIGGER metadata_reports_no_update")
        # `other` is a current Library row, so its browse facts are checked at
        # open (#1199): this edit keeps them, and a fact-changing one refuses
        # open. Historical isolation is in
        # test_unselected_historical_report_tamper_does_not_block_open.
        payload = json.loads(other.to_json())
        del payload["field_results"]
        document = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        connection.execute(
            "UPDATE metadata_reports SET document=?,document_digest=? WHERE report_id=?",
            (document, hashlib.sha256(document.encode()).hexdigest(), other.report_id),
        )
        connection.execute(persistence_schema._NO_UPDATE_SQL)
        connection.commit()
        connection.close()
        repository = open_repository(path)
        assert repository.get(primary.report_id) == primary.to_json()
        with pytest.raises(MetadataReportError):
            repository.get(other.report_id)
        repository.close()


def _tamper_report_document(path: Path, report_id: str, document: str) -> None:
    connection = sqlite3.connect(path)
    connection.execute("DROP TRIGGER metadata_reports_no_update")
    connection.execute(
        "UPDATE metadata_reports SET document=?,document_digest=? WHERE report_id=?",
        (document, hashlib.sha256(document.encode()).hexdigest(), report_id),
    )
    connection.execute(persistence_schema._NO_UPDATE_SQL)
    connection.commit()
    connection.close()


@pytest.mark.parametrize("document", ["{}", "not json"])
def test_unselected_historical_report_tamper_does_not_block_open(document: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        historical = synthetic_report()
        successor = synthetic_report("Successor")
        repository.publish(historical, lambda: True)
        repository.publish(successor, lambda: True, historical.report_id)
        repository.close()
        _tamper_report_document(path, historical.report_id, document)
        repository = open_repository(path)
        assert repository.get(successor.report_id) == successor.to_json()
        with pytest.raises(MetadataReportError):
            repository.get(historical.report_id)
        repository.close()


def test_participating_report_fact_tamper_refuses_open() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        current = synthetic_report()
        repository.publish(current, lambda: True)
        repository.close()
        _tamper_report_document(path, current.report_id, "{}")
        with pytest.raises(
            MetadataReportError, match="^database is unavailable or incompatible$"
        ):
            open_repository(path)


def test_selected_corrupt_pointer_blocks_only_its_publication_without_mutation() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        primary = synthetic_report()
        other = MetadataReport.create(
            target=TargetFacts(
                "secondary", "ebooks", "item-2", default_target_fields("Other title")
            ),
            file=FileFacts(0, "c" * 64, "d" * 64),
            local_claims=(),
            local_reasons=("no_opening_claims",),
            providers=(),
        )
        repository.publish(primary, lambda: True)
        repository.publish(other, lambda: True)
        repository.close()
        connection = sqlite3.connect(path)
        connection.execute(
            "UPDATE current_metadata_reports SET report_id=? WHERE connection_name=? AND library_name=? AND item_id=? AND file_identity=?",
            (
                other.report_id,
                primary.target.connection,
                primary.target.library,
                primary.target.item,
                primary.file.identity,
            ),
        )
        connection.commit()
        connection.close()
        before = path.read_bytes()
        repository = open_repository(path)
        assert (
            repository.current(
                other.target.connection,
                other.target.library,
                other.target.item,
                other.file.identity,
            )
            == other.to_json()
        )
        successor = synthetic_report("Successor")
        with pytest.raises(MetadataReportError):
            repository.publish(successor, lambda: True)
        repository.close()
        assert path.read_bytes() == before


def test_pointer_failure_rolls_back_new_report() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        repository._connection.execute(
            "CREATE TRIGGER fail_pointer BEFORE INSERT ON current_metadata_reports BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END"
        )
        with pytest.raises(MetadataReportError):
            repository.publish(synthetic_report(), lambda: True)
        assert repository._connection.execute(
            "SELECT COUNT(*) FROM metadata_reports"
        ).fetchone() == (0,)
        repository.close()


def test_external_precondition_failure_precedes_report_transaction() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        calls: list[bool] = []
        with pytest.raises(MetadataReportError):
            repository.publish(
                synthetic_report(),
                lambda: calls.append(repository._connection.in_transaction) or False,  # type: ignore[func-returns-value]  # reason: `append(...) or False` deliberately records the transaction state and still yields the currentness verdict.
            )
        assert calls == [False]
        assert repository._connection.execute(
            "SELECT COUNT(*) FROM metadata_reports"
        ).fetchone() == (0,)
        assert repository._connection.execute(
            "SELECT COUNT(*) FROM current_metadata_reports"
        ).fetchone() == (0,)
        repository.close()


def test_wal_incompatible_database_is_rejected_byte_for_byte_before_mutation() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "other.sqlite"
        connection = sqlite3.connect(path)
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        connection.execute("CREATE TABLE legacy(value TEXT)")
        connection.commit()
        connection.close()
        before = {value.name: value.read_bytes() for value in root.iterdir()}
        with pytest.raises(MetadataReportError):
            open_repository(path)
        after = {value.name: value.read_bytes() for value in root.iterdir()}
        assert after == before


def test_incompatible_hot_journal_is_rejected_and_preserved_byte_for_byte() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "other.sqlite"
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("CREATE TABLE legacy(value TEXT)")
        connection.execute("INSERT INTO legacy VALUES('original')")
        connection.commit()
        connection.close()
        journal = leave_hot_journal(path)
        before = {
            path.name: path.read_bytes(),
            journal.name: journal.read_bytes(),
        }
        with pytest.raises(MetadataReportError):
            open_repository(path)
        after = {
            path.name: path.read_bytes(),
            journal.name: journal.read_bytes(),
        }
        assert after == before


def test_path_swap_to_symlink_cannot_bind_or_write_alternate_database() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "reports.sqlite"
        repository = open_repository(path)
        repository.close()
        original = root / "original.sqlite"
        alternate = root / "alternate.sqlite"
        connection = sqlite3.connect(alternate)
        connection.execute("CREATE TABLE alternate(value TEXT)")
        connection.commit()
        connection.close()
        alternate_before = alternate.read_bytes()
        real_connect = sqlite3.connect
        calls = 0

        def swapping_connect(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                path.rename(original)
                path.symlink_to(alternate)
            return real_connect(*args, **kwargs)

        try:
            with (
                patch.object(
                    persistence_schema.sqlite3,
                    "connect",
                    side_effect=swapping_connect,
                ),
                pytest.raises(MetadataReportError),
            ):
                open_repository(path)
        finally:
            if path.is_symlink():
                path.unlink()
            if original.exists():
                original.rename(path)
        assert alternate.read_bytes() == alternate_before


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_double_path_swap_cannot_hide_the_alternate_sqlite_connection() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "reports.sqlite"
        repository = open_repository(path)
        repository.close()
        alternate = root / "alternate.sqlite"
        alternate_repository = open_repository(alternate)
        alternate_repository.close()
        original = root / "original.sqlite"
        alternate_before = alternate.read_bytes()
        real_connect = sqlite3.connect
        calls = 0

        def double_swapping_connect(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls != 2:
                return real_connect(*args, **kwargs)
            path.rename(original)
            path.symlink_to(alternate)
            connection = real_connect(*args, **kwargs)
            path.unlink()
            original.rename(path)
            return connection

        try:
            with patch.object(
                persistence_schema.sqlite3,
                "connect",
                side_effect=double_swapping_connect,
            ):
                safely_bound = open_repository(path)
                safely_bound.close()
        finally:
            if path.is_symlink():
                path.unlink()
            if original.exists():
                if path.exists():
                    path.unlink()
                original.rename(path)
        assert alternate.read_bytes() == alternate_before


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_linux_descriptor_binding_refuses_competing_root_and_reopens_after_close() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "reports.sqlite"
        repository = open_repository(path)
        aliases = tuple(
            value.name
            for value in root.iterdir()
            if value.name.startswith(".metadata-report-binding-")
        )
        assert len(aliases) == 1
        report = synthetic_report()
        repository.publish(report, lambda: True)
        competing_open_started = time.monotonic()
        with pytest.raises(MetadataReportError):
            open_repository(path)
        assert time.monotonic() - competing_open_started < 1
        assert repository.get(report.report_id) == report.to_json()
        repository.close()
        assert (
            tuple(
                value.name
                for value in root.iterdir()
                if value.name.startswith(".metadata-report-binding-")
            )
            == ()
        )
        reopened = open_repository(path)
        assert reopened.get(report.report_id) == report.to_json()
        reopened.close()
        assert tuple(value.name for value in root.iterdir()) == ("reports.sqlite",)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_linux_descriptor_reuse_during_journal_churn_keeps_bound_open_available() -> (
    None
):
    """A journal-close may reuse a descriptor number held before SQLite opens."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        repository.close()
        descriptor = os.open(path, os.O_RDONLY)
        churned_descriptor = os.open(path, os.O_RDONLY)
        connection = None
        try:
            # A journal descriptor may close between the connection proof's
            # setup and SQLite opening its exact database descriptor.
            connection = persistence_binding._connect_bound(
                path,
                descriptor,
                lambda: os.close(churned_descriptor),
            )
            assert connection.execute("PRAGMA database_list").fetchone()[1:] == (
                "main",
                str(path.absolute()),
            )
        finally:
            if connection is not None:
                connection.close()
            os.close(descriptor)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_linux_raced_configured_hot_journal_cannot_control_alias_open() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "reports.sqlite"
        repository = open_repository(path)
        repository.close()
        real_connect = sqlite3.connect
        raced: dict[str, bytes] = {}
        observed_uris: list[str] = []

        def racing_connect(database, *args, **kwargs):
            observed_uris.append(str(database))
            if len(observed_uris) == 2:
                journal = leave_hot_journal(path)
                raced["main"] = path.read_bytes()
                raced["journal"] = journal.read_bytes()
            return real_connect(database, *args, **kwargs)

        with (
            patch.object(
                persistence_schema.sqlite3,
                "connect",
                side_effect=racing_connect,
            ),
            pytest.raises(MetadataReportError),
        ):
            open_repository(path)
        journal = Path(f"{path}-journal")
        assert len(observed_uris) == 2
        assert "/proc/self/fd/" in observed_uris[1]
        assert ".metadata-report-binding-" in observed_uris[1]
        assert str(path.absolute()) not in observed_uris[1]
        assert path.read_bytes() == raced["main"]
        assert journal.read_bytes() == raced["journal"]
        assert set(value.name for value in root.iterdir()) == {
            "reports.sqlite",
            "reports.sqlite-journal",
        }


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_linux_publication_requires_configured_sidecars_to_remain_absent() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        path = root / "reports.sqlite"
        repository = open_repository(path)
        sidecar = Path(f"{path}-journal")
        sidecar.write_bytes(b"configured-path-race")
        with pytest.raises(MetadataReportError):
            repository.publish(synthetic_report(), lambda: True)
        assert repository._connection.execute(
            "SELECT COUNT(*) FROM metadata_reports"
        ).fetchone() == (0,)
        repository.close()
        assert sidecar.read_bytes() == b"configured-path-race"
        assert set(value.name for value in root.iterdir()) == {
            "reports.sqlite",
            "reports.sqlite-journal",
        }


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_linux_parent_replacement_at_final_precommit_check_rolls_back() -> None:
    with tempfile.TemporaryDirectory() as directory:
        outer = Path(directory) / "outer"
        outer.mkdir(mode=0o700)
        live = outer / "live"
        live.mkdir(mode=0o700)
        path = live / "reports.sqlite"
        repository = open_repository(path)
        original_bytes = path.read_bytes()
        displaced = outer / "displaced"
        replacement_bytes = b"replacement-database"
        binding = repository._binding
        assert binding is not None
        require_current = binding.require_current
        calls = 0

        def replace_parent_at_final_check() -> None:
            nonlocal calls
            calls += 1
            if calls == 2:
                live.rename(displaced)
                live.mkdir(mode=0o700)
                path.write_bytes(replacement_bytes)
            require_current()

        with (
            patch.object(
                binding,
                "require_current",
                side_effect=replace_parent_at_final_check,
            ),
            pytest.raises(MetadataReportError),
        ):
            repository.publish(synthetic_report(), lambda: True)
        assert calls == 2
        assert repository._connection.execute(
            "SELECT COUNT(*) FROM metadata_reports"
        ).fetchone() == (0,)
        assert repository._connection.execute(
            "SELECT COUNT(*) FROM current_metadata_reports"
        ).fetchone() == (0,)
        assert (displaced / "reports.sqlite").read_bytes() == original_bytes
        assert path.read_bytes() == replacement_bytes
        repository.close()
        assert tuple(value.name for value in displaced.iterdir()) == ("reports.sqlite",)
        with pytest.raises(MetadataReportError):
            open_repository(path)
        assert path.read_bytes() == replacement_bytes

        path.unlink()
        live.rmdir()
        displaced.rename(live)
        reopened = open_repository(path)
        with pytest.raises(MetadataReportError):
            reopened.get(synthetic_report().report_id)
        reopened.close()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_linux_database_authority_allows_same_process_derived_connection() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        owner = open_repository(path)
        derived = open_repository(
            path,
            create=False,
            authority=owner.authority,
        )
        derived.publish(synthetic_report(), lambda: True)
        assert derived.get(synthetic_report().report_id) == synthetic_report().to_json()
        derived.close()
        owner.close()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_linux_outer_control_keeps_successor_valid_after_predecessor_close() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        control = open_repository(path)
        authority = control.authority
        predecessor = open_repository(path, authority=authority)
        successor = open_repository(path, authority=authority)
        predecessor.close()
        successor.publish(synthetic_report(), lambda: True)
        assert (
            successor.get(synthetic_report().report_id) == synthetic_report().to_json()
        )
        successor.close()
        control.close()
        with pytest.raises(MetadataReportError, match="database authority changed"):
            open_repository(path, authority=authority)


def test_existing_database_runs_full_schema_validation_once_before_writable_use() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        repository.close()
        validate = persistence_schema._validate_schema
        with (
            patch.object(
                persistence_schema, "_validate_schema", wraps=validate
            ) as read,
            patch.object(
                persistence_reports, "_validate_schema", wraps=validate
            ) as write,
        ):
            reopened = open_repository(path, create=False)
        reopened.close()
    assert read.call_count + write.call_count == 1


def test_foreign_key_corruption_stops_before_writable_connection() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        repository.close()
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO current_metadata_reports "
            "(connection_name,library_name,item_id,file_identity,report_id) "
            "VALUES ('primary','fiction','item','file','missing-report')"
        )
        connection.commit()
        connection.close()
        with patch.object(persistence_reports, "_connect_bound") as writable:
            with pytest.raises(MetadataReportError):
                open_repository(path, create=False)
    writable.assert_not_called()


def test_integrity_failure_stops_before_writable_connection() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        repository.close()
        validated = sqlite3.connect(
            f"file:{path.absolute()}?mode=ro", uri=True, isolation_level=None
        )
        execute = validated.execute

        def fail_integrity(statement: str):
            if statement == "PRAGMA integrity_check":
                result = Mock()
                result.fetchone.return_value = ("database disk image is malformed",)
                return result
            return execute(statement)

        validation_connection = Mock(wraps=validated)
        validation_connection.execute.side_effect = fail_integrity
        validation_connection.close.side_effect = validated.close
        with (
            patch.object(
                persistence_schema.sqlite3,
                "connect",
                return_value=validation_connection,
            ),
            patch.object(persistence_reports, "_connect_bound") as writable,
        ):
            with pytest.raises(MetadataReportError):
                open_repository(path, create=False)
    writable.assert_not_called()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_derived_connections_borrow_the_live_authoritys_schema_validation() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        owner = open_repository(path)
        validate = persistence_schema._validate_schema
        with (
            patch.object(
                persistence_schema, "_validate_schema", wraps=validate
            ) as read,
            patch.object(
                persistence_reports, "_validate_schema", wraps=validate
            ) as write,
        ):
            for _ in range(8):
                derived = open_repository(
                    path,
                    create=False,
                    authority=owner.authority,
                )
                derived.close()
        owner.close()
    assert read.call_count + write.call_count == 0


def test_dependent_open_borrows_a_root_that_is_mid_transaction() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        root = open_repository(path)
        root._connection.execute("BEGIN IMMEDIATE")
        root._connection.execute(
            "UPDATE review_preparation_owner_control SET paused=1 WHERE singleton=1"
        )
        if not sys.platform.startswith("linux"):
            # Off Linux the rollback journal sits beside the configured name,
            # so it is exactly the sidecar a dependent open has to read as the
            # root's open transaction. The Linux private alias absorbs it.
            assert Path(f"{path}-journal").is_file()
        validate = persistence_schema._validate_schema
        try:
            with (
                patch.object(
                    persistence_schema, "_validate_schema", wraps=validate
                ) as read,
                patch.object(
                    persistence_reports, "_validate_schema", wraps=validate
                ) as write,
            ):
                for _ in range(8):
                    dependent = open_repository(
                        path, create=False, authority=root.authority
                    )
                    dependent.close()
        finally:
            root._connection.execute("ROLLBACK")
            root.close()
    assert read.call_count + write.call_count == 0


def test_portable_dependent_open_requires_the_authoritys_configured_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A portable authority cannot lend one database's journal namespace to an alias."""
    monkeypatch.setattr(persistence_reports.sys, "platform", "portable-test")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        configured = root / "configured.sqlite"
        alias = root / "alias.sqlite"
        owner = open_repository(configured)
        authority = owner.authority
        assert type(authority) is persistence_binding._PortableDatabaseAuthority
        owner._connection.execute("BEGIN IMMEDIATE")
        owner._connection.execute(
            "UPDATE review_preparation_owner_control SET paused=1 WHERE singleton=1"
        )
        try:
            assert Path(f"{configured}-journal").is_file()
            dependent = open_repository(configured, create=False, authority=authority)
            dependent.close()
            os.link(configured, alias)
            before = alias.read_bytes()
            with (
                patch.object(
                    persistence_schema.sqlite3,
                    "connect",
                    side_effect=AssertionError("alias must fail before connecting"),
                ),
                pytest.raises(MetadataReportError, match="database authority changed"),
            ):
                open_repository(alias, create=False, authority=authority)
            assert alias.read_bytes() == before
        finally:
            owner._connection.execute("ROLLBACK")
            owner.close()


def test_dependent_opens_continue_while_a_writer_thread_churns_journals() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        root = open_repository(path)
        authority = root.authority
        assert authority is not None
        finished = threading.Event()
        writer_failures: list[BaseException] = []
        counts: dict[str, int] = {}

        def churn() -> None:
            writer = None
            try:
                writer = open_repository(path, create=False, authority=authority)
                for updated_at in range(40):
                    writer._connection.execute("BEGIN IMMEDIATE")
                    writer._connection.execute(
                        "UPDATE review_preparation_control "
                        "SET updated_at=? WHERE singleton=1",
                        (updated_at,),
                    )
                    writer._connection.execute("COMMIT")
            except BaseException as error:
                writer_failures.append(error)
            finally:
                finished.set()
                if writer is not None:
                    writer.close()

        writer_thread = threading.Thread(target=churn)
        writer_thread.start()
        deadline = time.monotonic() + 20
        try:
            while True:
                try:
                    reader = open_repository(path, create=False, authority=authority)
                    reader.close()
                    counts["ok"] = counts.get("ok", 0) + 1
                except MetadataReportError as error:
                    counts[str(error)] = counts.get(str(error), 0) + 1
                if finished.is_set() or time.monotonic() > deadline:
                    break
        finally:
            writer_thread.join(20)
            root.close()
    assert [] == writer_failures
    assert ["ok"] == sorted(counts)
    assert counts["ok"] >= 1


def test_root_open_still_refuses_a_leftover_journal_beside_a_current_database() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        open_repository(path).close()
        journal = leave_hot_journal(path)
        before = journal.read_bytes()
        with pytest.raises(
            MetadataReportError, match="database recovery state is unsupported"
        ):
            open_repository(path, create=False)
        assert journal.read_bytes() == before


def test_dependent_open_after_the_root_closes_reports_a_changed_authority() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        root = open_repository(path)
        authority = root.authority
        dependent = open_repository(path, create=False, authority=authority)
        dependent.close()
        root.close()
        with pytest.raises(MetadataReportError, match="database authority changed"):
            open_repository(path, create=False, authority=authority)


def test_dependent_open_still_refuses_write_ahead_sidecars() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        root = open_repository(path)
        try:
            for suffix in ("-wal", "-shm"):
                sidecar = Path(f"{path}{suffix}")
                sidecar.write_bytes(b"")
                with pytest.raises(
                    MetadataReportError,
                    match="database recovery state is unsupported",
                ):
                    open_repository(path, create=False, authority=root.authority)
                sidecar.unlink()
        finally:
            root.close()


def test_dependent_open_refuses_a_replaced_database_inode() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        root = open_repository(path)
        replacement = Path(directory) / "replacement.sqlite"
        replacement.write_bytes(path.read_bytes())
        replacement.replace(path)
        try:
            # Off Linux the authority itself refuses the new inode; on Linux
            # the named-identity check inside the private binding refuses it
            # first, under its own message.
            with pytest.raises(
                MetadataReportError,
                match="database authority changed|database pathname changed",
            ):
                open_repository(path, create=False, authority=root.authority)
        finally:
            root.close()


def test_schema_validation_reads_one_transaction_snapshot() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        open_repository(path).close()
        validate = persistence_schema._validate_schema
        transactions: list[bool] = []

        def record(
            connection: sqlite3.Connection,
            *documents: ActivityDocuments | None,
            read_only: bool = False,
        ) -> None:
            transactions.append(connection.in_transaction)
            validate(connection, *documents, read_only=read_only)

        with patch.object(persistence_schema, "_validate_schema", record):
            reopened = open_repository(path, create=False)
        reopened.close()
    assert [True] == transactions


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_linux_database_parent_must_be_owner_only() -> None:
    with tempfile.TemporaryDirectory() as directory:
        parent = Path(directory) / "shared"
        parent.mkdir()
        parent.chmod(0o755)
        path = parent / "reports.sqlite"
        with pytest.raises(MetadataReportError):
            open_repository(path)
        assert not path.exists()
        parent.chmod(0o700)
        repository = open_repository(path)
        repository.close()
        assert tuple(value.name for value in parent.iterdir()) == ("reports.sqlite",)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_linux_database_ancestor_must_exclude_other_users() -> None:
    with tempfile.TemporaryDirectory() as directory:
        shared = Path(directory) / "shared"
        shared.mkdir(mode=0o700)
        parent = shared / "private"
        parent.mkdir(mode=0o700)
        shared.chmod(0o777)
        path = parent / "reports.sqlite"
        with pytest.raises(MetadataReportError):
            open_repository(path)
        assert not path.exists()
        shared.chmod(0o700)
        repository = open_repository(path)
        repository.close()
        assert tuple(value.name for value in parent.iterdir()) == ("reports.sqlite",)


def test_current_pointer_scope_must_agree_with_decoded_report() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "reports.sqlite"
        repository = open_repository(path)
        primary = synthetic_report("Primary title")
        other = MetadataReport.create(
            target=TargetFacts(
                "secondary", "other", "item-2", default_target_fields("Other title")
            ),
            file=FileFacts(0, "c" * 64, "d" * 64),
            local_claims=(),
            local_reasons=("no_opening_claims",),
            providers=(),
        )
        repository.publish(primary, lambda: True)
        repository.publish(other, lambda: True)
        repository._connection.execute(
            "UPDATE current_metadata_reports SET report_id=? "
            "WHERE connection_name=? AND library_name=? AND item_id=? AND file_identity=?",
            (
                other.report_id,
                "primary",
                "ebooks",
                "item-1",
                "a" * 64,
            ),
        )
        with pytest.raises(MetadataReportError):
            repository.current("primary", "ebooks", "item-1", "a" * 64)
        repository.close()


@pytest.mark.parametrize(
    ("mutation", "refusal"),
    (
        # Its CHECK is NULL for '{}', so SQLite and the read-only CHECK sweep
        # both admit the row and only the reviewer-access check refuses it.
        ("INSERT INTO reviewer_access VALUES(1,2,'{}')", "reviewer access state"),
        (
            "INSERT INTO reviewer_access_secrets VALUES('unexpected','secret-key')",
            "CHECK constraint failed in reviewer_access_secrets$",
        ),
    ),
)
def test_startup_rejects_malformed_reviewer_access_content(
    tmp_path: Path, mutation: str, refusal: str
) -> None:
    path = tmp_path / "reports.sqlite"
    repository = open_repository(path)
    repository.close()
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(mutation)
    with pytest.raises(MetadataReportError, match=refusal):
        open_repository(path)


@pytest.mark.parametrize("state", tuple(CoverSourceState))
def test_inventaire_cover_outcome_survives_publication_and_reopen(
    tmp_path: Path, state: CoverSourceState
) -> None:
    from mechanical_librarian.domain.cover_evidence import (
        CoverDesignation,
        CoverProvenance,
        CoverTruncationReason,
    )

    source = CoverSource(
        cover_source_id(CoverSourceKind.INVENTAIRE, "synthetic-work"),
        CoverSourceKind.INVENTAIRE,
        state,
        artifact=CoverArtifact.create(
            b"synthetic original", b"synthetic preview", "image/png", 2, 3
        )
        if state is CoverSourceState.RETRIEVED
        else None,
        timeout_scope="attempted" if state is CoverSourceState.TIMEOUT else None,
        provenance=CoverProvenance(
            "inventaire",
            CoverDesignation.TRUNCATION,
            truncation_reason=CoverTruncationReason.PROVIDER_LIMIT,
        )
        if state is CoverSourceState.TRUNCATED
        else CoverProvenance(
            "inventaire", CoverDesignation.WORK, "inventaire-work-wd-Q1"
        ),
    )
    seed = synthetic_report()
    report = MetadataReport.create(
        target=seed.target,
        file=seed.file,
        local_claims=seed.local_claims,
        local_reasons=seed.local_reasons,
        providers=seed.providers,
        cover_sources=(source,),
    )
    path = tmp_path / "reports.sqlite"
    repository = open_repository(path)
    repository.publish(report, lambda: True)
    repository.close()
    reopened = open_repository(path, create=False)
    try:
        restored = MetadataReport.from_json(reopened.get(report.report_id))
        assert restored == report
        assert restored.cover_sources == (source,)
        assert restored.schema_version == CURRENT_REPORT_SCHEMA
    finally:
        reopened.close()


def _current_audio_report(
    cited_candidate: str = "audible-product-B0SYNE7P1K",
    discovery_titles: tuple[AudioDiscoveryTitle, ...] = (),
) -> MetadataReport:
    """One current audiobook report exercising retained audio provenance.

    `cited_candidate` is the identity the runtime-truncation observation names,
    so a caller can build the same report through the same constructor while
    citing an edition no lane retains.
    """
    from dataclasses import replace as _replace

    from mechanical_librarian.application.metadata_report import (
        MetadataLookup,
        qualify_provider_observation,
    )
    from mechanical_librarian.domain.audio_inspection import (
        AudioObservation,
        AudioObservationKind,
    )
    from mechanical_librarian.domain.metadata_report import ProviderQueryKind
    from tests.support.audiobook_reports import (
        asin_lane_observation,
        audio_local_claims,
        audio_target_fields,
    )
    from tests.support.metadata_report_doubles import single_track_audio_facts

    claims = audio_local_claims()
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", "item-1", audio_target_fields()),
        file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
        local_claims=claims,
        local_reasons=("embedded_tag_duration",),
        providers=(
            qualify_provider_observation(
                asin_lane_observation(claims, duration="72000.000"),
                MetadataLookup(
                    ProviderQueryKind.ASIN,
                    claims,
                    work_title="Ember Tide Protocol",
                    work_authors=("Corin Halloway",),
                ),
            ),
        ),
        audio=_replace(
            single_track_audio_facts("b" * 64),
            observations=(
                AudioObservation(
                    AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER,
                    candidate=cited_candidate,
                ),
            ),
            discovery_titles=discovery_titles,
        ),
    )


def test_an_observation_may_only_cite_an_edition_the_report_retains() -> None:
    """A citation is a comparison, and a comparison names both of its sides.

    The health projection presents the cited identity as the edition this
    recording was measured against -- something an owner can go and open. An
    identity in none of the report's lanes is not that; it is a name with
    nothing behind it, and a reader cannot tell the two apart. So it is refused
    where the report is built and where it is reopened, and both refusals are
    proved because a document can reach this build by either route.

    Demotion is not deletion. The candidate a preparation-time record names was
    demoted to work scope precisely because the band did not corroborate it,
    and it is still retained under its own identity, so the record it left
    behind still resolves -- which is the whole case the citation exists for.
    """
    from mechanical_librarian.domain.metadata_report import (
        ClaimKind,
        ReportValueError,
    )

    published = _current_audio_report()
    retained = {
        candidate.identity
        for observation in published.providers
        for candidate in observation.candidates
    }
    assert published.audio is not None
    assert published.audio.observations[0].candidate in retained
    # Retained informational runtime does not grant edition applicability;
    # the preparation-time observation still resolves its candidate identity.
    assert any(
        claim.kind is ClaimKind.DURATION
        for observation in published.providers
        for candidate in observation.candidates
        for claim in candidate.claims
    )

    # Built through the same constructor, so its identity digest is consistent
    # with its own contents and the citation rule is the only thing left that
    # can refuse it. The message is matched for the same reason: a report this
    # test mutated after construction would be refused by the identity check
    # whether the citation rule existed or not, and would prove nothing.
    with pytest.raises(ReportValueError, match="unknown candidate"):
        _current_audio_report("audible-product-B0NOSUCH99")

    document = json.loads(published.to_json())
    for observation in document["audio"]["observations"]:
        observation["candidate"] = "audible-product-B0NOSUCH99"
    with pytest.raises(ReportValueError, match="unknown candidate"):
        MetadataReport.from_json(json.dumps(document))


def test_a_v39_producer_document_is_refused_rather_than_read_as_current() -> None:
    """The clean-rebuild rule, proved at the reader rather than at the database.

    ADR-0013 supplies no migration, so the only correct answer to a document a
    previous producer wrote is a refusal. Three separate v40 moves are proved
    here because any one of them read leniently would admit a document this
    build cannot interpret: the discriminator itself, the candidate citation an
    audio observation now carries, and the runtime comparison a provider
    candidate now records.
    """
    from mechanical_librarian.domain.metadata_report import ReportValueError

    published = _current_audio_report()
    current = json.loads(published.to_json())
    assert current["schema_version"] == CURRENT_REPORT_SCHEMA
    assert MetadataReport.from_json(published.to_json()) == published

    previous = json.loads(json.dumps(current))
    previous["schema_version"] = "metadata-report-v39"
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(json.dumps(previous))

    narrowed = json.loads(json.dumps(current))
    for observation in narrowed["audio"]["observations"]:
        del observation["candidate"]
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(json.dumps(narrowed))

    unmarked = json.loads(json.dumps(current))
    for provider in unmarked["providers"]:
        for candidate in provider["candidates"]:
            del candidate["runtime_short_of_local"]
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(json.dumps(unmarked))


def test_actual_v40_producer_is_refused_without_omission_adoption() -> None:
    from mechanical_librarian.domain.metadata_report import ReportValueError

    old = (
        Path(__file__).parents[1]
        / "support/audio_prior_producer/metadata-report-v40.json"
    )
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(old.read_text())


@pytest.mark.parametrize("omitted", (False, True))
def test_current_omission_evidence_roundtrips_sqlite(
    tmp_path: Path, omitted: bool
) -> None:
    from tests.support.audiobook_reports import chapter_runtime_report

    report = chapter_runtime_report(chapter_rows_omitted=omitted)
    repository = open_repository(tmp_path / "reports.sqlite")
    try:
        repository.publish(report, lambda: True)
        restored = MetadataReport.from_json(repository.get(report.report_id))
        assert restored.audio is not None
        assert restored.audio.chapter_rows_omitted is omitted
        assert restored == report
    finally:
        repository.close()
    assert (
        report.report_id
        != chapter_runtime_report(chapter_rows_omitted=not omitted).report_id
    )


@pytest.mark.parametrize("value", (None, 0, 1, "false", "missing"))
def test_current_report_omission_requires_exact_bool_with_valid_digest(value) -> None:
    from mechanical_librarian.domain.metadata_report import (
        ReportValueError,
        canonical_json,
    )
    from tests.support.audiobook_reports import chapter_runtime_report

    document = json.loads(chapter_runtime_report().to_json())
    if value == "missing":
        del document["audio"]["chapter_rows_omitted"]
    else:
        document["audio"]["chapter_rows_omitted"] = value
    identity = dict(document)
    del identity["report_id"]
    document["report_id"] = (
        "report_" + hashlib.sha256(canonical_json(identity).encode()).hexdigest()
    )
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(canonical_json(document))


def test_actual_v41_producer_is_refused_without_lookup_adoption() -> None:
    import hashlib

    from mechanical_librarian.domain.metadata_report import ReportValueError

    old = (
        Path(__file__).parents[1]
        / "support/audio_prior_producer/metadata-report-v41.json"
    )
    assert (
        hashlib.sha256(old.read_bytes()).hexdigest()
        == "f1f5cb13d5e02d6bcbb70eaf97647903de88a1c8f4750b5bda5a219e7d14a8d7"
    )
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(old.read_text())


def test_actual_v44_producer_artifacts_refuse_without_mutation(tmp_path: Path) -> None:
    from mechanical_librarian.domain.metadata_report import ReportValueError

    fixtures = Path(__file__).parents[1] / "fixtures" / "metadata-report-v44"
    report = (fixtures / "report-v44.json").read_bytes()
    sql = (fixtures / "reports-v44.sql").read_bytes()
    assert (
        hashlib.sha256(report).hexdigest()
        == "21aacba76100f6dad54855f639683a755ab9ea206bb241f66d8c463770c01f9e"
    )
    assert (
        hashlib.sha256(sql).hexdigest()
        == "f030510d00d1d3bee5ac2ac67eb68b6bd5f194eed7b518baa97eac0e8d7a7a43"
    )
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(report.decode())
    database = tmp_path / "prior.sqlite"
    connection = sqlite3.connect(database)
    connection.execute(sql.decode())
    connection.commit()
    connection.close()
    before = database.read_bytes()
    with pytest.raises(MetadataReportError):
        open_repository(database)
    assert database.read_bytes() == before
    assert (fixtures / "report-v44.json").read_bytes() == report
    assert (fixtures / "reports-v44.sql").read_bytes() == sql


def test_actual_v45_producer_artifacts_refuse_without_mutation(tmp_path: Path) -> None:
    from mechanical_librarian.domain.metadata_report import ReportValueError

    fixtures = Path(__file__).parents[1] / "fixtures" / "metadata-report-v45"
    report = (fixtures / "report-v45.json").read_bytes()
    sql = (fixtures / "reports-v45.sql").read_bytes()
    assert (
        hashlib.sha256(report).hexdigest()
        == "faabf04dafeac10366a3d29362c671d61a90fd587c61f22cdbee1d05ad2b27c7"
    )
    assert (
        hashlib.sha256(sql).hexdigest()
        == "83667f163b2e7a6ff5cc22c1de12b67a292c936717a01a22e72c0541ce33d132"
    )
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(report.decode())
    database = tmp_path / "prior.sqlite"
    connection = sqlite3.connect(database)
    connection.execute(sql.decode())
    connection.commit()
    connection.close()
    before = database.read_bytes()
    with pytest.raises(MetadataReportError):
        open_repository(database)
    assert database.read_bytes() == before
    assert (fixtures / "report-v45.json").read_bytes() == report
    assert (fixtures / "reports-v45.sql").read_bytes() == sql


def test_actual_v46_producer_artifacts_refuse_without_mutation(tmp_path: Path) -> None:
    from mechanical_librarian.domain.metadata_report import ReportValueError

    fixtures = Path(__file__).parents[1] / "fixtures" / "metadata-report-v46"
    report = (fixtures / "report-v46.json").read_bytes()
    sql = (fixtures / "reports-v46.sql").read_bytes()
    assert (
        hashlib.sha256(report).hexdigest()
        == "f55be7704eab4b26c865fd8575b819ccd4a86e21cf98d3f865106817777ad0ff"
    )
    assert (
        hashlib.sha256(sql).hexdigest()
        == "1d3eff3cc98790e0634ac8f28e0a92ecec3adf5848a97e63ce122432878f41e8"
    )
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(report.decode())
    database = tmp_path / "prior.sqlite"
    connection = sqlite3.connect(database)
    connection.executescript(sql.decode())
    connection.commit()
    connection.close()
    before = database.read_bytes()
    with pytest.raises(MetadataReportError):
        open_repository(database)
    assert database.read_bytes() == before
    assert (fixtures / "report-v46.json").read_bytes() == report
    assert (fixtures / "reports-v46.sql").read_bytes() == sql


def test_current_schema_cannot_relabel_falsely_valid_predecessor_title() -> None:
    from mechanical_librarian.domain.metadata_report import (
        ReportValueError,
        canonical_json,
    )

    document = json.loads(
        (
            Path(__file__).parents[1] / "fixtures/metadata-report-v46/report-v46.json"
        ).read_text()
    )
    document["schema_version"] = CURRENT_REPORT_SCHEMA
    document["library_languages"] = []
    # v61 added each provider's refused products (#1307); an empty record
    # keeps the falsely valid title the first thing refused.
    # v64 added each provider's audio editions (#962), and v81 its refused
    # WORK answers and each lane's refused identities (#1355).
    for provider in document["providers"]:
        provider["refused_products"] = []
        provider["audio_editions"] = []
        provider["identity_refused_candidates"] = []
        provider["identity_refused_truncated"] = 0
        for lane in provider["lanes"]:
            lane["identity_refused_new"] = []
    # v63 added the companion ebook section (#1319).
    document["companion"] = None
    # v66 added the EPUB cover recovery (#1357).
    document["local"]["cover_recovery"] = None
    # v82 added what preparation read through an owner link (#1477).
    document["owner_link"] = None
    # v86 added the records a scheduled search carries (#1353).
    document["carried_records"] = []
    # v90 added a Kindle file's header section (#751).
    document["local"]["kindle"] = None
    document.pop("report_id")
    document["report_id"] = (
        "report_" + hashlib.sha256(canonical_json(document).encode()).hexdigest()
    )
    with pytest.raises(ReportValueError, match="title is invalid"):
        MetadataReport.from_json(canonical_json(document))


@pytest.mark.parametrize("fixture_name", ["store-v8.sql", "empty-v8.sql"])
def test_genuine_qualification_predecessor_refused_without_mutation(
    tmp_path, fixture_name
):
    fixture = Path(__file__).parents[1] / "fixtures/qualification-authority-predecessor"
    path = tmp_path / "predecessor.sqlite"
    with sqlite3.connect(path) as connection:
        connection.executescript((fixture / fixture_name).read_text())
        count = connection.execute(
            "SELECT count(*) FROM shadow_decision_outcomes"
        ).fetchone()[0]
    assert (count > 0) is (fixture_name == "store-v8.sql")
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        open_repository(path, create=False)
    assert path.read_bytes() == before


@pytest.mark.parametrize("populated", (False, True))
def test_cover_authority_v2_schema_rejects_empty_and_populated_store_before_mutation(
    tmp_path, populated
):
    from tests.support.policy_impact_cases import _case_report

    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures/cover-authority-v2.json").read_text()
    )
    assert fixture["source_sha"] == "9867cdafd5f42f7282980e20b607189826498c11"
    path = tmp_path / "prior-cover.sqlite"
    repository = open_repository(path)
    if populated:
        repository.publish(_case_report(1), lambda: True)
    undo_2038_tables(repository._connection, fixture["cover_selection_authorities_sql"])
    repository.close()
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        open_repository(path, create=False)
    assert path.read_bytes() == before


@pytest.mark.parametrize("name", ("empty.sql", "populated.sql"))
def test_owner_cover_predecessor_refuses_without_mutation(tmp_path, name):
    import hashlib
    import sqlite3

    fixture = Path(__file__).parents[1] / "fixtures/owner-cover-predecessor"
    provenance = json.loads((fixture / "provenance.json").read_text())
    assert provenance["source_sha"] == "0b9dc854e730b329e68410f09a53f2f9103f617f"
    raw = (fixture / name).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == provenance["files"][name]
    database = tmp_path / "previous.sqlite"
    with sqlite3.connect(database) as connection:
        connection.executescript(raw.decode())
    database.chmod(0o600)
    before = database.read_bytes()
    # It has no ledger record, so startup asks for a clean rebuild (ADR-0108).
    with pytest.raises(LedgerRebuildRequired):
        open_repository(database)
    assert database.read_bytes() == before


@pytest.mark.parametrize(
    "fixture_name,source_sha,populated",
    (
        ("title-conflict-v18.json", "54584c4ba542593d72ddb9016b3542af42e8b4b7", False),
        (
            "title-preservation-v19.json",
            "148ad97f1d40524014f5aa179ca1590466adabfb",
            False,
        ),
        (
            "title-preservation-v19.json",
            "148ad97f1d40524014f5aa179ca1590466adabfb",
            True,
        ),
        (
            "series-strip-guard-v20.json",
            "cd82592055ecaf9fdf727cc2f9c5b607e7f1f92c",
            False,
        ),
        (
            "series-strip-guard-v20.json",
            "cd82592055ecaf9fdf727cc2f9c5b607e7f1f92c",
            True,
        ),
    ),
)
def test_actual_v18_title_conflict_state_is_rejected_without_change(
    tmp_path, monkeypatch, fixture_name, source_sha, populated
):
    from contextlib import closing

    from mechanical_librarian.domain.shadow_decision import ShadowDecisionSet
    from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet

    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures" / fixture_name).read_text()
    )
    assert fixture["source_sha"] == source_sha
    for parser, key in (
        (ShadowDecisionSet.from_json, "decision"),
        (ShadowOutcomeSet.from_json, "outcome"),
    ):
        with pytest.raises(ValueError):
            parser(fixture[key])
    path = tmp_path / "prior-title.sqlite"
    # The v20 producer's schema is the current one but for its two policy
    # literals; the earlier producers predate the later schema objects below.
    current_scaffolding = fixture_name == "series-strip-guard-v20.json"
    predecessor = json.loads(
        (
            Path(__file__).parents[1]
            / "support/proposal_predecessors"
            / (
                "fixed-conservative-v33.json"
                if current_scaffolding
                else "fixed-conservative-v32.json"
            )
        ).read_text()
    )
    with monkeypatch.context() as old:
        set_pre_2038_schema(old)
        old.setattr(
            persistence_schema, "_PROPOSAL_SETS_SQL", predecessor["proposal_sets_ddl"]
        )
        old.setattr(
            persistence_schema,
            "_SHADOW_DECISION_OUTCOMES_SQL",
            fixture["shadow_decision_outcomes_sql"],
        )
        old.setattr(
            persistence_schema,
            "_REVIEW_CASE_FIELD_FACTS_INSERT_SQL",
            PRIOR_REVIEW_CASE_FIELD_FACTS_INSERT_SQL,
        )
        old.setattr(
            persistence_schema, "_HUMAN_DECISIONS_SQL", PRIOR_HUMAN_DECISIONS_SQL
        )
        old.setattr(
            persistence_schema, "_REVIEW_TRANSITIONS_SQL", PRIOR_REVIEW_TRANSITIONS_SQL
        )
        old.setattr(
            persistence_schema,
            "_AUTOMATIC_DECISIONS_SQL",
            PRIOR_AUTOMATIC_DECISIONS_SQL,
        )
        old.setattr(
            persistence_schema,
            "_REVIEW_PREPARATION_PRESENTATION_SQL",
            PRIOR_REVIEW_PREPARATION_PRESENTATION_SQL,
        )
        old.setattr(
            persistence_schema,
            "_ATTENTION_FACT_SOURCE_SQL",
            PRIOR_ATTENTION_FACT_SOURCE_SQL,
        )
        old.setattr(persistence_schema, "_REVIEW_WORK_SQL", PRIOR_REVIEW_WORK_SQL)
        old.setattr(persistence_schema, "_REVIEW_SCANS_SQL", PRIOR_REVIEW_SCANS_SQL)
        old.setattr(
            persistence_schema,
            "_CURRENT_REVIEW_PACKAGES_SQL",
            PRIOR_CURRENT_REVIEW_PACKAGES_SQL,
        )
        old.setattr(persistence_schema, "_PACKAGE_POSITION_OBJECTS", ())
        old.setattr(
            persistence_schema,
            "_ATTENTION_FACT_OBJECTS",
            PRIOR_ATTENTION_FACT_OBJECTS,
        )
        # The frozen producer's reviewer access CHECK names v3 (#1372 moved it).
        old.setattr(
            persistence_schema,
            "_REVIEWER_ACCESS_SQL",
            persistence_schema._REVIEWER_ACCESS_SQL.replace(
                f"'{REVIEWER_ACCESS_SCHEMA}'", "'reviewer-access-v3'"
            ),
        )
        old.setattr(
            persistence_schema,
            "_REPORT_BROWSE_FACTS_SQL",
            PRIOR_REPORT_BROWSE_FACTS_SQL,
        )
        old.setattr(
            persistence_schema,
            "_REPORT_BROWSE_FACTS_INSERT_SQL",
            PRIOR_REPORT_BROWSE_FACTS_INSERT_SQL,
        )
        old.setattr(
            persistence_schema,
            "_report_browse_fact_pairs",
            prior_report_browse_fact_pairs,
        )
        if not current_scaffolding:
            old.setattr(
                persistence_schema,
                "_COVER_CONSIDERATIONS_SQL",
                json.loads(
                    (
                        Path(__file__).parents[1]
                        / "fixtures/cover-consideration-embedded-report.json"
                    ).read_text()
                )["cover_considerations_sql"],
            )
        # The earlier producers predate #1245's report discriminator; the v20
        # producer wrote report v54.
        old.setattr(
            persistence_schema,
            "_REPORTS_SQL",
            persistence_schema._REPORTS_SQL.replace(
                f"= '{CURRENT_REPORT_SCHEMA}'",
                "= 'metadata-report-v54'"
                if current_scaffolding
                else "= 'metadata-report-v49'",
            ),
        )
        with closing(open_repository(path)) as repository:
            # Their owner selection CHECK named v2, before #1363's Put back, and
            # their automatic one decision v3, before the measured rules' reason.
            undo_2038_tables(
                repository._connection,
                PRE_2038_COVER_SELECTION_AUTHORITIES_SQL.replace(
                    f"'{COVER_SELECTION_AUTHORITY_SCHEMA}'",
                    "'cover-selection-authority-v2'",
                ).replace(
                    f"'{COVER_AUTOMATIC_DECISION_SCHEMA}'",
                    "'cover-automatic-decision-v3'",
                ),
            )
            if not current_scaffolding:
                # The earlier producers predate #1199's report browse facts,
                # #1202's history indexes, #1204's indexes, #1211's case indexes,
                # #1232's attention facts, #1363's retained cover tables and
                # #1355's level storage.
                repository._connection.executescript(
                    "".join(
                        f"DROP {kind.upper()} {name};"
                        for kind, name, _ in reversed(
                            pre_2038_attention_objects(
                                persistence_schema._ATTENTION_FACT_OBJECTS
                            )
                        )
                    )
                    + "DROP TABLE retained_cover_listings;"
                    "DROP TABLE retained_cover_removals;"
                    "DROP TABLE retained_cover_bindings;"
                    "DROP TABLE cover_automatic_held;"
                    "DROP TABLE cover_taste_verdicts;"
                    "DROP TABLE cover_taste_judgements;"
                    "DROP TABLE cover_taste_profile_versions;"
                    "DROP TABLE cover_taste_builds;"
                    "DROP TABLE reviewer_task_requests;"
                    "DROP TABLE reviewer_spending;"
                    "DROP TABLE reviewer_spending_limit;"
                    "DROP TABLE reviewer_spending_state;"
                    "DROP TABLE reviewer_question_bounds;"
                    "DROP TABLE reviewer_unconfirmed_runs;"
                    "DROP TABLE reviewer_open_charges;"
                    "DROP TABLE reviewer_service_holds;"
                    "DROP TABLE library_visit;"
                    "DROP VIEW current_owner_links;"
                    "DROP TABLE owner_links;"
                    "DROP TABLE identifier_import_events;"
                    "DROP TABLE identifier_imports;"
                    "DROP TRIGGER metadata_reports_project_browse_facts;"
                    "DROP TABLE metadata_report_browse_authors;"
                    "DROP TABLE metadata_report_value_flags;"
                    "DROP TABLE metadata_report_name_forms;"
                    "DROP TABLE metadata_report_media_health;"
                    "DROP TABLE metadata_report_genre_names;"
                    "DROP TABLE metadata_report_browse_facts;"
                    "DROP TRIGGER proposal_sets_project_browse_facts;"
                    "DROP TABLE proposal_set_browse_facts;"
                    "DROP TABLE proposal_set_genre_lists;"
                    "DROP TABLE browse_fact_identity;"
                    "DROP INDEX human_decisions_case_destination;"
                    "DROP INDEX metadata_policy_resolutions_resolved;"
                    "DROP INDEX field_effects_decision;"
                    "DROP INDEX field_effects_companion_decision;"
                    "DROP INDEX field_effects_ready;"
                    "DROP INDEX field_effects_waiting;"
                    "DROP INDEX field_effects_target;"
                    "DROP INDEX description_decisions_case;"
                    "DROP INDEX current_review_case_lineages_case;"
                    "DROP INDEX current_review_packages_case;"
                    "DROP INDEX review_cases_listing;"
                    "DROP INDEX cover_considerations_case;"
                    "DROP INDEX cover_considerations_currentness;"
                    "DROP INDEX cover_consideration_events_consideration_kind;"
                    "DROP INDEX description_advice_candidates_attempt;"
                    "DROP TABLE review_case_episodes;"
                    "DROP TABLE review_case_level_offers;"
                    "DROP TABLE level_decision_notes;"
                    "DROP TABLE level_proposal_sets;"
                    "DROP TABLE review_case_level_reconciliation;"
                    "ALTER TABLE review_preparation_control DROP COLUMN work_identity_level;"
                )
            else:
                # The v20 producer predates #1358's case episodes, #1310's
                # resolution index led by the resolved id, #1363's retained
                # cover tables, #1355's level storage, #1334's value flags and
                # #1351's Library visit.
                repository._connection.executescript(
                    "DROP TABLE library_visit;"
                    "DROP VIEW current_owner_links;"
                    "DROP TABLE owner_links;"
                    "DROP TABLE identifier_import_events;"
                    "DROP TABLE identifier_imports;"
                    "DROP TABLE metadata_report_value_flags;"
                    "DROP TABLE metadata_report_name_forms;"
                    "DROP TABLE metadata_report_media_health;"
                    "DROP TABLE metadata_report_genre_names;"
                    "DROP TABLE proposal_set_genre_lists;"
                    "ALTER TABLE browse_fact_identity DROP COLUMN value_flag_rules;"
                    "DROP TABLE retained_cover_listings;"
                    "DROP TABLE retained_cover_removals;"
                    "DROP TABLE retained_cover_bindings;"
                    "DROP TABLE cover_automatic_held;"
                    "DROP TABLE cover_taste_verdicts;"
                    "DROP TABLE cover_taste_judgements;"
                    "DROP TABLE cover_taste_profile_versions;"
                    "DROP TABLE cover_taste_builds;"
                    "DROP TABLE reviewer_task_requests;"
                    "DROP TABLE reviewer_spending;"
                    "DROP TABLE reviewer_spending_limit;"
                    "DROP TABLE reviewer_spending_state;"
                    "DROP TABLE reviewer_question_bounds;"
                    "DROP TABLE reviewer_unconfirmed_runs;"
                    "DROP TABLE reviewer_open_charges;"
                    "DROP TABLE reviewer_service_holds;"
                    "DROP TABLE review_case_episodes;"
                    "DROP TABLE review_case_level_offers;"
                    "DROP TABLE level_decision_notes;"
                    "DROP TABLE level_proposal_sets;"
                    "DROP TABLE review_case_level_reconciliation;"
                    "ALTER TABLE review_preparation_control DROP COLUMN work_identity_level;"
                    "DROP INDEX review_cases_listing;"
                    "DROP INDEX cover_considerations_case;"
                    "DROP INDEX cover_considerations_currentness;"
                    "DROP INDEX cover_consideration_events_consideration_kind;"
                    "DROP INDEX description_advice_candidates_attempt;"
                    "DROP INDEX metadata_policy_resolutions_resolved;"
                    "CREATE INDEX metadata_policy_resolutions_resolved "
                    "ON metadata_policy_resolutions(library_name,resolved_policy_id,generation);"
                )
            undo_2252_field_facts(repository._connection)
            undo_2833_pending_retry(repository._connection)
            rows = repository._connection.execute(
                "SELECT type,name,sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' ORDER BY type,name"
            ).fetchall()
            assert (
                hashlib.sha256(
                    json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
                ).hexdigest()
                == fixture["schema_inventory_sha256"]
            )
            if populated:
                for table in ("metadata_reports", "proposal_sets", "review_cases"):
                    for row in fixture["parents"][table]:
                        repository._connection.execute(
                            f"INSERT INTO {table} VALUES({','.join('?' for _ in row)})",
                            row,
                        )
                outcome = json.loads(fixture["outcome"])
                repository._connection.execute(
                    "INSERT INTO shadow_decision_outcomes VALUES(?,?,?,?,?,?,?,?)",
                    tuple(
                        outcome[key]
                        for key in (
                            "outcome_set_id",
                            "review_case_id",
                            "report_id",
                            "proposal_set_id",
                            "resolved_policy_id",
                            "source_decision_set_id",
                        )
                    )
                    + (fixture["evaluated_at"], fixture["outcome"]),
                )
                assert repository._connection.execute(
                    "SELECT document FROM shadow_decision_outcomes"
                ).fetchall() == [(fixture["outcome"],)]
                assert (
                    repository._connection.execute(
                        "PRAGMA foreign_key_check"
                    ).fetchall()
                    == []
                )
    before = path.read_bytes()
    inventory = sorted(p.name for p in tmp_path.iterdir())
    with pytest.raises(MetadataReportError):
        open_repository(path, create=False)
    assert path.read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == inventory


@pytest.mark.parametrize(
    "mutation, message",
    [
        ("none", None),
        ("length", "persisted report is invalid"),
        ("digest_and_envelope", "persisted report is invalid"),
        ("document_and_envelope", "persisted report is invalid"),
        ("envelope", "persisted report envelope disagrees"),
    ],
)
def test_validated_report_row_preserves_complete_validation_and_error_precedence(
    mutation: str, message: str | None
) -> None:
    report = synthetic_report()
    document = report.to_json()
    row = [
        report.report_id,
        report.target.connection,
        report.target.library,
        report.target.item,
        report.file.identity,
        report.file.content_digest,
        persistence_schema.REPORT_SCHEMA,
        hashlib.sha256(document.encode()).hexdigest(),
        document,
    ]
    if mutation == "length":
        row.pop()
    elif mutation != "none":
        row[1] = "wrong-connection"
        if mutation == "digest_and_envelope":
            row[7] = "0" * 64
        elif mutation == "document_and_envelope":
            row[8] = "{}"
            row[7] = hashlib.sha256(b"{}").hexdigest()
    if message is None:
        assert persistence_schema._validated_report_row(tuple(row)) == report
        assert persistence_schema._validate_report_row(tuple(row)) == document
    else:
        for validate in (
            persistence_schema._validated_report_row,
            persistence_schema._validate_report_row,
        ):
            with pytest.raises(MetadataReportError, match="^" + message + "$"):
                validate(tuple(row))


def test_discovery_titles_survive_publication_and_reopen(tmp_path: Path) -> None:
    """The v51 audio record is read back exactly, and a v50 document is not."""
    from mechanical_librarian.domain.metadata_report import ReportValueError

    titles = (
        AudioDiscoveryTitle("path_leaf", "The Real Title"),
        AudioDiscoveryTitle("title_tag", "Another Real Title"),
    )
    report = _current_audio_report(discovery_titles=titles)
    path = tmp_path / "reports.sqlite"
    repository = open_repository(path)
    repository.publish(report, lambda: True)
    repository.close()
    reopened = open_repository(path, create=False)
    try:
        restored = MetadataReport.from_json(reopened.get(report.report_id))
    finally:
        reopened.close()
    assert restored == report
    assert restored.audio is not None and titles == restored.audio.discovery_titles

    previous = json.loads(report.to_json())
    previous["schema_version"] = "metadata-report-v50"
    del previous["audio"]["discovery_titles"]
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(json.dumps(previous))


def _walked_audible_report() -> MetadataReport:
    """A refused asserted Audible lane with its ladder depth and near-miss."""
    from dataclasses import replace as _replace

    from mechanical_librarian.domain.metadata_report import (
        DispatchOutcome,
        ProviderLaneDispatch,
    )
    from tests.support.audiobook_reports import recording_lookup_hint_report

    base = recording_lookup_hint_report()
    (provider,) = base.providers
    (lane,) = provider.lanes
    walked = _replace(
        lane,
        dispatch=ProviderLaneDispatch(
            DispatchOutcome.REFUSED, len(lane.exhausted_dispatch), -1200
        ),
    )
    return MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=(_replace(provider, lanes=(walked,)),),
        audio=base.audio,
    )


def test_lane_dispatch_records_survive_publication_and_reopen(tmp_path: Path) -> None:
    from mechanical_librarian.domain.metadata_report import (
        DispatchOutcome,
        ProviderLaneDispatch,
    )

    report = _walked_audible_report()
    path = tmp_path / "reports.sqlite"
    repository = open_repository(path)
    repository.publish(report, lambda: True)
    repository.close()
    reopened = open_repository(path, create=False)
    try:
        restored = MetadataReport.from_json(reopened.get(report.report_id))
    finally:
        reopened.close()

    assert restored == report
    (lane,) = restored.providers[0].lanes
    assert lane.dispatch == ProviderLaneDispatch(
        DispatchOutcome.REFUSED, len(lane.exhausted_dispatch), -1200
    )


def _lanes_of(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [lane for provider in data["providers"] for lane in provider["lanes"]]


def _forged_without_dispatch(data: dict[str, Any]) -> None:
    for lane in _lanes_of(data):
        del lane["dispatch"]


def _forged_null_audio_dispatch(data: dict[str, Any]) -> None:
    for lane in _lanes_of(data):
        lane["dispatch"] = None


@pytest.mark.parametrize(
    ("forge", "message"),
    (
        (_forged_without_dispatch, "report object is malformed"),
        (_forged_null_audio_dispatch, "provider lane dispatch presence is invalid"),
    ),
    ids=("missing_record", "null_audio_record"),
)
def test_a_current_document_with_a_forged_dispatch_record_is_refused(
    forge: Callable[[dict[str, Any]], None], message: str
) -> None:
    """Every audio lane states its record; an ebook lane's is proved beside
    the lane table in the discovery tests."""
    from mechanical_librarian.domain.metadata_report import (
        ReportValueError,
        canonical_json,
    )

    data = json.loads(_walked_audible_report().to_json())
    assert data["schema_version"] == CURRENT_REPORT_SCHEMA
    forge(data)
    identity = {key: value for key, value in data.items() if key != "report_id"}
    data["report_id"] = (
        "report_" + hashlib.sha256(canonical_json(identity).encode()).hexdigest()
    )
    with pytest.raises(ReportValueError, match=message):
        MetadataReport.from_json(canonical_json(data))


_LEFTOVER = f".metadata-report-creation-{'0' * 32}.sqlite"


def _leave_unfinished(folder: Path) -> Path:
    left = folder / _LEFTOVER
    left.write_bytes(b"")
    left.chmod(0o600)
    return left


@pytest.mark.parametrize(
    ("failure", "raised"),
    [
        (sqlite3.OperationalError("disk I/O error"), MetadataReportError),
        (SystemExit(0), SystemExit),
    ],
    ids=["failed", "stopped"],
)
def test_a_creation_that_fails_leaves_the_folder_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException,
    raised: type[BaseException],
) -> None:
    def fail(connection: sqlite3.Connection) -> None:
        # A journal SQLite could not remove either.
        [scratch] = tmp_path.iterdir()
        connection.close()
        Path(f"{scratch}-journal").write_bytes(b"")
        raise failure

    monkeypatch.setattr(database_creation, "_create_schema", fail)
    with pytest.raises(raised):
        open_repository(tmp_path / "application.sqlite3")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("step", ["link", "fsync"])
def test_a_creation_that_fails_after_the_move_keeps_the_complete_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    path = tmp_path / "application.sqlite3"
    link = os.link

    def stopped(source: Path, target: Path) -> None:
        link(source, target)
        raise SystemExit(0)

    def failed(_descriptor: int) -> None:
        raise OSError("sync failed")

    with monkeypatch.context() as patched:
        patched.setattr(os, step, stopped if step == "link" else failed)
        with pytest.raises(SystemExit if step == "link" else MetadataReportError):
            open_repository(path)
    assert [entry.name for entry in tmp_path.iterdir()] == [path.name]
    open_repository(path, create=False).close()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux folder lock proof"
)
def test_a_creation_in_a_folder_another_process_holds_makes_and_clears_nothing(
    tmp_path: Path,
) -> None:
    import fcntl

    left = _leave_unfinished(tmp_path)
    holder = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(persistence_binding.DatabaseInUse):
            open_repository(tmp_path / "application.sqlite3")
    finally:
        os.close(holder)
    assert list(tmp_path.iterdir()) == [left]


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux folder lock proof"
)
def test_a_creation_holds_the_folder_lock_until_the_database_is_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    held: list[str] = []

    def record(step: str, run: Callable[..., None]) -> Callable[..., None]:
        def recorded(*arguments: Any) -> None:
            other = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(other)
            held.append(step)
            run(*arguments)

        return recorded

    monkeypatch.setattr(
        database_creation,
        "_create_schema",
        record("schema", database_creation._create_schema),
    )
    monkeypatch.setattr(os, "link", record("link", os.link))
    database_creation.create_database(tmp_path / "application.sqlite3")
    assert held == ["schema", "link"]


def test_a_file_put_at_the_name_during_a_creation_is_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "application.sqlite3"
    create = database_creation._create_schema

    def put(connection: sqlite3.Connection) -> None:
        create(connection)
        path.write_bytes(b"put here by hand")

    monkeypatch.setattr(database_creation, "_create_schema", put)
    with pytest.raises(MetadataReportError, match="pathname changed"):
        open_repository(path)
    assert path.read_bytes() == b"put here by hand"
    assert list(tmp_path.iterdir()) == [path]


def test_a_file_put_at_the_name_just_as_the_database_moves_is_not_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file appears after any check the creation could make before the
    move, whichever call makes the move."""
    path = tmp_path / "application.sqlite3"

    def first_put(move: Callable[..., None]) -> Callable[..., None]:
        def put(source: Path, target: Path) -> None:
            path.write_bytes(b"put here by hand")
            move(source, target)

        return put

    with monkeypatch.context() as patched:
        patched.setattr(os, "link", first_put(os.link))
        patched.setattr(os, "rename", first_put(os.rename))
        with pytest.raises(MetadataReportError, match="pathname changed"):
            database_creation.create_database(path)
    assert path.read_bytes() == b"put here by hand"
    assert list(tmp_path.iterdir()) == [path]


def test_a_creation_leaves_the_database_another_start_made_first(
    tmp_path: Path,
) -> None:
    path = tmp_path / "application.sqlite3"
    path.write_bytes(b"made first")
    database_creation.create_database(path)
    assert path.read_bytes() == b"made first"
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_a_recovery_file_without_its_database_refuses_a_creation(
    tmp_path: Path, suffix: str
) -> None:
    beside = tmp_path / f"application.sqlite3{suffix}"
    beside.write_bytes(b"x")
    with pytest.raises(MetadataReportError, match="recovery state is unsupported"):
        open_repository(tmp_path / "application.sqlite3")
    assert list(tmp_path.iterdir()) == [beside]
    assert beside.read_bytes() == b"x"


def test_only_a_root_that_expects_no_database_makes_one(tmp_path: Path) -> None:
    root = open_repository(tmp_path / "application.sqlite3")
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    path = empty / "application.sqlite3"
    try:
        for refused in (
            lambda: open_repository(path, create=False),
            lambda: open_repository(path, expected_identity=(1, 1)),
            lambda: open_repository(path, authority=root.authority),
        ):
            with pytest.raises(MetadataReportError):
                refused()
            assert list(empty.iterdir()) == []
    finally:
        root.close()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="cleared under the Linux folder lock"
)
def test_a_creation_clears_what_a_stopped_one_left(tmp_path: Path) -> None:
    """The command line creates databases without the container's steps."""
    _leave_unfinished(tmp_path)
    path = tmp_path / "application.sqlite3"
    open_repository(path).close()
    assert list(tmp_path.iterdir()) == [path]


def test_a_creation_without_the_folder_lock_clears_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off Linux another process may still be making the scratch file."""
    monkeypatch.setattr(database_creation.sys, "platform", "portable-test")
    left = _leave_unfinished(tmp_path)
    path = tmp_path / "application.sqlite3"
    open_repository(path).close()
    assert sorted(tmp_path.iterdir()) == [left, path]
