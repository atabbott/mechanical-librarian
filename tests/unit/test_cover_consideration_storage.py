from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from contextlib import ExitStack, closing
from functools import lru_cache
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.activity_facts import ActivityFactStore
from mechanical_librarian.adapters.persistence.cover_consideration_documents import (
    compact_cover_consideration,
    expand_cover_consideration,
)
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_report import (
    LedgerRebuildRequired,
    MetadataReportError,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    SCHEMA_VERSION as COVER_AUTOMATIC_DECISION_SCHEMA,
)
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.human_decision import COVER_SELECTION_AUTHORITY_SCHEMA
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.reviewer_access import REVIEWER_ACCESS_SCHEMA
from tests.support.cover_retention import add_owner_retry_events, retained_cover_case
from tests.support.metadata_report_schemas import (
    PRE_2038_COVER_SELECTION_AUTHORITIES_SQL,
    PRE_2038_SCHEMA,
    PRE_2097_DESCRIPTION_ADVICE_ATTEMPTS_SQL,
    PRE_2097_REVIEWER_ACCESS_SECRETS_SQL,
    PRIOR_ATTENTION_FACT_OBJECTS,
    PRIOR_ATTENTION_FACT_SOURCE_SQL,
    PRIOR_AUTOMATIC_DECISIONS_SQL,
    PRIOR_CURRENT_REVIEW_PACKAGES_SQL,
    PRIOR_HUMAN_DECISIONS_SQL,
    PRIOR_REVIEW_CASE_FIELD_FACTS_INSERT_SQL,
    PRIOR_REVIEW_PREPARATION_PRESENTATION_SQL,
    PRIOR_REVIEW_SCANS_SQL,
    PRIOR_REVIEW_TRANSITIONS_SQL,
    PRIOR_REVIEW_WORK_SQL,
    pre_2038_attention_objects,
    undo_2038_tables,
    undo_2252_field_facts,
    undo_2833_pending_retry,
)
from tests.support.report_schema_version import CURRENT_REPORT_SCHEMA


def test_real_producer_roundtrip_replay_history_and_restart(tmp_path: Path) -> None:
    with retained_cover_case(tmp_path) as (repository, service, case, report):
        expanded = repository.current_cover_consideration_document(case.review_case_id)
        assert expanded is not None
        row = repository._connection.execute(
            "SELECT document,document_digest FROM cover_considerations"
        ).fetchone()
        stored = json.loads(row[0])
        assert "report_document" not in stored
        assert (
            stored["report_document_digest"]
            == hashlib.sha256(report.to_json().encode()).hexdigest()
        )
        assert row[1] == hashlib.sha256(expanded.encode()).hexdigest()
        assert (
            expand_cover_consideration(
                row[0],
                report.to_json(),
                stored["report_document_digest"],
                row[1],
                report.report_id,
            )
            == expanded
        )
        assert len(row[0].encode()) < len(expanded.encode())
        service.ensure(
            case.review_case_id,
            report.to_json(),
            next(value for value in case.proposals if value["destination"] == "cover"),
        )
        assert repository._connection.execute(
            "SELECT count(*) FROM cover_considerations"
        ).fetchone() == (1,)
        assert (
            repository.latest_cover_consideration_document(case.review_case_id)
            == expanded
        )
        assert (
            repository.current_cover_consideration(
                case.review_case_id, json.loads(expanded)["replay_digest"]
            )
            == expanded
        )
        history = repository.cover_consideration_history(case.review_case_id)
        assert history[0]["consideration_document"] == expanded
        for source in report.cover_sources:
            assert source.artifact is not None
            assert repository.artifact_is_referenced(source.artifact.original_digest)
            assert repository.artifact_is_referenced(source.artifact.preview_digest)
        with pytest.raises(sqlite3.IntegrityError):
            repository._connection.execute("DELETE FROM metadata_reports")
        repository._connection.rollback()
    reopened = open_repository(tmp_path / "application.sqlite3", create=False)
    try:
        assert (
            reopened.current_cover_consideration_document(case.review_case_id)
            == expanded
        )
        assert reopened.cover_consideration_history(case.review_case_id) == history
    finally:
        reopened.close()


