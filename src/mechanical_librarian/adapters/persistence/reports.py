"""The metadata-report aggregate.

Owns the append-only `metadata_reports` table, the `current_metadata_reports`
and `current_metadata_report_lineages` pointers that name which report is the
current one for a target, and `metadata_report_cover_references`: the exact
cover sources one report referenced.

`publish` is the first extracted method whose transaction spans aggregates. It
writes the report tables and, when no continuation is supplied, the review
package pointer too. That one review write stays here until the review
aggregate is extracted; the transaction is this method's, so the write is
atomic with the report either way.

The review reads it needs are injected as one narrow typed callable, so this
module depends on a signature rather than importing a sibling aggregate.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path

from mechanical_librarian.adapters.persistence.binding import _LinuxDatabaseBinding
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    answer_written_sql,
)
from mechanical_librarian.adapters.persistence.regeneration_backup import (
    KeptFiles,
    database_kept_files,
    database_lists_artifacts,
)
from mechanical_librarian.adapters.persistence.schema import (
    _FIELD_EFFECT_WAITING_STATES_SQL,
    _report_browse_fact_pairs,
    _require_equal_facts,
    _validate_report_row,
)
from mechanical_librarian.adapters.persistence.transactions import (
    REPORT_SAVEPOINT,
    ConnectionScoped,
    local_operation,
    sqlite_busy,
)
from mechanical_librarian.application.catalogue import TargetConnectionError
from mechanical_librarian.application.metadata_report import (
    CurrentnessError,
    MetadataReportError,
    ReportNotFoundError,
    ReportRepository,
    ReportStorageError,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    ReportValueError,
)

_ReviewPackage = tuple[str | None, str, str | None, int | None, str]


# The owner's covers the ledger keeps, which no regeneration drops (ADR-0108):
# every owner pointer's selection, each work's latest written owner selection,
# every cover answer the record holds, by its original and its preview, and
# every waiting cover plan's desired original.
_LEDGER_COVER_REFERENCE_SQL = (
    "SELECT 1 FROM owner_cover_selections selection "
    "JOIN human_decisions decision ON decision.decision_id=selection.decision_id "
    "WHERE (json_extract(selection.document,'$.candidate_artifact_id')=:artifact "
    "OR json_extract(selection.document,'$.original_sha256')=:digest "
    "OR json_extract(selection.document,'$.preview_sha256')=:digest) AND ("
    "EXISTS (SELECT 1 FROM owner_cover_pointers pointer "
    "WHERE pointer.selection_id=selection.selection_id) "
    "OR EXISTS (SELECT 1 FROM owner_field_answers answer "
    "WHERE answer.cover_selection_id=selection.selection_id) OR ("
    + answer_written_sql("selection.decision_id")
    + " AND NOT EXISTS (SELECT 1 FROM owner_cover_selections later "
    "JOIN human_decisions later_decision "
    "ON later_decision.decision_id=later.decision_id "
    "WHERE later.connection_name=selection.connection_name "
    "AND later.library_name=selection.library_name "
    "AND later.item_id=selection.item_id "
    "AND later_decision.ordinal>decision.ordinal AND "
    + answer_written_sql("later.decision_id")
    + "))) UNION ALL SELECT 1 FROM field_effects plan WHERE plan.destination='cover' "
    "AND (plan.state IN "
    + _FIELD_EFFECT_WAITING_STATES_SQL
    + " OR (plan.state='stale' AND json_extract(plan.document,'$.failure')="
    "'connection')) AND json_extract(plan.document,'$.plan.desired_value')=:artifact "
    "LIMIT 1"
)


class SQLiteReportRepository(ConnectionScoped):
    """Persist and read exact immutable metadata reports."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        binding: _LinuxDatabaseBinding | None = None,
        *,
        current_review_package: Callable[[str, str, str], _ReviewPackage | None],
    ) -> None:
        super().__init__(connection, binding)
        self.current_review_package = current_review_package
        # What the restore point keeps, reused while its folder is unchanged.
        self._kept: KeptFiles | None = None

    def publish(
        self,
        report: MetadataReport,
        currentness: Callable[[], bool],
        expected_current: str | None = None,
        after_publication: Callable[[ReportRepository, MetadataReport], bool | None]
        | None = None,
        *,
        expected_package: tuple[str | None, str, str | None, int | None, str]
        | None = None,
        # The repository handed to `after_publication`. That callback receives
        # the bound repository and calls review-pipeline methods on it, so the
        # composing facade supplies itself rather than this aggregate.
        bound: ReportRepository,
        committed_claim: Callable[[], None] | None = None,
        publication_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> str:
        """Store a report as its item's current one and return its document.

        `after_publication` returns True when it kept what the item has and
        rolled back to `REPORT_SAVEPOINT`: the report is then returned, and
        neither it nor its cover references and facts are stored (#2684).
        """
        if type(report) is not MetadataReport or not callable(currentness):
            raise MetadataReportError("report publication failed")
        document = report.to_json()
        digest = hashlib.sha256(document.encode("utf-8")).hexdigest()
        values = (
            report.report_id,
            report.target.connection,
            report.target.library,
            report.target.item,
            report.file.identity,
            report.file.content_digest,
            report.schema_version,
            digest,
            document,
        )
        transaction = self._transaction("publish")
        try:
            if self._binding is not None:
                self._binding.require_current()
            if currentness() is not True:
                raise CurrentnessError("target or media changed")
            with (
                nullcontext(False) if publication_guard is None else publication_guard()
            ):
                try:
                    transaction.begin()
                    if self._binding is not None:
                        self._binding.require_current()
                    if (
                        expected_package is not None
                        and self.current_review_package(
                            report.target.connection,
                            report.target.library,
                            report.target.item,
                        )
                        != expected_package
                    ):
                        raise CurrentnessError("current review package changed")
                    current = self._connection.execute(
                        "SELECT r.report_id,r.connection_name,r.library_name,r.item_id,r.file_identity,r.content_digest,r.schema_version,r.document_digest,r.document FROM current_metadata_reports c JOIN metadata_reports r ON r.report_id=c.report_id WHERE c.connection_name=? AND c.library_name=? AND c.item_id=? AND c.file_identity=?",
                        values[1:5],
                    ).fetchone()
                    if current is not None:
                        document = _validate_report_row(current)
                        persisted = MetadataReport.from_json(document)
                        if (
                            persisted.target.connection,
                            persisted.target.library,
                            persisted.target.item,
                            persisted.file.identity,
                        ) != values[1:5]:
                            raise MetadataReportError(
                                "persisted current report scope disagrees"
                            )
                        if (
                            persisted.report_id != report.report_id
                            and persisted.report_id != expected_current
                        ):
                            raise CurrentnessError("current report changed")
                    elif expected_current is not None:
                        raise CurrentnessError("current report changed")
                    # Ended with the transaction, by its commit or rollback.
                    self._connection.execute(f"SAVEPOINT {REPORT_SAVEPOINT}")
                    existing = self._connection.execute(
                        "SELECT connection_name,library_name,item_id,file_identity,content_digest,schema_version,document_digest,document FROM metadata_reports WHERE report_id=?",
                        (report.report_id,),
                    ).fetchone()
                    if existing is None:
                        self._connection.execute(
                            "INSERT INTO metadata_reports(report_id,connection_name,library_name,item_id,file_identity,content_digest,schema_version,document_digest,document) VALUES(?,?,?,?,?,?,?,?,?)",
                            values,
                        )
                        for source in report.cover_sources:
                            self._connection.execute(
                                "INSERT INTO metadata_report_cover_references(report_id,source_id,artifact_id,preview_digest,preview_variant) VALUES(?,?,?,?,?)",
                                (
                                    report.report_id,
                                    source.source_id,
                                    None
                                    if source.artifact is None
                                    else source.artifact.artifact_id,
                                    None
                                    if source.artifact is None
                                    else source.artifact.preview_digest,
                                    None
                                    if source.artifact is None
                                    else source.artifact.preview_variant,
                                ),
                            )
                    else:
                        if existing != values[1:]:
                            raise MetadataReportError(
                                "persisted report identity conflicts"
                            )
                        expected_references = tuple(
                            (
                                source.source_id,
                                None
                                if source.artifact is None
                                else source.artifact.artifact_id,
                                None
                                if source.artifact is None
                                else source.artifact.preview_digest,
                                None
                                if source.artifact is None
                                else source.artifact.preview_variant,
                            )
                            for source in report.cover_sources
                        )
                        actual_references = tuple(
                            self._connection.execute(
                                "SELECT source_id,artifact_id,preview_digest,preview_variant FROM metadata_report_cover_references WHERE report_id=? ORDER BY source_id",
                                (report.report_id,),
                            )
                        )
                        if tuple(sorted(expected_references)) != actual_references:
                            raise MetadataReportError(
                                "persisted report cover references conflict"
                            )
                        # Reselecting a stored report makes its browse facts
                        # readable again, so they are checked as open checks a
                        # participating row's (#1199).
                        _require_equal_facts(
                            self._connection,
                            _report_browse_fact_pairs("=:key"),
                            parameters={"key": report.report_id},
                            materialized=True,
                        )
                    self._connection.execute(
                        "INSERT INTO current_metadata_reports(connection_name,library_name,item_id,file_identity,report_id) VALUES(?,?,?,?,?) "
                        "ON CONFLICT(connection_name,library_name,item_id,file_identity) DO UPDATE SET report_id=excluded.report_id",
                        (*values[1:5], report.report_id),
                    )
                    self._connection.execute(
                        "INSERT INTO current_metadata_report_lineages(connection_name,library_name,item_id,report_id) VALUES(?,?,?,?) "
                        "ON CONFLICT(connection_name,library_name,item_id) DO UPDATE SET report_id=excluded.report_id",
                        (
                            report.target.connection,
                            report.target.library,
                            report.target.item,
                            report.report_id,
                        ),
                    )
                    if after_publication is None:
                        self._connection.execute(
                            "INSERT INTO current_review_packages(connection_name,library_name,item_id,proposal_set_id,report_id,review_case_id,checkpoint,outcome) VALUES(?,?,?,NULL,?,NULL,NULL,'report_only') "
                            "ON CONFLICT(connection_name,library_name,item_id) DO UPDATE SET proposal_set_id=NULL,report_id=excluded.report_id,review_case_id=NULL,checkpoint=NULL,outcome='report_only'",
                            (
                                report.target.connection,
                                report.target.library,
                                report.target.item,
                                report.report_id,
                            ),
                        )
                    kept = (
                        after_publication is not None
                        and after_publication(bound, report) is True
                    )
                    if self._binding is not None:
                        self._binding.require_current()
                    transaction.commit(after_commit=committed_claim)
                except BaseException:
                    transaction.rollback()
                    raise
            return values[-1] if kept else self.get(report.report_id)
        except BaseException as error:
            transaction.rollback()
            failure = error
        if isinstance(failure, (TargetConnectionError, MetadataReportError)):
            raise failure
        if isinstance(failure, sqlite3.Error):
            # Busy is retryable only once the scope and its connection are
            # proven released, so nothing of this publication remains (#2024).
            try:
                released = (
                    not transaction.started and not self._connection.in_transaction
                )
            except sqlite3.Error:
                released = False
            busy = released and sqlite_busy(failure)
            raise ReportStorageError(busy=busy) from failure
        if isinstance(failure, Exception):
            raise MetadataReportError(
                "report publication precondition failed"
            ) from failure
        raise failure from None

    @local_operation
    def get(self, report_id: str) -> str:
        try:
            row = self._connection.execute(
                "SELECT report_id,connection_name,library_name,item_id,file_identity,content_digest,schema_version,document_digest,document FROM metadata_reports WHERE report_id=?",
                (report_id,),
            ).fetchone()
            if row is None:
                raise MetadataReportError("persisted report is unavailable")
            document = _validate_report_row(row)
            return document
        except (sqlite3.Error, ReportValueError, UnicodeError) as error:
            if isinstance(error, MetadataReportError):
                raise
            raise MetadataReportError("persisted report is invalid") from error

    @local_operation
    def get_proposal_input(self, report_id: str) -> str:
        """Read proposal input without collapsing absence into a store fault."""
        try:
            row = self._connection.execute(
                "SELECT report_id,connection_name,library_name,item_id,file_identity,content_digest,schema_version,document_digest,document FROM metadata_reports WHERE report_id=?",
                (report_id,),
            ).fetchone()
        except sqlite3.Error as error:
            raise MetadataReportError("persisted report is unavailable") from error
        if row is None:
            raise ReportNotFoundError("persisted report is unavailable")
        try:
            return _validate_report_row(row)
        except MetadataReportError as error:
            raise ReportValueError("persisted report is invalid") from error

    @local_operation
    def current_optional(
        self, connection: str, library: str, item: str, file_identity: str
    ) -> str | None:
        try:
            row = self._connection.execute(
                "SELECT c.report_id,r.schema_version,r.connection_name,r.library_name,r.item_id,r.file_identity FROM current_metadata_reports c JOIN metadata_reports r ON r.report_id=c.report_id WHERE c.connection_name=? AND c.library_name=? AND c.item_id=? AND c.file_identity=?",
                (connection, library, item, file_identity),
            ).fetchone()
        except sqlite3.Error as error:
            raise MetadataReportError("persisted current report is invalid") from error
        if row is None:
            return None
        if type(row[0]) is not str:
            raise MetadataReportError("persisted current report is invalid")
        document = self.get(row[0])
        try:
            report = MetadataReport.from_json(document)
        except ReportValueError as error:
            raise MetadataReportError("persisted current report is invalid") from error
        if (
            report.target.connection != connection
            or report.target.library != library
            or report.target.item != item
            or report.file.identity != file_identity
        ):
            raise MetadataReportError("persisted current report scope disagrees")
        return document

    @local_operation
    def preview_digest(
        self, report_id: str, artifact_id: str, preview_variant: str
    ) -> str:
        """Return only a preview explicitly referenced by one exact report."""
        if (
            type(report_id) is not str
            or type(artifact_id) is not str
            or preview_variant != "preview-320x480-rgba-png-v1"
        ):
            raise MetadataReportError("persisted cover is unavailable")
        try:
            row = self._connection.execute(
                "SELECT c.preview_digest,r.document FROM metadata_report_cover_references c JOIN metadata_reports r ON r.report_id=c.report_id WHERE c.report_id=? AND c.artifact_id=? AND c.preview_variant=?",
                (report_id, artifact_id, preview_variant),
            ).fetchone()
            if (
                row is None
                or len(row) != 2
                or type(row[0]) is not str
                or type(row[1]) is not str
            ):
                raise MetadataReportError("persisted cover is unavailable")
            report = MetadataReport.from_json(self.get(report_id))
            if not any(
                source.artifact is not None
                and source.artifact.artifact_id == artifact_id
                and source.artifact.preview_variant == preview_variant
                and source.artifact.preview_digest == row[0]
                for source in report.cover_sources
            ):
                raise MetadataReportError("persisted cover is unavailable")
            return row[0]
        except MetadataReportError:
            raise
        except sqlite3.Error as error:
            raise MetadataReportError("persisted cover is unavailable") from error

    @local_operation
    def preview_digest_for_artifact(
        self, artifact_id: str, preview_variant: str
    ) -> str:
        """Resolve the one immutable preview identity shared by report references."""
        try:
            rows = self._connection.execute(
                "SELECT DISTINCT preview_digest FROM metadata_report_cover_references WHERE artifact_id=? AND preview_variant=?",
                (artifact_id, preview_variant),
            ).fetchall()
        except sqlite3.Error as error:
            raise MetadataReportError("persisted cover is unavailable") from error
        if len(rows) != 1 or type(rows[0][0]) is not str:
            raise MetadataReportError("persisted cover is unavailable")
        return rows[0][0]

    def artifact_reference_check(self, store: Path) -> Callable[[str], bool]:
        """`artifact_is_referenced` for one sweep of the artifact store at
        `store`. A held restore point's lists name only the store beside the
        database, so a sweep of any other store keeps every file while a
        restore point is held (#2187)."""
        listed = self._artifacts_listed(store)
        return lambda digest: self.artifact_is_referenced(digest, listed=listed)

    @local_operation
    def _artifacts_listed(self, store: Path) -> bool:
        return database_lists_artifacts(self._connection, self._binding, store)

    @local_operation
    def artifact_is_referenced(self, digest: str, *, listed: bool = True) -> bool:
        """Check one cleanup candidate without semantically auditing history.

        A file a kept restore point's list names counts as referenced, as
        does every file while a held copy has no readable list, or the store
        swept is not the one the lists name (`listed` false), so the copy
        and the artifacts stay a pair; then the derived references and the
        ledger's own (ADR-0108, #2187)."""
        if (
            type(digest) is not str
            or len(digest) != 64
            or any(value not in "0123456789abcdef" for value in digest)
        ):
            raise MetadataReportError("persisted cover references are invalid")
        try:
            self._kept = database_kept_files(
                self._connection, self._binding, self._kept
            )
            if self._kept is not None and (
                not listed or self._kept.keeps_artifact(digest)
            ):
                return True
            row = self._connection.execute(
                "SELECT 1 FROM metadata_report_cover_references WHERE artifact_id=? OR preview_digest=? LIMIT 1",
                ("cover_" + digest, digest),
            ).fetchone()
            if row is None:
                row = self._connection.execute(
                    _LEDGER_COVER_REFERENCE_SQL,
                    {"artifact": "cover_" + digest, "digest": digest},
                ).fetchone()
            if row is not None:
                return True
            documents = tuple(
                self._connection.execute(
                    "SELECT report_id,document FROM metadata_reports WHERE document LIKE ? ORDER BY report_id",
                    ("%" + digest + "%",),
                )
            )
        except sqlite3.Error as error:
            raise MetadataReportError(
                "persisted cover references are invalid"
            ) from error
        for report_id, document in documents:
            if type(report_id) is not str or type(document) is not str:
                raise MetadataReportError("persisted cover references are invalid")
            try:
                report = MetadataReport.from_json(document)
            except (ReportValueError, TypeError) as error:
                raise MetadataReportError(
                    "persisted cover references are invalid"
                ) from error
            if report.report_id != report_id:
                raise MetadataReportError("persisted cover references are invalid")
            if any(
                source.artifact is not None
                and digest
                in {
                    source.artifact.original_digest,
                    source.artifact.preview_digest,
                }
                for source in report.cover_sources
            ):
                raise MetadataReportError("persisted cover references are invalid")
        return False


__all__ = ["SQLiteReportRepository"]
