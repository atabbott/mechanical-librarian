"""The cold-start report reconciles with the surfaces it summarises.

The workbench script composes the Attention surface's own SQL fragments, so
the first test proves the numbers agree end-to-end through a real repository;
the pure-assembly tests pin the conditional determinism comparison and the
ledger-derived timing; the entry-point test bounds the read-only invocation.
"""

from __future__ import annotations

import io
import json
import os
import re
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
import scripts.cold_start_report as cold_start
import scripts.persistence_census as persistence_census

from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.configuration import (
    CONFIG_SCHEMA,
    ApplicationConfiguration,
    ConfigurationError,
    LibraryConfiguration,
    MediaMountConfiguration,
    ProviderConnectionConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.cover_evidence import CoverSourceKind
from mechanical_librarian.domain.metadata_report import (
    FileFacts,
    MetadataReport,
    TargetFacts,
)
from mechanical_librarian.domain.owner_settings import OwnerSettingsDocument
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.infrastructure.settings_authority import (
    MOUNT_VARIABLE_PREFIX,
    ORIGIN_VARIABLE,
    REVIEW_BOOTSTRAP_SCHEMA,
    review_bootstrap_from_environment,
)
from tests.support.review_cases import _report as _plain_report
from tests.unit.test_bibliographic_bundles import (
    _bibliographic_report,
)
from tests.unit.test_bibliographic_bundles import (
    _source as _bibliographic_source,
)
from tests.unit.test_owner_settings_store import _seed_full_store
from tests.unit.test_shadow_outcome_persistence import _qualified_cover_report


def _configuration() -> ApplicationConfiguration:
    return ApplicationConfiguration(
        connections=(
            TargetConnectionConfiguration(
                "primary", "https://primary.invalid", "/synthetic/primary.secret"
            ),
        ),
        libraries=(
            LibraryConfiguration(
                "ebooks", "primary", "library-a", "ebook", "books", ("hardcover-main",)
            ),
        ),
        mounts=(MediaMountConfiguration("books", "/media/books", "/library", True),),
        providers=(
            ProviderConnectionConfiguration("hardcover-main", False, False, None),
        ),
    )


def _for_item(
    source: MetadataReport,
    item: str,
    identity: str,
    *,
    connection: str | None = None,
    library: str | None = None,
    readable_cover: bool = True,
) -> MetadataReport:
    return MetadataReport.create(
        target=TargetFacts(
            connection or source.target.connection,
            library or source.target.library,
            item,
            source.target.fields,
        ),
        file=FileFacts(0, identity * 64, source.file.content_digest),
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        cover_sources=tuple(
            value
            for value in source.cover_sources
            if readable_cover or value.kind is not CoverSourceKind.ABS
        ),
    )


def _empty_snapshot() -> dict[str, object]:
    return {
        "libraries": [],
        "attention_fields": [],
        "stored_attention_fields": [],
        "stored_attention_works": [],
        "automatic_decisions": [],
        "current_cover_pointer_libraries": [],
        "provider_lanes": [],
        "unmatched_works": [],
        "not_matched_works": [],
        "scans": [],
        "work_states": [],
        "absences": [],
        "duplicates": [],
        "agreement": [],
        "audiobooks": [],
        "dispatches": [],
    }


def _publish_current_cover_consideration(
    repository: SQLiteMetadataReportRepository,
    *,
    root: Path,
    connection: str,
    library: str,
    item: str,
    identity: str,
) -> str:
    qualified, _proposal = _qualified_cover_report(root)
    report = _for_item(
        qualified,
        item,
        identity,
        connection=connection,
        library=library,
        # Without its readable current cover the work's cover asks; a
        # readable one is kept without asking (#1310).
        readable_cover=False,
    )
    proposal = evaluate_report(report)
    repository.publish(report, lambda: True)
    repository.publish_proposal(proposal)
    admission = json.loads(repository.admit_review_case(proposal))
    review_case_id = cast("str", admission["review_case_id"])
    detail = InspectCurrentReviewCase(repository).run(review_case_id)
    cover_field = next(
        field
        for field in cast("list[dict[str, object]]", detail["fields"])
        if field["destination"] == "cover"
    )
    cover_result = next(
        dict(result)
        for result in cast("list[dict[str, object]]", proposal.to_data()["results"])
        if result["destination"] == "cover"
    )
    cover_result["proposal_id"] = cover_field["proposal_id"]
    artifacts = CoverArtifactStore(root / "artifacts", create=False)
    preview_digests = {
        source.artifact.artifact_id: source.artifact.preview_digest
        for source in report.cover_sources
        if source.artifact is not None
    }
    service = CoverConsiderationService(
        repository,
        read_preview=lambda artifact, _variant: artifacts.read_preview_digest(
            preview_digests[artifact]
        ),
        read_preview_digest=artifacts.read_preview_digest,
        clock=lambda: 1,
    )
    repository.bind_cover_consideration_currentness(lambda *_identity: False)
    service.update_policy(service._policy)
    consideration = service.ensure(review_case_id, report.to_json(), cover_result)
    assert consideration["consideration_id"]
    return review_case_id


def test_snapshot_reconciles_with_the_attention_surface_and_redacts() -> None:
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "application.sqlite3"
        repository = open_repository(database)
        attention_work = _bibliographic_report(
            current_title="Mistborn Secret History",
            providers=(
                _bibliographic_source(
                    "catalogue", "edition-1", titles=(), series="Mistborn"
                ),
            ),
        )
        repository.publish(attention_work, lambda: True)
        proposal = evaluate_report(attention_work)
        repository.publish_proposal(proposal)
        repository.admit_review_case(proposal)
        duplicate = _plain_report("Duplicate copy", "9", "1", actionable=False)
        for item, identity in (("copy-one", "2"), ("copy-two", "3")):
            copy = _for_item(duplicate, item, identity)
            repository.publish(copy, lambda: True)
            copy_proposal = evaluate_report(copy)
            repository.publish_proposal(copy_proposal)
            status = json.loads(repository.admit_review_case(copy_proposal))["status"]
            assert status == "no_case"
        pending = _for_item(
            _plain_report("Pending work", "7", "8", actionable=False),
            "pending-item",
            "7",
        )
        repository.publish(pending, lambda: True)
        surface_count = repository.count_current_attention_fields(None)
        repository.close()

        connection = cold_start._open_read_only(database)
        try:
            snapshot = cold_start.cold_start_snapshot(connection)
        finally:
            connection.close()

        assert surface_count == 1
        assert len(cast("list[object]", snapshot["attention_fields"])) == surface_count
        assert cast("list[object]", snapshot["libraries"]) == [
            ("primary", "ebooks", 3, 1)
        ]
        assert cast("list[object]", snapshot["unmatched_works"]) == [
            ("primary", "ebooks", 2)
        ]
        # The two caseless copies and the pending report carry no provider
        # evidence, so Library's Not matched lens holds all three (#1407).
        assert cast("list[object]", snapshot["not_matched_works"]) == [
            ("primary", "ebooks", "no_match", 3)
        ]

        report = cold_start.assemble_cold_start_report(
            _configuration(),
            snapshot,
            (
                7,
                (
                    ("primary", "ebooks", "singular-supported", "epub", 3),
                    ("primary", "ebooks", "needs-attention", "pdf", 1),
                ),
            ),
            {"books": {"epub": 3}},
            1000,
        )
        again = cold_start.assemble_cold_start_report(
            _configuration(),
            snapshot,
            (
                7,
                (
                    ("primary", "ebooks", "singular-supported", "epub", 3),
                    ("primary", "ebooks", "needs-attention", "pdf", 1),
                ),
            ),
            {"books": {"epub": 3}},
            1000,
        )
        assert report == again

        assert report["schema_version"] == cold_start.COLD_START_REPORT_SCHEMA
        assert report["catalogue_generation"] == 7
        assert report["totals"] == {
            "works": 3,
            "attention_works": 1,
            "quiet_works": 2,
            "quiet_fraction": 0.6667,
            "attention_unavailable_reason": None,
        }
        assert report["determinism"] == {
            "duplicate_groups_compared": 1,
            "divergent_groups": 0,
        }
        assert report["zero_lane_providers"] == ["hardcover-main"]
        library = cast("list[dict[str, object]]", report["libraries"])[0]
        assert library["connection"] == "primary"
        assert library["library"] == "ebooks"
        assert library["works"] == {
            "current_total": 3,
            "attention": 1,
            "quiet": 2,
            "ledger_total": 0,
            "ready": 0,
            "blocked": 0,
            "absences": {},
        }
        attention = cast("dict[str, object]", library["attention_fields"])
        assert attention["total"] == 1
        assert attention["by_destination"] == {"series": 1}
        assert sum(cast("dict[str, int]", attention["by_class"]).values()) == 1
        assert library["providers"] == [
            {"provider": "hardcover-main", "lanes": {}, "zero_lane": True},
            {"provider": "catalogue", "lanes": {"candidates": 1}, "zero_lane": False},
        ]
        assert library["works_without_provider_candidates"] == 2
        assert library["not_matched"] == {
            "total": 3,
            "by_reason": {"refused": 0, "unavailable": 0, "no_match": 3},
            "moved_from_no_attention_needed": 3,
        }
        # With no cover consideration the stored basis is the live one.
        assert library["attention_stored_basis"] == {
            "basis": "stored_cover_authority",
            "non_cover_fields": attention,
            "cover_fields_with_owner_actions": 0,
            "works": 1,
            "per_case": library["attention_per_case"],
        }
        # One ebook case holds the one series field (#1310).
        assert library["attention_per_case"] == {
            "audiobook": {
                basis: {"cases": 0, "fields": 0, "fields_per_case": None}
                for basis in ("with_covers", "without_covers")
            },
            "ebook": {
                basis: {"cases": 1, "fields": 1, "fields_per_case": 1.0}
                for basis in ("with_covers", "without_covers")
            },
        }
        fidelity = cast("dict[str, object]", library["scan_fidelity"])
        assert fidelity["mount"] == "books"
        assert fidelity["mount_files_by_extension"] == {"epub": 3}
        assert fidelity["target_items_by_classification"] == {
            "needs-attention": 1,
            "singular-supported": 3,
        }
        assert fidelity["target_items_by_format"] == {"epub": 3, "pdf": 1}

        serialized = json.dumps(report, ensure_ascii=False)
        for leaked in (
            "Mistborn",
            "Duplicate copy",
            "copy-one",
            "copy-two",
            "Pending work",
            "item-1",
            "edition-1",
        ):
            assert leaked not in serialized


def test_an_epub_narrator_field_is_not_attention_the_product_hides() -> None:
    """The report counts only fields the interface shows (#1310).

    An EPUB's narrators field asking for the owner is never shown, so it is in
    neither the product's count nor either basis's field rows.
    """
    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "application.sqlite3"
        repository = open_repository(database)
        attention_work = _bibliographic_report(
            current_title="Mistborn Secret History",
            providers=(
                _bibliographic_source(
                    "catalogue", "edition-1", titles=(), series="Mistborn"
                ),
            ),
        )
        repository.publish(attention_work, lambda: True)
        proposal = evaluate_report(attention_work)
        repository.publish_proposal(proposal)
        repository.admit_review_case(proposal)
        assert (
            repository._connection.execute(
                "UPDATE review_case_field_facts SET unresolved_choice=1,"
                "has_owner_decision_actions=1 WHERE destination='narrators'"
            ).rowcount
            == 1
        )
        surface_count = repository.count_current_attention_fields(None)
        repository.close()

        connection = cold_start._open_read_only(database)
        try:
            snapshot = cold_start.cold_start_snapshot(connection)
        finally:
            connection.close()

    assert surface_count == 1
    for rows in (snapshot["attention_fields"], snapshot["stored_attention_fields"]):
        assert [row[2] for row in cast("list[tuple[object, ...]]", rows)] == ["series"]


def test_attention_per_case_splits_media_covers_and_rounds() -> None:
    """Cases by medium; a cover leaves its case only when it was alone."""

    def row(case: str, destination: str, medium: str) -> tuple[object, ...]:
        return ("primary", "books", destination, "ask", (), None, case, medium)

    counts = cold_start._attention_per_case(
        [
            row("one", "cover", "audiobook"),
            row("one", "series", "audiobook"),
            row("two", "cover", "audiobook"),
            row("three", "genres", "audiobook"),
            row("three", "description", "audiobook"),
            row("four", "title", "ebook"),
        ]
    )

    assert counts == {
        ("primary", "books"): {
            "audiobook": {
                "with_covers": {"cases": 3, "fields": 5, "fields_per_case": 1.67},
                "without_covers": {"cases": 2, "fields": 3, "fields_per_case": 1.5},
            },
            "ebook": {
                "with_covers": {"cases": 1, "fields": 1, "fields_per_case": 1.0},
                "without_covers": {"cases": 1, "fields": 1, "fields_per_case": 1.0},
            },
        }
    }


def test_current_cover_pointer_marks_attention_counts_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A held cover asks; a suggested one would not be attention (#1363 S9).
    from mechanical_librarian.application import cover_policy
    from tests.support.cover_producers import held_measured_stage

    monkeypatch.setattr(cover_policy, "elect_measured_covers", held_measured_stage)
    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    attention_work = _bibliographic_report(
        current_title="Mistborn Secret History",
        providers=(
            _bibliographic_source(
                "catalogue", "edition-1", titles=(), series="Mistborn"
            ),
        ),
    )
    repository.publish(attention_work, lambda: True)
    attention_proposal = evaluate_report(attention_work)
    repository.publish_proposal(attention_proposal)
    repository.admit_review_case(attention_proposal)
    cover_case_id = _publish_current_cover_consideration(
        repository,
        root=tmp_path / "current-cover",
        connection="primary",
        library="ebooks",
        item="private-cover-item",
        identity="c",
    )
    current_consideration = json.loads(
        cast(
            "str",
            repository.current_cover_consideration_document(cover_case_id),
        )
    )
    repository.bind_current_cover_authority(
        cast("str", current_consideration["policy_reference"]),
        cast("str", current_consideration["replay_reference"]),
    )
    assert repository.count_current_attention_fields(None) == 2
    repository.bind_current_cover_authority(
        "cover_policy_" + "d" * 64,
        "cover_replay_" + "e" * 64,
    )
    assert repository.count_current_attention_fields(None) == 1
    repository.close()
    before = database.read_bytes()

    connection = cold_start._open_read_only(database)
    try:
        snapshot = cold_start.cold_start_snapshot(connection)
    finally:
        connection.close()
    census_connection = persistence_census._open_read_only(database)
    try:
        plans = persistence_census._plans(census_connection)
    finally:
        census_connection.close()

    assert database.read_bytes() == before
    assert snapshot["current_cover_pointer_libraries"] == [("primary", "ebooks")]
    assert "steps" in plans["library_work_counts"]
    assert "steps" in plans["attention_field_rows"]
    assert "steps" in plans["attention_field_count"]
    report = cold_start.assemble_cold_start_report(
        _configuration(), snapshot, None, {}, 1000
    )
    assert report["totals"] == {
        "works": 2,
        "attention_works": None,
        "quiet_works": None,
        "quiet_fraction": None,
        "attention_unavailable_reason": "current_cover_authority_unavailable",
    }
    library = cast("list[dict[str, object]]", report["libraries"])[0]
    assert library["works"] == {
        "current_total": 2,
        "attention": None,
        "quiet": None,
        "ledger_total": 0,
        "ready": 0,
        "blocked": 0,
        "absences": {},
    }
    assert library["attention_fields"] is None
    assert (
        library["attention_unavailable_reason"] == "current_cover_authority_unavailable"
    )
    # The stored authority is the one the surface counted two fields under:
    # the series conflict, and the cover whose stored consideration is ready.
    assert library["attention_stored_basis"] == {
        "basis": "stored_cover_authority",
        "non_cover_fields": {
            "total": 1,
            "by_destination": {"series": 1},
            "by_cause": {"no_safe_bibliographic_combination": 1},
            "by_class": {"conflict": 1},
        },
        "cover_fields_with_owner_actions": 1,
        "works": 2,
        "per_case": {
            "audiobook": {
                basis: {"cases": 0, "fields": 0, "fields_per_case": None}
                for basis in ("with_covers", "without_covers")
            },
            # Two cases, one field each; without covers the cover-only case
            # is no case (#1310).
            "ebook": {
                "with_covers": {"cases": 2, "fields": 2, "fields_per_case": 1.0},
                "without_covers": {"cases": 1, "fields": 1, "fields_per_case": 1.0},
            },
        },
    }
    assert library["attention_per_case"] is None
    assert library["works_without_provider_candidates"] == 0
    assert library["not_matched"] == {
        "total": 0,
        "by_reason": {"refused": 0, "unavailable": 0, "no_match": 0},
        "moved_from_no_attention_needed": 0,
    }
    serialized = json.dumps(report)
    assert "private-cover-item" not in serialized
    assert "edition-3" not in serialized
    assert "cover_policy_" not in serialized
    assert "cover_replay_" not in serialized


def test_historical_and_unconfigured_cover_pointers_do_not_hide_totals(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    attention_work = _bibliographic_report(
        current_title="Mistborn Secret History",
        providers=(
            _bibliographic_source(
                "catalogue", "edition-1", titles=(), series="Mistborn"
            ),
        ),
    )
    repository.publish(attention_work, lambda: True)
    attention_proposal = evaluate_report(attention_work)
    repository.publish_proposal(attention_proposal)
    repository.admit_review_case(attention_proposal)
    _publish_current_cover_consideration(
        repository,
        root=tmp_path / "historical-cover",
        connection="primary",
        library="ebooks",
        item="historical-cover-item",
        identity="c",
    )
    replacement = _for_item(
        _plain_report("Current quiet replacement", "8", "9", actionable=False),
        "historical-cover-item",
        "d",
    )
    repository.publish(replacement, lambda: True)
    replacement_proposal = evaluate_report(replacement)
    repository.publish_proposal(replacement_proposal)
    assert json.loads(repository.admit_review_case(replacement_proposal))["status"] == (
        "retired"
    )
    _publish_current_cover_consideration(
        repository,
        root=tmp_path / "unconfigured-cover",
        connection="retired",
        library="archive",
        item="unconfigured-cover-item",
        identity="e",
    )
    repository.close()
    before = database.read_bytes()

    connection = cold_start._open_read_only(database)
    try:
        assert connection.execute(
            "SELECT count(*) FROM current_cover_considerations"
        ).fetchone() == (2,)
        snapshot = cold_start.cold_start_snapshot(connection)
    finally:
        connection.close()

    assert database.read_bytes() == before
    assert snapshot["current_cover_pointer_libraries"] == [("retired", "archive")]
    report = cold_start.assemble_cold_start_report(
        _configuration(), snapshot, None, {}, 1000
    )
    assert report["totals"] == {
        "works": 2,
        "attention_works": 1,
        "quiet_works": 1,
        "quiet_fraction": 0.5,
        "attention_unavailable_reason": None,
    }
    library = cast("list[dict[str, object]]", report["libraries"])[0]
    assert library["attention_unavailable_reason"] is None
    assert cast("dict[str, object]", library["attention_fields"])["total"] == 1


def test_duplicate_determinism_is_conditioned_on_target_context() -> None:
    snapshot = _empty_snapshot()
    snapshot["duplicates"] = [
        # Same bytes, same target context, different results: nondeterminism.
        ("primary", "ebooks", "digest-1", "context-a", "results-1"),
        ("primary", "ebooks", "digest-1", "context-a", "results-2"),
        # Same bytes but different target context: a different input, so the
        # differing results are expected and the group is not even compared.
        ("primary", "ebooks", "digest-2", "context-a", "results-1"),
        ("primary", "ebooks", "digest-2", "context-b", "results-2"),
        # Same bytes, same context, same results: compared and clean.
        ("primary", "ebooks", "digest-3", "context-a", "results-1"),
        ("primary", "ebooks", "digest-3", "context-a", "results-1"),
    ]
    report = cold_start.assemble_cold_start_report(
        _configuration(), snapshot, None, {}, 0
    )
    assert report["determinism"] == {
        "duplicate_groups_compared": 2,
        "divergent_groups": 1,
    }


def test_duplicate_determinism_is_scoped_to_one_configured_library() -> None:
    snapshot = _empty_snapshot()
    snapshot["duplicates"] = [
        ("primary", "ebooks", "digest", "context", "results-1"),
        ("secondary", "ebooks", "digest", "context", "results-2"),
    ]
    report = cold_start.assemble_cold_start_report(
        _configuration(), snapshot, None, {}, 0
    )
    assert report["determinism"] == {
        "duplicate_groups_compared": 0,
        "divergent_groups": 0,
    }


def test_duplicate_groups_compare_quiet_proposal_results() -> None:
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE current_review_packages ("
        "connection_name TEXT,library_name TEXT,report_id TEXT,"
        "proposal_set_id TEXT,outcome TEXT);"
        "CREATE TABLE metadata_reports ("
        "report_id TEXT,content_digest TEXT,document TEXT);"
        "CREATE TABLE proposal_sets (proposal_set_id TEXT,document TEXT);"
    )
    report = json.dumps({"target": {"fields": {"title": "same"}}})
    for number, outcome in enumerate(("defer", "keep"), start=1):
        report_id = f"report-{number}"
        proposal_id = f"proposal-{number}"
        connection.execute(
            "INSERT INTO metadata_reports VALUES(?,?,?)",
            (report_id, "digest", report),
        )
        connection.execute(
            "INSERT INTO proposal_sets VALUES(?,?)",
            (proposal_id, json.dumps({"results": [{"outcome": outcome}]})),
        )
        connection.execute(
            "INSERT INTO current_review_packages VALUES(?,?,?,?,?)",
            ("primary", "ebooks", report_id, proposal_id, "no_case"),
        )

    groups = cold_start._duplicate_groups(connection)
    connection.close()

    assert len(groups) == 2
    assert all(group[4] != "null" for group in groups)
    assert groups[0][4] != groups[1][4]


def test_headline_totals_include_only_configured_libraries() -> None:
    snapshot = _empty_snapshot()
    snapshot["libraries"] = [
        ("primary", "ebooks", 2, 1),
        ("retired", "old-library", 50, 20),
    ]
    report = cold_start.assemble_cold_start_report(
        _configuration(), snapshot, None, {}, 0
    )
    assert report["totals"] == {
        "works": 2,
        "attention_works": 1,
        "quiet_works": 1,
        "quiet_fraction": 0.5,
        "attention_unavailable_reason": None,
    }


def test_reused_scan_ledger_is_hidden_until_discovery_refreshes_it() -> None:
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE review_preparation_scans ("
        "scan_id TEXT,connection_name TEXT,library_name TEXT,"
        "catalogue_generation INTEGER);"
        "CREATE TABLE review_preparation_work ("
        "scan_id TEXT,connection_name TEXT,library_name TEXT,"
        "state TEXT,updated_at INTEGER);"
        "CREATE TABLE review_preparation_absences (scan_id TEXT,kind TEXT);"
        "INSERT INTO review_preparation_scans VALUES("
        "'scan','primary','ebooks',NULL);"
        "INSERT INTO review_preparation_work VALUES("
        "'scan','primary','ebooks','complete',100);"
        "INSERT INTO review_preparation_absences VALUES('scan','retired');"
    )
    assert cold_start._rows(connection, cold_start._WORK_STATE_COUNTS_SQL) == []
    assert cold_start._rows(connection, cold_start._ABSENCE_COUNTS_SQL) == []

    connection.execute("UPDATE review_preparation_scans SET catalogue_generation=7")
    assert cold_start._rows(connection, cold_start._WORK_STATE_COUNTS_SQL) == [
        ("primary", "ebooks", 1, 0, 1, 100, 100)
    ]
    assert cold_start._rows(connection, cold_start._ABSENCE_COUNTS_SQL) == [
        ("primary", "ebooks", "retired", 1)
    ]
    connection.close()


def test_timing_derives_from_the_scan_request_and_the_work_ledger() -> None:
    snapshot = _empty_snapshot()
    snapshot["scans"] = [("scan-1", "primary", "ebooks", "running", 10, 1000, 4600)]
    snapshot["work_states"] = [("primary", "ebooks", 4, 1, 6, 1600, 4600)]
    report = cold_start.assemble_cold_start_report(
        _configuration(), snapshot, None, {}, 0
    )
    library = cast("list[dict[str, object]]", report["libraries"])[0]
    assert library["timing"] == {
        "requested_at": 1000,
        "first_ready_seconds": 600,
        "elapsed_seconds": 3600,
        "works_per_hour": 4.0,
        "projected_remaining_seconds": 5400,
    }
    assert library["scan"] == {
        "state": "running",
        "discovered_total": 10,
        "requested_at": 1000,
        "updated_at": 4600,
    }
    works = cast("dict[str, object]", library["works"])
    assert works["ready"] == 4
    assert works["blocked"] == 1
    assert works["ledger_total"] == 6


def test_main_reads_existing_state_and_remaps_mounts() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "application.sqlite3"
        repository = open_repository(database)
        work = _plain_report("Runner work", "5", "6", actionable=False)
        repository.publish(work, lambda: True)
        proposal = evaluate_report(work)
        repository.publish_proposal(proposal)
        status = json.loads(repository.admit_review_case(proposal))["status"]
        assert status == "no_case"
        repository.close()
        before = database.read_bytes()
        from mechanical_librarian.adapters.persistence.provider_recovery import (
            SQLiteProviderRecoveryStore,
        )

        recovery = root / "provider-recovery.sqlite"
        SQLiteProviderRecoveryStore.open(recovery).close()
        recovery_before = recovery.read_bytes()
        mount_root = root / "books"
        mount_root.mkdir()
        (mount_root / "one.epub").write_bytes(b"a")
        (mount_root / "two.EPUB").write_bytes(b"b")
        (mount_root / "notes.txt").write_bytes(b"c")
        (mount_root / "alias.epub").symlink_to("one.epub")
        config = root / "config.json"
        config.write_text(
            json.dumps(
                {
                    "schema_version": CONFIG_SCHEMA,
                    "provider_recovery_generation": 1,
                    "connections": [
                        {
                            "name": "primary",
                            "adapter": "audiobookshelf",
                            "endpoint": "https://primary.invalid",
                            "secret_file": str(root / "primary.secret"),
                        }
                    ],
                    "libraries": [
                        {
                            "name": "ebooks",
                            "connection": "primary",
                            "library_id": "library-a",
                            "mount": "books",
                            "provider_connections": ["hardcover-main"],
                        }
                    ],
                    "mounts": [
                        {
                            "name": "books",
                            "container_path": "/media/books",
                            "service_path": "/library/books",
                            "read_only": True,
                        }
                    ],
                    "providers": [
                        {
                            "name": "hardcover-main",
                            "adapter": "hardcover",
                            "enabled": False,
                            "cover_enabled": False,
                            "secret_file": None,
                        }
                    ],
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )

        output = io.StringIO()
        code = cold_start.main(
            [
                "--config",
                str(config),
                "--database",
                str(database),
                "--catalogue",
                str(root / "missing-catalogue"),
                "--mount-root",
                f"books={mount_root}",
                "--recovery-database",
                str(recovery),
            ],
            stdout=output,
        )

        assert code == 0
        assert before == database.read_bytes()
        assert recovery_before == recovery.read_bytes()
        report = json.loads(output.getvalue())
        assert report["schema_version"] == cold_start.COLD_START_REPORT_SCHEMA
        assert report["catalogue_generation"] is None
        assert report["totals"]["works"] == 1
        library = report["libraries"][0]
        fidelity = library["scan_fidelity"]
        assert fidelity["mount_files_by_extension"] == {"epub": 2, "txt": 1}
        assert fidelity["target_items_by_classification"] is None
        assert {"jobs": 0, "groups": []} == report["recovery_jobs"]
        assert 1 == library["dispatches"]["items"]
        assert "Runner work" not in output.getvalue()


@pytest.mark.parametrize(
    "opener",
    (cold_start._open_read_only, persistence_census._open_read_only),
)
def test_read_only_database_uris_encode_filename_syntax(
    tmp_path: Path,
    opener: Callable[[Path], sqlite3.Connection],
) -> None:
    database = tmp_path / "application#copy.sqlite3"
    writable = sqlite3.connect(database)
    writable.execute("CREATE TABLE marker (value INTEGER)")
    writable.execute("INSERT INTO marker VALUES(7)")
    writable.commit()
    writable.close()

    connection = opener(database)
    assert connection.execute("SELECT value FROM marker").fetchone() == (7,)
    connection.close()
    assert not (tmp_path / "application").exists()


def test_mount_census_is_unavailable_when_the_file_cap_is_exceeded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "one.epub").write_bytes(b"1")
    (tmp_path / "two.epub").write_bytes(b"2")
    monkeypatch.setattr(cold_start, "_MAX_MOUNT_WALK_FILES", 1)
    assert cold_start._count_mount_files(tmp_path) is None


def test_mount_census_is_unavailable_when_a_directory_cannot_be_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreadable_walk(
        _root: Path,
        *,
        onerror: Callable[[OSError], None],
    ) -> Iterator[tuple[str, list[str], list[str]]]:
        onerror(PermissionError())
        return iter(())

    monkeypatch.setattr(os, "walk", unreadable_walk)
    assert cold_start._count_mount_files(tmp_path) is None


_STORE_SECRETS = (
    "target-secret-1234",
    "provider-secret-1234",
    "$argon2id$synthetic",
    "owner@example.invalid",
    "https://library.example.invalid",
)


def _write_bootstrap(path: Path, mounts: list[dict[str, object]] | None = None) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": REVIEW_BOOTSTRAP_SCHEMA,
                "canonical_origin": "http://localhost:8080",
                "mounts": (
                    [
                        {
                            "name": "books",
                            "container_path": "/media/books",
                            "service_path": "/library/books",
                            "read_only": True,
                        }
                    ]
                    if mounts is None
                    else mounts
                ),
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_environment(path: Path, *lines: str) -> Path:
    """The container's variables as ``docker inspect`` prints them: the
    image's own beside the bootstrap's, and a trailing empty line."""
    path.write_text(
        "\n".join(
            [
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/bin",
                *(
                    lines
                    or (
                        f"{ORIGIN_VARIABLE}=http://localhost:8080",
                        f"{MOUNT_VARIABLE_PREFIX}BOOKS=/library/books:/media/books",
                    )
                ),
                "HOME=/nonexistent",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def test_the_environment_file_states_the_bootstrap_copy(tmp_path: Path) -> None:
    assert cold_start.environment_bootstrap(
        _write_environment(tmp_path / "environment.txt")
    ) == cold_start._review_bootstrap(_write_bootstrap(tmp_path / "bootstrap.json"))


def test_the_environment_file_is_read_line_by_line(tmp_path: Path) -> None:
    """A byte-order mark, empty lines, an "=" or a form feed in a value and a
    repeated name outside the prefix are all read as docker inspect meant."""
    path = tmp_path / "environment.txt"
    path.write_bytes(
        "\ufeff".encode()
        + "\n".join(
            [
                f"{ORIGIN_VARIABLE}=http://localhost:8080",
                "",
                "PATH=/usr/bin",
                "PATH=/bin",
                "",
                f"{MOUNT_VARIABLE_PREFIX}X=/srv/a=b:/media/x",
                f"{MOUNT_VARIABLE_PREFIX}Y=/srv/c\x0cd:/media/y",
                "",
                "",
            ]
        ).encode()
    )
    bootstrap = cold_start.environment_bootstrap(path)
    assert bootstrap.canonical_origin == "http://localhost:8080"
    assert [
        (mount.name, mount.service_path, mount.container_path)
        for mount in bootstrap.mounts
    ] == [("x", "/srv/a=b", "/media/x"), ("y", "/srv/c\x0cd", "/media/y")]


@pytest.mark.parametrize(
    ("line", "number"),
    [
        ("secret continuation", 3),
        ("  ", 3),
        (f" {ORIGIN_VARIABLE}=http://secret.test", 3),
        ("=secret", 3),
        ("1SECRET=x", 3),
        ("SECRET-NAME=x", 3),
        ("SECRET", 3),
    ],
)
def test_a_line_that_is_not_name_equals_value_is_refused_by_number(
    tmp_path: Path, line: str, number: int
) -> None:
    path = _write_environment(
        tmp_path / "environment.txt", f"{ORIGIN_VARIABLE}=http://localhost:8080", line
    )
    with pytest.raises(ConfigurationError) as refusal:
        cold_start.environment_bootstrap(path)
    assert str(refusal.value) == cold_start.MALFORMED_ENVIRONMENT_LINE.format(
        number=number
    )
    assert "secret" not in str(refusal.value).lower()


def test_a_prefixed_name_given_twice_is_refused(tmp_path: Path) -> None:
    name = f"{MOUNT_VARIABLE_PREFIX}BOOKS"
    path = _write_environment(
        tmp_path / "environment.txt",
        f"{ORIGIN_VARIABLE}=http://localhost:8080",
        f"{name}=/secret/a:/media/books",
        f"{name}=/secret/b:/media/books",
    )
    with pytest.raises(ConfigurationError) as refusal:
        cold_start.environment_bootstrap(path)
    assert str(refusal.value) == cold_start.REPEATED_ENVIRONMENT_VARIABLE.format(
        variable=name
    )
    assert "secret" not in str(refusal.value)


def test_a_development_name_given_twice_is_passed_over(tmp_path: Path) -> None:
    path = _write_environment(
        tmp_path / "environment.txt",
        f"{ORIGIN_VARIABLE}=http://localhost:8080",
        "ML_REACT_ASSET_DIR=/tmp/a",
        "ML_REACT_ASSET_DIR=/tmp/b",
    )
    assert cold_start.environment_bootstrap(path) == (
        review_bootstrap_from_environment({ORIGIN_VARIABLE: "http://localhost:8080"})
    )


def _seed_store_with_one_work(database: Path) -> None:
    repository, _ = _seed_full_store(database)
    store = cast(SQLiteMetadataReportRepository, repository)
    work = _plain_report("Runner work", "5", "6", actionable=False)
    store.publish(work, lambda: True)
    proposal = evaluate_report(work)
    store.publish_proposal(proposal)
    store.admit_review_case(proposal)
    store.close()


@pytest.mark.parametrize("source", ["--bootstrap", "--environment"])
def test_main_reads_saved_settings_and_bootstrap_mounts(
    tmp_path: Path, source: str
) -> None:
    database = tmp_path / "application.sqlite3"
    _seed_store_with_one_work(database)
    before = database.read_bytes()
    bootstrap = (
        _write_bootstrap(tmp_path / "review-bootstrap.json")
        if source == "--bootstrap"
        else _write_environment(tmp_path / "environment.txt")
    )
    bootstrap_before = bootstrap.read_bytes()
    from mechanical_librarian.adapters.persistence.provider_recovery import (
        SQLiteProviderRecoveryStore,
    )

    recovery = tmp_path / "provider-recovery.sqlite"
    SQLiteProviderRecoveryStore.open(recovery).close()
    recovery_before = recovery.read_bytes()
    mount_root = tmp_path / "books"
    mount_root.mkdir()
    (mount_root / "one.epub").write_bytes(b"a")
    (mount_root / "two.EPUB").write_bytes(b"b")
    (mount_root / "notes.txt").write_bytes(b"c")
    entries_before = sorted(path.name for path in tmp_path.iterdir())

    output = io.StringIO()
    code = cold_start.main(
        [
            source,
            str(bootstrap),
            "--database",
            str(database),
            "--catalogue",
            str(tmp_path / "missing-catalogue"),
            "--mount-root",
            f"books={mount_root}",
            "--recovery-database",
            str(recovery),
        ],
        stdout=output,
    )

    assert code == 0
    assert before == database.read_bytes()
    assert bootstrap_before == bootstrap.read_bytes()
    assert recovery_before == recovery.read_bytes()
    assert entries_before == sorted(path.name for path in tmp_path.iterdir())
    report = json.loads(output.getvalue())
    assert report["schema_version"] == cold_start.COLD_START_REPORT_SCHEMA
    assert report["totals"]["works"] == 1
    (library,) = report["libraries"]
    assert (library["connection"], library["library"]) == ("primary", "ebooks")
    assert library["scan_fidelity"]["mount_files_by_extension"] == {
        "epub": 2,
        "txt": 1,
    }
    assert sorted(provider["provider"] for provider in library["providers"]) == [
        "books",
        "open",
    ]
    text = output.getvalue()
    assert "Runner work" not in text
    for secret in _STORE_SECRETS:
        assert secret not in text


def test_store_configuration_is_the_runtime_projection(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    repository, _ = _seed_full_store(database)
    cast(SQLiteMetadataReportRepository, repository).close()
    before = database.read_bytes()
    bootstrap = cold_start._review_bootstrap(
        _write_bootstrap(tmp_path / "review-bootstrap.json")
    )
    connection = cold_start._open_read_only(database)
    try:
        configuration = cold_start._store_configuration(connection, bootstrap)
        assert not connection.in_transaction
    finally:
        connection.close()

    assert before == database.read_bytes()
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "application.sqlite3",
        "review-bootstrap.json",
    ]
    (library,) = configuration.libraries
    assert (
        library.connection,
        library.name,
        library.mount,
        library.provider_connections,
    ) == ("primary", "ebooks", "books", ("books", "open"))
    assert [mount.name for mount in configuration.mounts] == ["books"]
    assert all(item.secret_file is None for item in configuration.connections)
    assert all(item.secret_file is None for item in configuration.providers)
    assert configuration.review is not None
    assert configuration.review.canonical_origin == "http://localhost:8080"


def test_store_configuration_accepts_a_library_without_a_mount(
    tmp_path: Path,
) -> None:
    """A saved library may name no mount; the runtime accepts it, so must the report."""
    database = tmp_path / "application.sqlite3"
    repository, _ = _seed_full_store(database)
    connection = cast(SQLiteMetadataReportRepository, repository)._connection
    (encoded,) = connection.execute("SELECT document FROM owner_settings").fetchone()
    document = json.loads(encoded)
    document["libraries"][0]["mount"] = None
    connection.execute(
        "UPDATE owner_settings SET document=?",
        (_canonical_json(OwnerSettingsDocument.model_validate(document).model_dump()),),
    )
    connection.commit()
    cast(SQLiteMetadataReportRepository, repository).close()
    bootstrap = cold_start._review_bootstrap(
        _write_bootstrap(tmp_path / "review-bootstrap.json", mounts=[])
    )
    read_only = cold_start._open_read_only(database)
    try:
        configuration = cold_start._store_configuration(read_only, bootstrap)
    finally:
        read_only.close()

    (library,) = configuration.libraries
    assert library.mount is None
    assert configuration.mounts == ()


def _refusal_arguments(case: str, root: Path) -> list[str]:
    database = root / "application.sqlite3"
    catalogue = ["--catalogue", str(root / "catalogue.sqlite3")]
    if case in {"C8", "C9", "C10"}:
        if case == "C8":
            open_repository(database).close()
        else:
            repository, _ = _seed_full_store(database)
            cast(SQLiteMetadataReportRepository, repository).close()
        mounts = {
            "C8": None,
            "C9": [],
            "C10": [
                {
                    "name": "books",
                    "container_path": "media/books",
                    "service_path": "/library/books",
                    "read_only": True,
                }
            ],
        }[case]
        bootstrap = _write_bootstrap(root / "review-bootstrap.json", mounts)
        return ["--bootstrap", str(bootstrap), "--database", str(database), *catalogue]
    if case != "C3":
        database.write_bytes(b"")
    config = root / "config.json"
    bootstrap_path = root / "review-bootstrap.json"
    environment = root / "environment.txt"
    if case in {"C5", "C7"}:
        config.write_text("{", encoding="utf-8")
        bootstrap_path.write_text("{", encoding="utf-8")
    if case == "C12":
        _write_environment(environment, f"{ORIGIN_VARIABLE}=http://secret.test/path")
    if case == "C13":
        environment.write_bytes(b"\xff")
    if case == "C15":
        _write_environment(
            environment,
            f"{ORIGIN_VARIABLE}=http://localhost:8080",
            "secret second line",
        )
    if case == "C16":
        _write_environment(
            environment,
            f"{ORIGIN_VARIABLE}=http://secret.test",
            f"{ORIGIN_VARIABLE}=http://localhost:8080",
        )
    settings = {
        "C1": ["--config", str(config), "--bootstrap", str(bootstrap_path)],
        "C11": ["--environment", str(environment)],
        "C12": ["--environment", str(environment)],
        "C13": ["--environment", str(environment)],
        "C14": ["--environment", str(environment), "--bootstrap", str(bootstrap_path)],
        "C15": ["--environment", str(environment)],
        "C16": ["--environment", str(environment)],
        "C2": [],
        "C3": ["--config", str(config)],
        "C4": ["--config", str(config)],
        "C5": ["--config", str(config)],
        "C6": ["--bootstrap", str(bootstrap_path)],
        "C7": ["--bootstrap", str(bootstrap_path)],
    }[case]
    return [*settings, "--database", str(database), *catalogue]


@pytest.mark.parametrize(
    ("case", "message"),
    (
        (
            "C1",
            "Give only one of --config, --environment and --bootstrap. An install "
            "with config.json reads its settings from that file alone.",
        ),
        (
            "C2",
            "Give --config a copy of config.json. If settings are saved in the "
            "app, give --environment a file of the container's variables "
            "instead, or --bootstrap a copy of review-bootstrap.json if the "
            "install mounts one.",
        ),
        (
            "C3",
            "No file at the --database path. Give it a copy of application.sqlite3.",
        ),
        ("C4", "No file at the --config path. Give it a copy of config.json."),
        (
            "C5",
            "This checkout cannot read the --config file. Give it a copy of the "
            "config.json this install starts with.",
        ),
        (
            "C6",
            "No file at the --bootstrap path. Give it a copy of review-bootstrap.json.",
        ),
        (
            "C7",
            "This checkout cannot read the --bootstrap file. Give it a copy of "
            "the review-bootstrap.json this install starts with.",
        ),
        (
            "C8",
            "The --database copy holds no saved settings. Finish setup in the "
            "app first, or give --config if the install uses config.json.",
        ),
        (
            "C9",
            "A library uses a media mount that the --environment or --bootstrap "
            "file does not list. Give it the settings this install starts with.",
        ),
        (
            "C10",
            "This checkout cannot combine the settings saved in the --database "
            "copy with the --environment or --bootstrap file. Copy both from an "
            "install built from this checkout.",
        ),
        (
            "C11",
            "No file at the --environment path. Save the container's variables "
            "there with the docker inspect command in "
            "docs/operations/cold-start-report.md.",
        ),
        (
            "C12",
            "The --environment file has a setting this checkout refuses. "
            f"Mechanical Librarian cannot use the value of {ORIGIN_VARIABLE}, "
            "so check it against docs/reference/configuration.md.",
        ),
        (
            "C13",
            "This checkout cannot read the --environment file. Save the "
            "container's variables there with the docker inspect command in "
            "docs/operations/cold-start-report.md.",
        ),
        (
            "C14",
            "Give only one of --config, --environment and --bootstrap. An install "
            "with config.json reads its settings from that file alone.",
        ),
        (
            "C15",
            "The --environment file has a setting this checkout refuses. "
            "Line 3 of the --environment file is not in the form NAME=VALUE, so "
            "save the file again with the docker inspect command in "
            "docs/operations/cold-start-report.md.",
        ),
        (
            "C16",
            "The --environment file has a setting this checkout refuses. "
            f"{ORIGIN_VARIABLE} appears more than once in the --environment "
            "file, so keep only the line with the value the container uses.",
        ),
    ),
)
def test_main_refuses_settings_it_cannot_use(
    tmp_path: Path, case: str, message: str
) -> None:
    arguments = _refusal_arguments(case, tmp_path)
    database = tmp_path / "application.sqlite3"
    before = database.read_bytes() if database.exists() else None
    output = io.StringIO()

    with pytest.raises(SystemExit, match=f"^{re.escape(message)}$") as raised:
        cold_start.main(arguments, stdout=output)

    assert raised.value.code == message
    assert output.getvalue() == ""
    assert (database.read_bytes() if database.exists() else None) == before
    text = str(raised.value.code)
    for secret in _STORE_SECRETS:
        assert secret not in text


def test_main_rejects_a_malformed_mount_root() -> None:
    with pytest.raises(SystemExit, match="invalid --mount-root"):
        cold_start.main(
            [
                "--config",
                "/synthetic/config.json",
                "--database",
                "/synthetic/application.sqlite3",
                "--catalogue",
                "/synthetic/catalogue.sqlite3",
                "--mount-root",
                "books",
            ],
            stdout=io.StringIO(),
        )


def test_not_matched_census_counts_the_lens_by_reason() -> None:
    """The census is Library's Not matched lens, per reason (#1407)."""
    from mechanical_librarian.application.review_web import BrowseReviewLibrary
    from mechanical_librarian.domain.metadata_report import (
        ProviderObservation,
        ProviderStatus,
    )
    from tests.support.audiobook_reports import recording_lookup_hint_report

    with tempfile.TemporaryDirectory() as directory:
        database = Path(directory) / "application.sqlite3"
        repository = open_repository(database)
        source = _plain_report("Unmatched", "4", "5", actionable=False)
        for item, identity, status in (
            ("no-match", "1", ProviderStatus.NO_MATCH),
            ("unavailable", "2", ProviderStatus.UNAVAILABLE),
            ("rate-limited", "3", ProviderStatus.RATE_LIMITED),
        ):
            report = _for_item(source, item, identity)
            repository.publish(
                MetadataReport.create(
                    target=report.target,
                    file=report.file,
                    local_claims=report.local_claims,
                    local_reasons=report.local_reasons,
                    providers=(ProviderObservation("hardcover-main", status),),
                ),
                lambda: True,
            )
        repository.publish(recording_lookup_hint_report(), lambda: True)
        browse = BrowseReviewLibrary(repository)
        lens = browse.library(lens="not_matched", search=None, limit=50, cursor=None)
        repository.close()

        connection = cold_start._open_read_only(database)
        try:
            snapshot = cold_start.cold_start_snapshot(connection)
        finally:
            connection.close()

        rows = cast("list[tuple[object, ...]]", snapshot["not_matched_works"])
        assert sorted(rows) == [
            ("primary", "audio", "refused", 1),
            ("primary", "ebooks", "no_match", 1),
            ("primary", "ebooks", "unavailable", 2),
        ]
        assert (
            sum(cast(int, row[3]) for row in rows)
            == cast("dict[str, int]", lens["counts"])["not_matched"]
        )
        census = cold_start._not_matched(Counter({"unavailable": 2, "no_match": 1}))
        assert census == {
            "total": 3,
            "by_reason": {"refused": 0, "unavailable": 2, "no_match": 1},
            "moved_from_no_attention_needed": 3,
        }


_EMPTY_DISPATCH = {
    "reports": 0,
    "lanes": [],
    "providers": [],
    "audible_rungs": [],
    "band": [],
    "refusal_diagnostic": {"items": 0, "providers": []},
    "near_miss": {"items": 0, "buckets": []},
}


def _dispatch_configuration() -> ApplicationConfiguration:
    configuration = _configuration()
    return ApplicationConfiguration(
        connections=configuration.connections,
        libraries=(
            LibraryConfiguration(
                "audiobooks", "primary", "library-b", "audiobook", "books", ()
            ),
            *configuration.libraries,
        ),
        mounts=configuration.mounts,
        providers=configuration.providers,
    )


def _census_reports() -> tuple[MetadataReport, ...]:
    """Three audiobook reports whose lanes reach every dispatch outcome."""

    from mechanical_librarian.application.metadata_report import (
        MetadataDiscoveryLane,
        MetadataDiscoveryPlan,
        ProviderLaneResult,
        ProviderResult,
        WorkLadderFacts,
        provider_attempt_diagnostics,
        provider_observation,
        with_lane_dispatch,
    )
    from mechanical_librarian.application.provider_evidence import (
        ProviderIncompleteCause,
        ProviderIncompleteCauseRecord,
        ProviderOperationalEvidence,
    )
    from mechanical_librarian.domain.metadata_report import (
        DispatchOutcome,
        ProviderLaneDispatch,
        ProviderLaneObservation,
        ProviderObservation,
        ProviderQueryKind,
        ProviderRequestAccounting,
        ProviderStatus,
        TargetField,
        WorkDispatchLineage,
        work_ladder_diagnostics,
    )
    from mechanical_librarian.domain.work_identity import work_query_ladder
    from tests.support.audiobook_providers import (
        alternative_work_plan,
        asin_plan,
        audio_target,
        work_plan,
    )
    from tests.support.audiobook_reports import (
        audio_local_claims,
        audiobook_candidate,
        target_admission_bases,
    )
    from tests.support.metadata_report_doubles import single_track_audio_facts

    def ladder(lane: MetadataDiscoveryLane) -> tuple[WorkDispatchLineage, ...]:
        return tuple(
            WorkDispatchLineage.from_query(query)
            for query in work_query_ladder(
                lane.title or "", lane.authors, audiobook=True
            )
        )

    def observed(
        name: str,
        authority: str,
        results: tuple[ProviderLaneResult, ...],
        *,
        deadline: bool = False,
        ladders: tuple[WorkLadderFacts, ...] = (),
        refused: int = 0,
    ) -> ProviderObservation:
        causes = (
            (ProviderIncompleteCauseRecord(ProviderIncompleteCause.DEADLINE),)
            if deadline
            else ()
        )
        # A deadline stopped the one request it would have sent, and a refusal
        # is the provider-level diagnostic the product lifts from its lanes.
        observation = provider_observation(
            name,
            results,
            authority=authority,
            diagnostics=(
                provider_attempt_diagnostics(
                    (), status="incomplete", incomplete_causes=causes
                )
                if deadline
                else work_ladder_diagnostics(0, refused)
            ),
            request_accounting=ProviderRequestAccounting(
                int(deadline), undispatched_incomplete=int(deadline)
            ),
        )
        return with_lane_dispatch(
            observation,
            ProviderResult(
                observation,
                evidence=ProviderOperationalEvidence(incomplete_causes=causes),
                work_ladders=ladders,
            ),
            audio=True,
        )

    def report(
        item: str,
        fields: tuple[TargetField, ...],
        plan: MetadataDiscoveryPlan,
        *providers: ProviderObservation,
    ) -> MetadataReport:
        return MetadataReport.create(
            target=TargetFacts("primary", "audiobooks", item, fields),
            file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
            local_claims=plan.local_claims,
            local_reasons=("embedded_tag_duration",),
            providers=tuple(sorted(providers, key=lambda value: value.provider)),
            audio=plan.audio,
        )

    work = replace(work_plan(*audio_local_claims()), audio=single_track_audio_facts())
    (lane,) = work.lanes
    walked = ladder(lane)
    candidate = audiobook_candidate(work.local_claims, provider="audible-admitted")
    disabled = ProviderObservation(
        "second",
        ProviderStatus.DISABLED,
        query_kind=ProviderQueryKind.WORK,
        authority="audible_catalog",
        lanes=(
            ProviderLaneObservation(
                lane.identity,
                lane.kind,
                ProviderStatus.DISABLED,
                lane.input_references,
                dispatch=ProviderLaneDispatch(DispatchOutcome.NOT_DISPATCHED),
            ),
        ),
    )
    first = report(
        "item-1",
        audio_target().fields,
        work,
        observed(
            "audible",
            "audible_catalog",
            (
                ProviderLaneResult(
                    lane,
                    ProviderStatus.NO_MATCH,
                    diagnostics=work_ladder_diagnostics(0, len(walked)),
                    exhausted_dispatch=walked,
                ),
            ),
            ladders=(WorkLadderFacts(lane.identity, len(walked), -1_200),),
            refused=len(walked),
        ),
        observed(
            "audible-admitted",
            "audible_catalog",
            (
                ProviderLaneResult(
                    lane,
                    ProviderStatus.CANDIDATES,
                    (candidate,),
                    dispatch_lineage=walked[0],
                ),
            ),
            ladders=(WorkLadderFacts(lane.identity, 1, 4_000),),
        ),
        observed(
            "audible-empty",
            "audible_catalog",
            (
                ProviderLaneResult(
                    lane,
                    ProviderStatus.NO_MATCH,
                    diagnostics=work_ladder_diagnostics(len(walked), 0),
                    exhausted_dispatch=walked,
                ),
            ),
            ladders=(WorkLadderFacts(lane.identity, len(walked)),),
        ),
        observed(
            "audnexus",
            "audnexus",
            (ProviderLaneResult(lane, ProviderStatus.UNAVAILABLE),),
        ),
        # Refused without walking its whole ladder, so its lane cannot say which.
        observed(
            "hardcover",
            "hardcover",
            (ProviderLaneResult(lane, ProviderStatus.NO_MATCH),),
            refused=1,
        ),
        observed(
            "open_library",
            "open_library",
            (ProviderLaneResult(lane, ProviderStatus.INCOMPLETE),),
            deadline=True,
        ),
        disabled,
    )
    alternative = alternative_work_plan()
    asserted, other = alternative.lanes
    second = report(
        "item-2",
        audio_target("Asserted Title", ("Ada Author",)).fields,
        alternative,
        observed(
            "audible",
            "audible_catalog",
            (
                ProviderLaneResult(
                    asserted,
                    ProviderStatus.NO_MATCH,
                    diagnostics=work_ladder_diagnostics(len(ladder(asserted)), 0),
                    exhausted_dispatch=ladder(asserted),
                ),
                ProviderLaneResult(other, ProviderStatus.CANDIDATE_LIMIT_EXCEEDED),
            ),
            ladders=(
                WorkLadderFacts(asserted.identity, len(ladder(asserted))),
                WorkLadderFacts(other.identity, 1),
            ),
        ),
    )
    asin = asin_plan()
    (asin_lane,) = asin.lanes
    fed = audiobook_candidate(asin.local_claims, provider="audible")
    third = report(
        "item-3",
        audio_target().fields,
        replace(asin, audio=single_track_audio_facts()),
        observed(
            "audible",
            "audible_catalog",
            (
                ProviderLaneResult(
                    asin_lane,
                    ProviderStatus.CANDIDATES,
                    (fed,),
                    admission_bases=target_admission_bases((fed,), "audible_catalog"),
                ),
            ),
        ),
    )
    return first, second, third


def test_the_audiobook_dispatch_census_counts_every_outcome_exactly() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        database = Path(temporary) / "application.sqlite3"
        repository = open_repository(database)
        first, second, third = _census_reports()
        for value in (first, second, third):
            repository.publish(value, lambda: True)
        # The third stays a report-only package, which the census still counts.
        for value in (first, second):
            proposal = evaluate_report(value)
            repository.publish_proposal(proposal)
            repository.admit_review_case(proposal)
        repository.close()
        connection = cold_start._open_read_only(database)
        try:
            outcomes = connection.execute(
                "SELECT outcome FROM current_review_packages ORDER BY item_id"
            ).fetchall()
            snapshot = cold_start.cold_start_snapshot(connection)
        finally:
            connection.close()

    report = cold_start.assemble_cold_start_report(
        _dispatch_configuration(), snapshot, None, {}, 1
    )
    blocks = {
        library["library"]: library["audiobook_dispatch"]
        for library in cast("list[dict[str, object]]", report["libraries"])
    }

    assert ("report_only",) == outcomes[-1]
    assert _EMPTY_DISPATCH == blocks["ebooks"]
    lanes = [
        ("audible", "asin", "admitted", 1),
        ("audible", "work", "empty", 1),
        ("audible", "work", "refused", 1),
        ("audible", "work_alternative", "overflow", 1),
        ("audible-admitted", "work", "admitted", 1),
        ("audible-empty", "work", "empty", 1),
        ("audnexus", "work", "unavailable", 1),
        ("hardcover", "work", "empty_or_refused", 1),
        ("open_library", "work", "starved", 1),
        ("second", "work", "not_dispatched", 1),
    ]
    assert {
        "reports": 3,
        "lanes": [
            {"provider": provider, "lane": lane, "outcome": outcome, "count": count}
            for provider, lane, outcome, count in lanes
        ],
        "providers": [
            {"provider": provider, "class": value, "items": items}
            for provider, value, items in (
                ("audible", "admitted", 1),
                ("audible", "overflow", 1),
                ("audible", "refused", 1),
                ("audible-admitted", "admitted", 1),
                ("audible-empty", "empty", 1),
                ("audnexus", "unavailable", 1),
                ("hardcover", "empty_or_refused", 1),
                ("open_library", "starved", 1),
                ("second", "not_dispatched", 1),
            )
        ],
        "audible_rungs": [
            {"lane": lane, "outcome": outcome, "rungs": 1, "count": count}
            for lane, outcome, count in (
                ("work", "admitted", 1),
                ("work", "empty", 2),
                ("work", "refused", 1),
                ("work_alternative", "overflow", 1),
            )
        ],
        "band": [
            {"provider": provider, "lane": lane, "band": band, "count": count}
            for provider, lane, band, count in (
                ("audible", "asin", "tight", 1),
                ("audible", "work", "none", 2),
                ("audible", "work_alternative", "none", 1),
                ("audible-admitted", "work", "tight", 1),
                ("audible-empty", "work", "none", 1),
                ("audnexus", "work", "none", 1),
                ("hardcover", "work", "none", 1),
                ("open_library", "work", "none", 1),
                ("second", "work", "none", 1),
            )
        ],
        # Both refusing providers answered the first item: one item, and the
        # one whose lane is empty_or_refused counts beside the walked one.
        "refusal_diagnostic": {
            "items": 1,
            "providers": [
                {"provider": "audible", "items": 1},
                {"provider": "hardcover", "items": 1},
            ],
        },
        "near_miss": {
            "items": 2,
            "buckets": [
                {"sign": "+", "range": "3600+", "count": 1},
                {"sign": "-", "range": "900-1800", "count": 1},
            ],
        },
    } == blocks["audiobooks"]
    serialized = json.dumps(blocks["audiobooks"])
    assert "Ember Tide Protocol" not in serialized and "B0SYNE7P1K" not in serialized


@pytest.mark.parametrize(
    ("value", "bucket"),
    (
        (601, ("+", "600-900")),
        (-900, ("-", "600-900")),
        (901, ("+", "900-1800")),
        (-1_800, ("-", "900-1800")),
        (3_600, ("+", "1800-3600")),
        (-3_601, ("-", "3600+")),
    ),
)
def test_near_miss_buckets_close_on_their_upper_bound(
    value: int, bucket: tuple[str, str]
) -> None:
    assert bucket == cold_start._near_miss_bucket(value)


def _timing_file(directory: Path) -> Path:
    from mechanical_librarian.adapters.operational_evidence import LocalTimingStore
    from mechanical_librarian.application.operations import StageTiming

    path = directory / "private" / "stage-timings.json"
    store = LocalTimingStore(path, enabled=True)
    for recorded_at, duration in enumerate((5, 1, 4, 2, 3, 10, 9, 8, 7, 6), 100):
        store.append(StageTiming("provider_search", duration, "provider", recorded_at))
    store.append(StageTiming("cover", 7, "target", 90))
    return path


def test_the_stage_timing_split_reports_nearest_rank_percentiles() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        timings = cold_start._read_stage_timings(_timing_file(Path(temporary)))

    report = cold_start.assemble_cold_start_report(
        _configuration(), _empty_snapshot(), None, {}, 1, timings
    )

    assert {
        "basis": "retained_tail",
        "records": 11,
        "first_recorded_at": 90,
        "last_recorded_at": 109,
        "stages": [
            {
                "stage": "cover",
                "wait_class": "target",
                "count": 1,
                "p50": 7,
                "p95": 7,
                "max": 7,
            },
            {
                "stage": "provider_search",
                "wait_class": "provider",
                "count": 10,
                "p50": 5,
                "p95": 10,
                "max": 10,
            },
        ],
    } == report["stage_timings"]
    assert (
        cold_start.assemble_cold_start_report(
            _configuration(), _empty_snapshot(), None, {}, 1
        )["stage_timings"]
        is None
    )


def test_a_missing_or_unreadable_stage_timing_file_is_refused(
    tmp_path: Path,
) -> None:
    with pytest.raises(SystemExit, match="names no stage-timing file"):
        cold_start._read_stage_timings(tmp_path / "private" / "absent.json")
    path = _timing_file(tmp_path)
    path.chmod(0o644)
    with pytest.raises(SystemExit, match="file is unreadable"):
        cold_start._read_stage_timings(path)


def _outcome_reports() -> tuple[MetadataReport, ...]:
    """Five more audiobooks: one per runtime reason, and two work-only ones.

    The second work-only report's series comes from a provider outside the
    audiobook authorities, so it retains no recording candidate at all.
    """

    from mechanical_librarian.application.metadata_report import (
        MetadataDiscoveryPlan,
        ProviderLaneResult,
        ProviderResult,
        provider_observation,
        with_lane_dispatch,
    )
    from mechanical_librarian.domain.cover_evidence import (
        CoverSource,
        CoverSourceKind,
        CoverSourceState,
        cover_source_id,
    )
    from mechanical_librarian.domain.metadata_report import (
        ProviderRequestAccounting,
        ProviderStatus,
        WorkDispatchLineage,
    )
    from mechanical_librarian.domain.work_identity import work_query_ladder
    from tests.support.audiobook_providers import audio_target, work_plan
    from tests.support.audiobook_reports import (
        audio_local_claims,
        audiobook_candidate,
    )
    from tests.support.metadata_report_doubles import single_track_audio_facts

    plan = replace(work_plan(*audio_local_claims()), audio=single_track_audio_facts())
    unmeasured = replace(
        work_plan(*audio_local_claims(None)), audio=single_track_audio_facts()
    )
    (lane,) = plan.lanes
    first_rung = WorkDispatchLineage.from_query(
        work_query_ladder(lane.title or "", lane.authors, audiobook=True)[0]
    )

    def report(
        item: str,
        duration: str,
        cover: CoverSource | None,
        dispatched: tuple[int, int],
        series: tuple[str, str] | None = None,
        plan: MetadataDiscoveryPlan = plan,
        replays: int = 0,
        source: tuple[str, str] = ("audible", "audible_catalog"),
    ) -> MetadataReport:
        observation = provider_observation(
            source[0],
            (
                ProviderLaneResult(
                    lane,
                    ProviderStatus.CANDIDATES,
                    (
                        audiobook_candidate(
                            plan.local_claims,
                            provider=source[0],
                            duration=duration,
                            series=series,
                        ),
                    ),
                    dispatch_lineage=first_rung,
                ),
            ),
            authority=source[1],
        )
        initial, retry = dispatched
        observation = with_lane_dispatch(
            replace(
                observation,
                request_accounting=ProviderRequestAccounting(
                    initial + replays, initial, retry, replays
                ),
            ),
            ProviderResult(observation),
            audio=True,
        )
        return MetadataReport.create(
            target=TargetFacts("primary", "audiobooks", item, audio_target().fields),
            file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
            local_claims=plan.local_claims,
            local_reasons=("embedded_tag_duration",),
            providers=(observation,),
            cover_sources=() if cover is None else (cover,),
            audio=plan.audio,
        )

    def abs_cover(state: CoverSourceState, scope: str | None = None) -> CoverSource:
        return CoverSource(
            cover_source_id(CoverSourceKind.ABS, "absent"),
            CoverSourceKind.ABS,
            state,
            timeout_scope=scope,
        )

    # 58,244 s locally: 50,000 is outside the loose band and 58,700 inside it.
    return (
        report(
            "item-4",
            "50000.000",
            abs_cover(CoverSourceState.TIMEOUT, "attempted"),
            (3, 1),
            replays=2,
        ),
        report(
            "item-5",
            "58700.000",
            abs_cover(
                CoverSourceState.TIMEOUT, "not_started_due_to_aggregate_deadline"
            ),
            (1, 0),
        ),
        report(
            "item-6",
            "50000.000",
            abs_cover(CoverSourceState.ABSENT),
            (0, 0),
            series=("The Series", "1"),
        ),
        # No composed local runtime, so no candidate's runtime is comparable.
        report("item-7", "58200.000", None, (0, 0), plan=unmeasured),
        report(
            "item-8",
            "50000.000",
            None,
            (0, 0),
            series=("The Series", "2"),
            source=("hardcover", "hardcover"),
        ),
    )


def test_audiobook_outcomes_cover_reads_and_dispatches_count_exactly() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        database = Path(temporary) / "application.sqlite3"
        repository = open_repository(database)
        for value in (*_census_reports(), *_outcome_reports()):
            repository.publish(value, lambda: True)
            # One work-only report reaches a review case; the other does not.
            if value.target.item == "item-6":
                proposal = evaluate_report(value)
                repository.publish_proposal(proposal)
                repository.admit_review_case(proposal)
        repository.close()
        connection = cold_start._open_read_only(database)
        try:
            snapshot = cold_start.cold_start_snapshot(connection)
        finally:
            connection.close()

    base = _dispatch_configuration()
    # Only an enabled provider in the audiobook dispatch set can go unsent:
    # the disabled second Audible and the enabled Google Books and Inventaire
    # connections are not counted, though each has a zero row. iTunes is in
    # the set for its cover (#1779), so it is counted.
    configuration = ApplicationConfiguration(
        connections=base.connections,
        libraries=(
            LibraryConfiguration(
                "audiobooks",
                "primary",
                "library-b",
                "audiobook",
                "books",
                (
                    "audible",
                    "google_books",
                    "hardcover",
                    "inventaire",
                    "open_library",
                    "second",
                    "store",
                ),
            ),
            *base.libraries[1:],
        ),
        mounts=base.mounts,
        providers=(
            ProviderConnectionConfiguration(
                "audible", True, False, None, "audible_catalog", marketplaces=("us",)
            ),
            ProviderConnectionConfiguration(
                "google_books", True, False, None, "google_books"
            ),
            ProviderConnectionConfiguration("hardcover", True, False, None),
            *base.providers,
            ProviderConnectionConfiguration(
                "inventaire", True, False, None, "inventaire"
            ),
            ProviderConnectionConfiguration(
                "open_library",
                True,
                False,
                None,
                "open_library",
                contact_email="operator@example.invalid",
            ),
            ProviderConnectionConfiguration(
                "second", False, False, None, "audible_catalog"
            ),
            ProviderConnectionConfiguration(
                "store", True, False, None, "itunes_search"
            ),
        ),
    )
    report = cold_start.assemble_cold_start_report(configuration, snapshot, None, {}, 1)
    blocks = {
        library["library"]: library
        for library in cast("list[dict[str, object]]", report["libraries"])
    }
    audiobooks = blocks["audiobooks"]

    reasons = {
        "no_retained_recording_candidate": 1,
        "tight_product_refused_by_title": 0,
        "no_comparable_runtime": 1,
        "runtime_contradiction": 1,
        "runtime_near_miss_only_or_mixed": 1,
    }
    assert {
        "reports": 8,
        "recording_admitted": 2,
        "work_only": 2,
        "work_only_cases": 1,
        "evidence_only": {"total": 4, **reasons},
        # Each work-only report is named by the same basis as evidence only.
        "not_recording_admitted": {
            "total": 6,
            **reasons,
            "no_retained_recording_candidate": 2,
            "runtime_contradiction": 2,
        },
        "work_only_by_reason": {
            "no_retained_recording_candidate": 1,
            "tight_product_refused_by_title": 0,
            "no_comparable_runtime": 0,
            "runtime_contradiction": 1,
            "runtime_near_miss_only_or_mixed": 0,
        },
        "hardcover_witness": {
            "no_edition": 8,
            "editions_disagree": 0,
            "unmatched": 0,
            "agrees": 0,
            "challenged": 0,
        },
        "companion": {
            "reports": 0,
            "unreadable": 0,
            "isbn_lane_kept_book": 0,
            "linked_edition": 0,
            "title_alternative": 0,
            "work_fallback": 0,
            "recording_admitted": 0,
        },
        "recording_admission_bases": {
            "target": 2,
            "companion_isbn_work": 0,
            "companion_work": 0,
            "companion_title": 0,
            "path_leaf": 0,
            "title_tag": 0,
        },
    } == audiobooks["audiobook_outcomes"]
    assert {
        "reports": 8,
        "without_read": 5,
        "states": [
            {"state": "absent", "timeout_scope": None, "count": 1},
            {"state": "timeout", "timeout_scope": "attempted", "count": 1},
            {
                "state": "timeout",
                "timeout_scope": "not_started_due_to_aggregate_deadline",
                "count": 1,
            },
        ],
    } == audiobooks["audiobook_cover_reads"]
    zero = {"initial": 0, "retry": 0, "replays": 0}
    configured = {
        "audible",
        "google_books",
        "hardcover",
        "inventaire",
        "open_library",
        "second",
        "store",
    }
    providers = sorted(configured | {"audible-admitted", "audible-empty", "audnexus"})
    assert {
        "items": 8,
        "initial": 4,
        "retry": 1,
        "replays": 2,
        "mean_per_item": 0.62,
        "mean_per_item_with_replays": 0.88,
        "per_item": [
            {"range": name, "items": items}
            for name, items in (
                ("0", 6),
                ("1", 1),
                ("2", 0),
                ("3-5", 1),
                ("6-10", 0),
                ("11-20", 0),
                ("21+", 0),
            )
        ],
        "providers": [
            {
                "provider": name,
                "configured": name in configured,
                "audiobook": (
                    {"initial": 4, "retry": 1, "replays": 2}
                    if name == "audible"
                    else zero
                ),
                "ebook": zero,
            }
            for name in providers
        ],
        # Audible sent items 4 and 5 an initial request and the other six none.
        # Open Library's deadline stopped the one request it would have sent
        # the first item; Hardcover and iTunes had nothing to answer and
        # starved nowhere.
        "never_dispatched": {
            "audiobook_items": 8,
            "items": 8,
            "starved_items": 1,
            "providers": [
                {"provider": "audible", "items": 6, "starved_items": 0},
                {"provider": "hardcover", "items": 8, "starved_items": 0},
                {"provider": "open_library", "items": 8, "starved_items": 1},
                {"provider": "store", "items": 8, "starved_items": 0},
            ],
        },
    } == audiobooks["dispatches"]
    ebooks = blocks["ebooks"]
    assert 0 == cast("dict[str, object]", ebooks["audiobook_outcomes"])["reports"]
    assert {
        "items": 0,
        "initial": 0,
        "retry": 0,
        "replays": 0,
        "mean_per_item": None,
        "mean_per_item_with_replays": None,
        "per_item": [
            {"range": name, "items": 0}
            for name in ("0", "1", "2", "3-5", "6-10", "11-20", "21+")
        ],
        "providers": [
            {
                "provider": "hardcover-main",
                "configured": True,
                "audiobook": zero,
                "ebook": zero,
            }
        ],
        "never_dispatched": {
            "audiobook_items": 0,
            "items": 0,
            "starved_items": 0,
            "providers": [],
        },
    } == ebooks["dispatches"]
    assert None is report["recovery_jobs"]
    assert None is report["recovery_events"]


@pytest.mark.parametrize(
    ("bands", "reason"),
    (
        (frozenset(), "no_retained_recording_candidate"),
        (frozenset({"unstated"}), "no_comparable_runtime"),
        (frozenset({"unstated", "refused_tight"}), "tight_product_refused_by_title"),
        (frozenset({"outside"}), "runtime_contradiction"),
        (frozenset({"loose"}), "runtime_near_miss_only_or_mixed"),
        (frozenset({"loose", "outside"}), "runtime_near_miss_only_or_mixed"),
        (frozenset({"loose", "unstated"}), "runtime_near_miss_only_or_mixed"),
        (frozenset({"unstated", "outside"}), "runtime_near_miss_only_or_mixed"),
        # Current admission admits a tight band, so it never reaches here alone.
        (frozenset({"tight", "outside"}), "runtime_near_miss_only_or_mixed"),
    ),
)
def test_an_evidence_only_audiobook_is_named_by_its_best_bands(
    bands: frozenset[str], reason: str
) -> None:
    assert reason == cold_start._evidence_only_reason(
        bands - {"refused_tight"}, "refused_tight" in bands
    )


def test_automatic_decisions_count_per_library_destination_and_outcome(
    tmp_path: Path,
) -> None:
    from mechanical_librarian.domain.metadata_report import MetadataReport
    from tests.support.evidence_led_titles import (
        isbn_title_report,
        publish_title_case,
    )

    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    titled = MetadataReport.from_json(
        isbn_title_report(
            titles=("Example Title", "Example Title"),
            provider_languages=("English", "en"),
            local_language="UND",
        ).to_json()
    )
    publish_title_case(repository, titled)
    persisted = repository._connection.execute(
        "SELECT destination,json_extract(document,'$.outcome') FROM automatic_decisions"
    ).fetchall()
    repository.close()
    connection = cold_start._open_read_only(database)
    try:
        snapshot = cold_start.cold_start_snapshot(connection)
    finally:
        connection.close()

    report = cold_start.assemble_cold_start_report(
        _dispatch_configuration(), snapshot, None, {}, 1
    )
    decisions = {
        library["library"]: library["automatic_decisions"]
        for library in cast("list[dict[str, object]]", report["libraries"])
    }
    assert [("title", "candidate")] == persisted
    assert {
        "audiobooks": [],
        "ebooks": [{"destination": "title", "outcome": "candidate", "count": 1}],
    } == decisions
    serialized = json.dumps(report)
    for leaked in ("Example Title", "item-1", "review_case_", "alternative_"):
        assert leaked not in serialized


def test_recovery_jobs_count_by_provider_library_and_state(tmp_path: Path) -> None:
    from mechanical_librarian.adapters.persistence.provider_recovery import (
        SQLiteProviderRecoveryStore,
    )

    path = tmp_path / "provider-recovery.sqlite"
    store = SQLiteProviderRecoveryStore.open(path)
    store.close()
    connection = sqlite3.connect(path)
    with connection:
        connection.execute(
            "INSERT INTO provider_recovery_members VALUES('catalogue','hardcover','search')"
        )
        for member, library, state in (
            ("member-1", "ebooks", "queued"),
            ("member-2", "ebooks", "queued"),
            ("member-3", "ebooks", "complete"),
            ("member-4", "audiobooks", "failed"),
        ):
            connection.execute(
                "INSERT INTO provider_recovery_jobs(connection,adapter,scope,"
                "generation,member_id,target_connection,library,item,"
                "file_identity,source_report_id,package_report_id,"
                "package_outcome,lane_ids,state,attempt,dispatch_reason,"
                "dispatch_rank,enrollment_ordinal) VALUES('catalogue','hardcover',"
                "'search',1,?,'primary',?,'item','file','report','report',"
                "'report_only','[]',?,0,'blanket_scan',3,1)",
                (member, library, state),
            )
    connection.close()

    rows = cold_start._read_recovery(path)
    report = cold_start.assemble_cold_start_report(
        _configuration(), _empty_snapshot(), None, {}, 1, recovery=rows
    )
    assert {
        "last_occurred_at": None,
        "last_job_attempt_at": None,
        "providers": [],
        "health_outcomes": [],
    } == report["recovery_events"]

    group = {"provider": "catalogue", "adapter": "hardcover", "connection": "primary"}
    assert {
        "jobs": 4,
        "groups": [
            {**group, "library": "audiobooks", "state": "failed", "count": 1},
            {**group, "library": "ebooks", "state": "complete", "count": 1},
            {**group, "library": "ebooks", "state": "queued", "count": 2},
        ],
    } == report["recovery_jobs"]
    with pytest.raises(SystemExit, match="names no recovery database"):
        cold_start._read_recovery(tmp_path / "absent.sqlite")
    (tmp_path / "other.sqlite").write_bytes(b"")
    with pytest.raises(SystemExit, match="is unreadable"):
        cold_start._read_recovery(tmp_path / "other.sqlite")


def test_recovery_events_count_attempts_requests_and_health(tmp_path: Path) -> None:
    from mechanical_librarian.adapters.persistence.provider_recovery import (
        SQLiteProviderRecoveryStore,
    )

    path = tmp_path / "provider-recovery.sqlite"
    store = SQLiteProviderRecoveryStore.open(path)
    store.close()
    connection = sqlite3.connect(path)
    with connection:
        for row in (
            ("catalogue", "hardcover", "checking", None, 100, "completed", 1, 3),
            ("catalogue", "hardcover", "fanout", None, 110, "completed", 1, 2),
            ("catalogue", "hardcover", "checking", None, 120, "burst_throttled", 2, 1),
            ("catalogue", "hardcover", "checking", None, 130, "transient", 1, None),
            ("catalogue", "hardcover", "checking", None, 140, "no_match", 1, 0),
            ("audio-store", "audible_catalog", "fanout", None, 105, "completed", 1, 4),
            # Scope health: one throttle outcome and one recovery with none.
            ("catalogue", "hardcover", "waiting", 500, 150, "rate_limited", None, None),
            ("catalogue", "hardcover", "recovered", None, 160, None, None, None),
        ):
            provider, adapter, state, eligible, occurred, outcome, attempt, sent = row
            connection.execute(
                "INSERT INTO provider_recovery_events(connection,adapter,scope,"
                "generation,state,attempt,next_eligible_at,occurred_at,outcome,"
                "job_attempt,physical_requests,request_count_status) "
                "VALUES(?,?,'search',1,?,0,?,?,?,?,?,?)",
                (
                    provider,
                    adapter,
                    state,
                    eligible,
                    occurred,
                    outcome,
                    attempt,
                    sent,
                    None
                    if attempt is None
                    else "unknown"
                    if sent is None
                    else "partial"
                    if outcome == "burst_throttled"
                    else "observed",
                ),
            )
    connection.close()

    report = cold_start.assemble_cold_start_report(
        _configuration(),
        _empty_snapshot(),
        None,
        {},
        1,
        recovery=cold_start._read_recovery(path),
    )

    classes = ("throttle", "source_failure", "no_match", "completed")
    assert {
        "last_occurred_at": 160,
        "last_job_attempt_at": 140,
        "providers": [
            {
                "provider": "audio-store",
                "adapter": "audible_catalog",
                "job_attempts": 1,
                "physical_requests": {
                    "total": 4,
                    "by_class": {kind: 4 * (kind == "completed") for kind in classes},
                },
                "request_count_status": {"observed": 1},
                "outcomes": {"completed": 1},
                "classes": {kind: int(kind == "completed") for kind in classes},
            },
            {
                "provider": "catalogue",
                "adapter": "hardcover",
                "job_attempts": 5,
                # An unknown request count adds nothing it cannot state.
                "physical_requests": {
                    "total": 6,
                    "by_class": {
                        "throttle": 1,
                        "source_failure": 0,
                        "no_match": 0,
                        "completed": 5,
                    },
                },
                "request_count_status": {"observed": 3, "partial": 1, "unknown": 1},
                "outcomes": {
                    "burst_throttled": 1,
                    "completed": 2,
                    "no_match": 1,
                    "transient": 1,
                },
                "classes": {
                    "throttle": 1,
                    "source_failure": 1,
                    "no_match": 1,
                    "completed": 2,
                },
            },
        ],
        "health_outcomes": [
            {
                "provider": "catalogue",
                "adapter": "hardcover",
                "outcome": "rate_limited",
                "count": 1,
            }
        ],
    } == report["recovery_events"]
    assert {"jobs": 0, "groups": []} == report["recovery_jobs"]


def test_audiobook_sidecars_count_entries_refusals_echoes_and_disputes() -> None:
    """R2 (#1481): closed codes only, by kind, binding, refusal and field."""
    from dataclasses import replace

    from mechanical_librarian.domain.audio_inspection import (
        AudioInspectionField,
        AudioSidecarBinding,
        AudioSidecarDigest,
        AudioSidecarKind,
        AudioSidecarRefusal,
    )
    from tests.support.metadata_report_doubles import single_track_audio_facts

    def entry(
        name: str,
        kind: AudioSidecarKind,
        binding: AudioSidecarBinding,
        refusals: tuple[AudioSidecarRefusal, ...] = (),
        *,
        echoed: tuple[AudioInspectionField, ...] = (),
        disputed: tuple[AudioInspectionField, ...] = (),
    ) -> AudioSidecarDigest:
        return AudioSidecarDigest(
            name,
            "a" * 64,
            kind,
            binding,
            refusals,
            disputed=disputed,
            echoed=echoed,
        )

    audio = replace(
        single_track_audio_facts(),
        sidecars=(
            entry(
                "book.nfo",
                AudioSidecarKind.NFO,
                AudioSidecarBinding.TRACK,
                (AudioSidecarRefusal.SIDECARS_DISAGREE,),
                disputed=(AudioInspectionField.CONTRIBUTOR,),
            ),
            entry(
                "book.opf",
                AudioSidecarKind.OPF,
                AudioSidecarBinding.TRACK,
                (AudioSidecarRefusal.SIDECARS_DISAGREE,),
                echoed=(AudioInspectionField.ASIN,),
                disputed=(AudioInspectionField.CONTRIBUTOR,),
            ),
            entry(
                "metadata.json",
                AudioSidecarKind.AUDIOBOOKSHELF_RECORD,
                AudioSidecarBinding.FOLDER,
                (AudioSidecarRefusal.TARGET_RECORD,),
            ),
        ),
    )
    with_manifest = (None,) * 10 + (cold_start._sidecar_entries(audio), ())
    without = (None,) * 10 + (
        cold_start._sidecar_entries(single_track_audio_facts()),
        (),
    )

    assert cold_start._audiobook_sidecars([with_manifest, without]) == {
        "reports": 1,
        "entries": [
            {"kind": "audiobookshelf_record", "binding": "folder", "count": 1},
            {"kind": "nfo", "binding": "track", "count": 1},
            {"kind": "opf", "binding": "track", "count": 1},
        ],
        "refusals": {"sidecars_disagree": 2, "target_record": 1},
        "echoed": {"asin": 1},
        "disputed": {"contributor": 2},
        "byte_order_mark": {
            "documents": {},
            "belonging": 0,
            "facts": {},
            "omitted": 0,
        },
    }
    serialized = json.dumps(cold_start._sidecar_entries(audio))
    assert not any(
        name in serialized for name in ("book.nfo", "book.opf", "metadata.json")
    )


def test_audiobook_sidecars_count_initials_spelling() -> None:
    """#1780: the shadow refusal is counted, so #1418 can see the fold's reach."""
    from dataclasses import replace

    from mechanical_librarian.domain.audio_inspection import (
        AudioSidecarBinding,
        AudioSidecarDigest,
        AudioSidecarKind,
        AudioSidecarRefusal,
    )
    from tests.support.metadata_report_doubles import single_track_audio_facts

    audio = replace(
        single_track_audio_facts(),
        sidecars=(
            AudioSidecarDigest(
                "book.opf",
                "a" * 64,
                AudioSidecarKind.OPF,
                AudioSidecarBinding.TRACK,
                (AudioSidecarRefusal.INITIALS_SPELLING,),
            ),
        ),
    )
    row = (None,) * 10 + (cold_start._sidecar_entries(audio), ())

    assert cold_start._audiobook_sidecars([row])["refusals"] == {"initials_spelling": 1}


def test_byte_order_mark_records_are_counted_by_closed_code_only() -> None:
    """T10, controls 8 and 10 (#1796): agreement with the file's own tags.

    A marked JSON agreeing with the tag ASIN, a marked NFO whose narrator
    differs from the tag narrator, one with no tag of its kind, one omitted for
    size and one the shadow pass refused.  No value or name leaves the script.
    """
    from dataclasses import replace

    from mechanical_librarian.domain.audio_inspection import (
        AudioInspectionField,
        AudioSidecarBinding,
        AudioSidecarByteOrderMark,
        AudioSidecarByteOrderMarkFact,
        AudioSidecarDigest,
        AudioSidecarKind,
        AudioSidecarRefusal,
        AudioSidecarStrippedLimit,
    )
    from mechanical_librarian.domain.metadata_report import ClaimKind, LocalClaim
    from tests.support.metadata_report_doubles import single_track_audio_facts

    observed = "Zqx Observed Marker"
    canonical = "Zqx Canonical Marker"

    def tag(kind: ClaimKind, value: str, role: str | None = None) -> LocalClaim:
        return LocalClaim.create(
            kind=kind,
            observed=value,
            canonical=value,
            excerpt=value,
            applicability="not_applicable",
            basis="embedded_tag",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            role=role,
        )

    def entry(
        name: str, kind: AudioSidecarKind, record: AudioSidecarByteOrderMark
    ) -> AudioSidecarDigest:
        return AudioSidecarDigest(
            name,
            "a" * 64,
            kind,
            AudioSidecarBinding.FOLDER,
            byte_order_mark=record,
        )

    fact = AudioSidecarByteOrderMarkFact
    audio = replace(
        single_track_audio_facts(),
        sidecars=(
            entry(
                "zqx-agree.metadata.json",
                AudioSidecarKind.LIBATION,
                AudioSidecarByteOrderMark(
                    facts=(fact(AudioInspectionField.ASIN, "b0synth001", "B0SYNTH001"),)
                ),
            ),
            entry(
                "zqx-differ.nfo",
                AudioSidecarKind.NFO,
                AudioSidecarByteOrderMark(
                    facts=(
                        fact(
                            AudioInspectionField.CONTRIBUTOR,
                            observed,
                            canonical,
                            "narrator",
                        ),
                        fact(AudioInspectionField.SERIES, "Zqx Series", "Zqx Series"),
                    )
                ),
            ),
            entry(
                "zqx-omitted.nfo",
                AudioSidecarKind.NFO,
                AudioSidecarByteOrderMark(facts_omitted=True),
            ),
            entry(
                "zqx-output.cue",
                AudioSidecarKind.CUE,
                AudioSidecarByteOrderMark(
                    omitted=AudioSidecarStrippedLimit.CHILD_OUTPUT
                ),
            ),
            AudioSidecarDigest(
                "zqx-plain.opf",
                "a" * 64,
                AudioSidecarKind.OPF,
                AudioSidecarBinding.FOLDER,
            ),
            entry(
                "zqx-refused.cue",
                AudioSidecarKind.CUE,
                AudioSidecarByteOrderMark(refusals=(AudioSidecarRefusal.OTHER_FILE,)),
            ),
        ),
    )
    claims = (
        tag(ClaimKind.ASIN, "B0SYNTH001"),
        tag(ClaimKind.CONTRIBUTOR, "A Different Tag Narrator", "narrator"),
    )
    entries = cold_start._byte_order_mark_entries(audio, claims)
    rows: list[tuple[object, ...]] = [
        (None,) * 10 + ((), entries),
        (None,) * 10 + ((), ()),
    ]

    aggregate = cold_start._audiobook_sidecars(rows)["byte_order_mark"]

    assert aggregate == {
        "documents": {"cue": 2, "libation": 1, "nfo": 2},
        "belonging": 2,
        "facts": {
            "asin": {"agree": 1, "differ": 0, "no_tag": 0},
            "contributor": {"agree": 0, "differ": 1, "no_tag": 0},
            "series": {"agree": 0, "differ": 0, "no_tag": 1},
        },
        "omitted": 2,
    }
    serialized = json.dumps([entries, aggregate])
    for marker in (observed, canonical, "Zqx Series", "zqx", "B0SYNTH001"):
        assert marker not in serialized

    # Control 10: the script's whole output, not only these rows.
    with tempfile.TemporaryDirectory() as temporary:
        database = Path(temporary) / "application.sqlite3"
        repository = open_repository(database)
        for value in _census_reports():
            repository.publish(value, lambda: True)
        repository.close()
        connection = cold_start._open_read_only(database)
        try:
            snapshot = cold_start.cold_start_snapshot(connection)
        finally:
            connection.close()
    stored = cast("list[tuple[object, ...]]", snapshot["audiobooks"])
    snapshot["audiobooks"] = [stored[0][:11] + (entries,), *stored[1:]]
    report = cold_start.assemble_cold_start_report(
        _dispatch_configuration(), snapshot, None, {}, 1
    )
    [block] = [
        library
        for library in cast("list[dict[str, object]]", report["libraries"])
        if library["library"] == "audiobooks"
    ]
    sidecars = cast("dict[str, object]", block["audiobook_sidecars"])
    assert sidecars["byte_order_mark"] == aggregate
    whole = json.dumps(report)
    for marker in (observed, canonical, "Zqx Series", "zqx", "B0SYNTH001"):
        assert marker not in whole