@pytest.mark.parametrize(
    "corruption",
    (
        "missing_report",
        "wrong_report",
        "report_digest",
        "document_digest",
        "embedded",
        "missing_digest",
        "noncanonical",
        "oversize",
    ),
)
def test_compact_expansion_refuses_invalid_binding(
    tmp_path: Path, corruption: str
) -> None:
    with retained_cover_case(tmp_path) as (repository, _service, _case, report):
        document, digest = repository._connection.execute(
            "SELECT document,document_digest FROM cover_considerations"
        ).fetchone()
        report_document = report.to_json()
        report_digest = hashlib.sha256(report_document.encode()).hexdigest()
        value = json.loads(document)
        if corruption == "missing_report":
            report_document = cast(str, None)
        elif corruption == "wrong_report":
            report_document = report_document.replace('"item-1"', '"other-item"')
        elif corruption == "report_digest":
            report_digest = "0" * 64
        elif corruption == "document_digest":
            digest = "0" * 64
        elif corruption == "embedded":
            value["report_document"] = report_document
            document = _canonical_json(value)
        elif corruption == "missing_digest":
            del value["report_document_digest"]
            document = _canonical_json(value)
        elif corruption == "noncanonical":
            document += " "
        else:
            value["padding"] = "x" * 12_582_912
            document = _canonical_json(value)
        with pytest.raises(
            MetadataReportError, match="cover consideration is unavailable"
        ):
            expand_cover_consideration(
                document, report_document, report_digest, digest, report.report_id
            )


def _expansion(
    row: tuple[Any, ...], parse: Callable[[str], MetadataReport] | None
) -> object:
    """What expanding these bound texts gives: the text, or each refusal under it."""
    try:
        return expand_cover_consideration(*row, parse_report=parse)
    except MetadataReportError as error:
        chain: list[tuple[type, str]] = []
        found: BaseException | None = error
        while found is not None:
            chain.append((type(found), str(found)))
            found = found.__cause__
        return chain


@pytest.mark.parametrize(
    ("damage", "refused"),
    (
        ("none", 0),
        ("nan", 0),
        # Of a key named twice the last is read, and written once.
        ("repeated key", 2),
        ("another report's id", 3),
        ("another report", 3),
        ("report text", 4),
        ("report shape", 3),
        ("over the limit once expanded", 3),
        ("digest", 2),
        ("surrogate", 2),
    ),
)
def test_a_held_report_expands_and_refuses_as_a_parsed_one(
    tmp_path: Path, damage: str, refused: int
) -> None:
    """The start's parser spares compacting what it expanded, only where that
    would have passed: every refusal keeps its text and its causes (#2852)."""
    with retained_cover_case(tmp_path) as (repository, _service, _case, report):
        ((stored,),) = repository._connection.execute(
            "SELECT document FROM cover_considerations"
        )
    value, text = json.loads(stored), report.to_json()
    report_id = report.report_id
    if damage == "nan":
        value["padding"] = float("nan")
    elif damage == "surrogate":
        value["padding"] = "\ud800"
    elif damage == "another report's id":
        value["report_id"] = report_id = "report_" + "0" * 64
    elif damage == "another report":
        text = text.replace('"item-1"', '"other-item"')
    elif damage == "report text":
        text += "]"
    elif damage == "report shape":
        text = "{}"
    value["report_document_digest"] = hashlib.sha256(text.encode()).hexdigest()
    if damage == "over the limit once expanded":
        value["padding"] = ""
        room = 12_582_912 - len(_canonical_json(value).encode())
        value["padding"] = "x" * (room - 1)
    document = _canonical_json(value)
    if damage == "repeated key":
        document = '{"candidates":[],' + document[1:]
    if damage == "surrogate":
        document = json.dumps(value, separators=(",", ":"), sort_keys=True)
    expanded = {**value, "report_document": text}
    del expanded["report_document_digest"]
    digest = hashlib.sha256(
        _canonical_json(expanded).encode("utf-8", "surrogatepass")
    ).hexdigest()
    if damage == "digest":
        digest = "0" * 64
    row = (document, text, value["report_document_digest"], digest, report_id)
    alone = _expansion(row, None)
    assert _expansion(row, MetadataReport.from_json) == alone
    assert _expansion(row, lru_cache(maxsize=1)(MetadataReport.from_json)) == alone
    if refused:
        assert len(cast("list[object]", alone)) == refused
    else:
        assert json.loads(cast(str, alone)).keys() == expanded.keys()


@pytest.mark.parametrize("populated", (False, True))
def test_actual_embedded_predecessor_refused_without_mutation(
    tmp_path: Path, populated: bool
) -> None:
    fixture = json.loads(
        (
            Path(__file__).parents[1]
            / "fixtures/cover-consideration-embedded-report.json"
        ).read_text()
    )
    assert fixture["source_sha"] == "3b11eefebd70ecf7d26015cc9e3f6ff78e95521c"
    database = tmp_path / "predecessor.sqlite"
    connection = sqlite3.connect(database)
    support = Path(__file__).parents[1]
    # The producer also predates #1245's report discriminator, #1252's proposal
    # and decision policy literals, which its own DDL carried, and #1253's
    # field-fact clause.
    with (
        patch.multiple(schema, **cast("dict[str, Any]", PRE_2038_SCHEMA)),
        patch.object(
            schema, "_COVER_CONSIDERATIONS_SQL", fixture["cover_considerations_sql"]
        ),
        patch.object(
            schema,
            "_PROPOSAL_SETS_SQL",
            json.loads(
                (
                    support
                    / "support/proposal_predecessors/fixed-conservative-v33.json"
                ).read_text()
            )["proposal_sets_ddl"],
        ),
        patch.object(
            schema,
            "_SHADOW_DECISION_OUTCOMES_SQL",
            json.loads((support / "fixtures/series-strip-guard-v20.json").read_text())[
                "shadow_decision_outcomes_sql"
            ],
        ),
        patch.object(
            schema,
            "_REPORTS_SQL",
            schema._REPORTS_SQL.replace(
                f"= '{CURRENT_REPORT_SCHEMA}'", "= 'metadata-report-v49'"
            ),
        ),
        patch.object(
            schema,
            "_REVIEW_CASE_FIELD_FACTS_INSERT_SQL",
            PRIOR_REVIEW_CASE_FIELD_FACTS_INSERT_SQL,
        ),
        patch.object(schema, "_HUMAN_DECISIONS_SQL", PRIOR_HUMAN_DECISIONS_SQL),
        patch.object(schema, "_REVIEW_TRANSITIONS_SQL", PRIOR_REVIEW_TRANSITIONS_SQL),
        patch.object(schema, "_AUTOMATIC_DECISIONS_SQL", PRIOR_AUTOMATIC_DECISIONS_SQL),
        patch.object(
            schema,
            "_REVIEW_PREPARATION_PRESENTATION_SQL",
            PRIOR_REVIEW_PREPARATION_PRESENTATION_SQL,
        ),
        patch.object(schema, "_ATTENTION_FACT_OBJECTS", PRIOR_ATTENTION_FACT_OBJECTS),
        patch.object(
            schema, "_ATTENTION_FACT_SOURCE_SQL", PRIOR_ATTENTION_FACT_SOURCE_SQL
        ),
        patch.object(schema, "_REVIEW_WORK_SQL", PRIOR_REVIEW_WORK_SQL),
        patch.object(schema, "_REVIEW_SCANS_SQL", PRIOR_REVIEW_SCANS_SQL),
        patch.object(
            schema, "_CURRENT_REVIEW_PACKAGES_SQL", PRIOR_CURRENT_REVIEW_PACKAGES_SQL
        ),
        patch.object(schema, "_PACKAGE_POSITION_OBJECTS", ()),
        # It predates the ledger's record (#2040).
        patch.object(schema, "_create_ledger_state", lambda connection: None),
        # Its reviewer access CHECK names v3 (#1372 moved it).
        patch.object(
            schema,
            "_REVIEWER_ACCESS_SQL",
            schema._REVIEWER_ACCESS_SQL.replace(
                f"'{REVIEWER_ACCESS_SCHEMA}'", "'reviewer-access-v3'"
            ),
        ),
        # Its key table held OpenRouter's key only, and a description ran on
        # Codex or OpenRouter (#2097).
        patch.object(
            schema,
            "_REVIEWER_ACCESS_SECRETS_SQL",
            PRE_2097_REVIEWER_ACCESS_SECRETS_SQL,
        ),
        patch.dict(
            schema._DESCRIPTION_ADVICE_TABLES,
            {"description_advice_attempts": PRE_2097_DESCRIPTION_ADVICE_ATTEMPTS_SQL},
        ),
    ):
        schema._create_schema(connection)
    # The owner selection CHECK names the version this inventory recorded.
    undo_2038_tables(
        connection,
        PRE_2038_COVER_SELECTION_AUTHORITIES_SQL.replace(
            f"'{COVER_SELECTION_AUTHORITY_SCHEMA}'", "'cover-selection-authority-v2'"
        ).replace(
            f"'{COVER_AUTOMATIC_DECISION_SCHEMA}'", "'cover-automatic-decision-v3'"
        ),
    )
    # The producer predates #1199's report browse facts, #1202's
    # history indexes, #1204's indexes, #1211's case indexes, #1232's
    # attention facts, #1363's retained covers and #1355's level storage.
    connection.executescript(
        "".join(
            f"DROP {kind.upper()} {name};"
            for kind, name, _ in reversed(
                pre_2038_attention_objects(PRIOR_ATTENTION_FACT_OBJECTS)
            )
        )
        + "DROP TABLE library_visit;"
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
    )
    undo_2252_field_facts(connection)
    undo_2833_pending_retry(connection)
    rows = connection.execute(
        "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
    ).fetchall()
    assert (
        hashlib.sha256(
            json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest()
        == fixture["schema_inventory_sha256"]
    )
    if populated:
        # These are complete rows from the actual base producer, not a current
        # fixture relabelled as a predecessor. All foreign keys remain valid.
        for table, rows in fixture["populated_rows"].items():
            connection.executemany(
                'INSERT OR REPLACE INTO "'
                + table
                + '" VALUES('
                + ",".join("?" for _ in rows[0])
                + ")",
                rows,
            )
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    connection.commit()
    connection.close()
    before = database.read_bytes()
    # It has no ledger record, so startup asks for a clean rebuild (ADR-0108).
    with pytest.raises(LedgerRebuildRequired):
        open_repository(database, create=False)
    assert database.read_bytes() == before


def test_publication_report_mismatch_rolls_back(tmp_path: Path) -> None:
    with retained_cover_case(tmp_path) as (repository, _service, case, report):
        original = repository.current_cover_consideration_document(case.review_case_id)
        assert original is not None
        value = json.loads(original)
        value["consideration_id"] = "cover_consideration_" + "9" * 64
        value["supersedes_id"] = json.loads(original)["consideration_id"]
        value["report_document"] = report.to_json() + " "
        with pytest.raises(MetadataReportError, match="invalid"):
            repository.record_cover_consideration(
                _canonical_json(value),
                review_case_id=case.review_case_id,
                report_id=report.report_id,
                replay_digest=value["replay_digest"],
                supersedes_id=value["supersedes_id"],
                occurred_at=11,
            )
        assert not repository._connection.in_transaction
        assert (
            repository.current_cover_consideration_document(case.review_case_id)
            == original
        )
        assert repository._connection.execute(
            "SELECT count(*) FROM cover_considerations"
        ).fetchone() == (1,)
        with pytest.raises(MetadataReportError, match="invalid"):
            compact_cover_consideration(original, report.to_json() + " ")


@pytest.mark.parametrize(
    ("corruption", "retry"),
    (
        ("missing_report", True),
        ("report_bytes", True),
        ("report_digest", True),
        # The automatic preparation alone, which asked no reviewer: its row
        # is left out only while valid, so a broken report binding is still
        # refused (#2320). A report's bytes are checked in Python only, so
        # that case needs the visible retry row.
        ("missing_report", False),
        ("report_digest", False),
    ),
    ids=(
        "missing_report",
        "report_bytes",
        "report_digest",
        "missing_report_no_retry",
        "report_digest_no_retry",
    ),
)
@pytest.mark.parametrize("cached", (False, True))
def test_selected_read_and_activity_refuse_corrupt_canonical_report(
    tmp_path: Path, corruption: str, retry: bool, cached: bool
) -> None:
    with (
        retained_cover_case(tmp_path) as (repository, _service, case, report),
        ExitStack() as stack,
    ):
        # The fixture's automatic preparation asked no reviewer, so Activity
        # shows no row for it (#2320). The owner's retry of the same
        # comparison has one, which reads the report this test corrupts.
        if retry:
            add_owner_retry_events(repository._connection, 11)
        reader = repository
        if cached:
            reader = stack.enter_context(
                closing(
                    open_repository(
                        tmp_path / "application.sqlite3",
                        create=False,
                        authority=repository.authority,
                    )
                )
            )
            reader.configure_activity_page_reader(
                ActivityFactStore(tmp_path / "activity-facts.sqlite")
            )
            reader.initialize_activity_facts()
        assert reader.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=25
        )["events"]
        connection = repository._connection
        connection.execute("PRAGMA foreign_keys=OFF")
        if corruption == "missing_report":
            connection.execute("DROP TRIGGER metadata_reports_no_delete")
            connection.execute(
                "DELETE FROM metadata_reports WHERE report_id=?", (report.report_id,)
            )
            connection.execute(schema._NO_DELETE_SQL)
        else:
            connection.execute("DROP TRIGGER metadata_reports_no_update")
            if corruption == "report_bytes":
                connection.execute(
                    "UPDATE metadata_reports SET document=document || ' ' WHERE report_id=?",
                    (report.report_id,),
                )
            else:
                connection.execute(
                    "UPDATE metadata_reports SET document_digest=? WHERE report_id=?",
                    ("0" * 64, report.report_id),
                )
            connection.execute(schema._NO_UPDATE_SQL)
        connection.commit()
        with pytest.raises(MetadataReportError, match="unavailable"):
            repository.current_cover_consideration_document(case.review_case_id)
        with pytest.raises(MetadataReportError, match="unavailable"):
            repository.cover_consideration_history(case.review_case_id)
        with pytest.raises(FieldEffectError, match="persistence"):
            reader.field_effect_activity_page(
                search=None, event_type="all", occurred_after=0, page=1, page_size=25
            )


@pytest.mark.parametrize(
    "mutation", ("embedded", "missing_digest", "wrong_type", "invalid_digest")
)
def test_sqlite_refuses_noncompact_document_shape(
    tmp_path: Path, mutation: str
) -> None:
    with retained_cover_case(tmp_path) as (repository, _service, _case, report):
        connection = repository._connection
        value = json.loads(
            connection.execute("SELECT document FROM cover_considerations").fetchone()[
                0
            ]
        )
        if mutation == "embedded":
            value["report_document"] = report.to_json()
        elif mutation == "missing_digest":
            del value["report_document_digest"]
        elif mutation == "wrong_type":
            value["report_document_digest"] = None
        else:
            value["report_document_digest"] = "z" * 64
        connection.execute("DROP TRIGGER cover_considerations_no_update")
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE cover_considerations SET document=?", (_canonical_json(value),)
            )
        connection.rollback()


def test_expanded_limit_applies_even_when_compact_document_fits(tmp_path: Path) -> None:
    with retained_cover_case(tmp_path) as (repository, _service, _case, report):
        value = json.loads(
            repository._connection.execute(
                "SELECT document FROM cover_considerations"
            ).fetchone()[0]
        )
        value["padding"] = ""
        value["padding"] = "x" * (12_582_912 - len(_canonical_json(value).encode()) - 1)
        stored = _canonical_json(value)
        assert len(stored.encode()) < 12_582_912
        report_digest = value.pop("report_document_digest")
        value["report_document"] = report.to_json()
        expanded = _canonical_json(value)
        assert len(expanded.encode()) > 12_582_912
        with pytest.raises(MetadataReportError, match="unavailable"):
            expand_cover_consideration(
                stored,
                report.to_json(),
                report_digest,
                hashlib.sha256(expanded.encode()).hexdigest(),
                report.report_id,
            )


def test_corrupt_report_sql_type_rolls_back_publication(tmp_path: Path) -> None:
    with retained_cover_case(tmp_path) as (repository, _service, case, report):
        original = repository.current_cover_consideration_document(case.review_case_id)
        assert original is not None
        value = json.loads(original)
        value["supersedes_id"] = value["consideration_id"]
        value["consideration_id"] = "cover_consideration_" + "9" * 64
        connection = repository._connection
        connection.execute("DROP TRIGGER metadata_reports_no_update")
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(
            "UPDATE metadata_reports SET document=CAST(document AS BLOB)"
        )
        connection.execute("PRAGMA ignore_check_constraints=OFF")
        connection.execute(schema._NO_UPDATE_SQL)
        connection.commit()
        with pytest.raises(MetadataReportError, match="cover consideration is invalid"):
            repository.record_cover_consideration(
                _canonical_json(value),
                review_case_id=case.review_case_id,
                report_id=report.report_id,
                replay_digest=value["replay_digest"],
                supersedes_id=value["supersedes_id"],
                occurred_at=11,
            )
        assert not connection.in_transaction
        assert connection.execute(
            "SELECT count(*) FROM cover_considerations"
        ).fetchone() == (1,)


@pytest.mark.parametrize(
    "reader",
    ["current_cover_consideration_document", "current_cover_consideration_level"],
)
def test_current_comparison_readers_hold_the_connection_lock(reader: str) -> None:
    from mechanical_librarian.adapters.persistence.cover_considerations import (
        SQLiteCoverConsiderationRepository,
    )

    method = getattr(SQLiteCoverConsiderationRepository, reader)
    assert getattr(method, "__wrapped__", None) is not None, reader
