"""Each library's genre list: the owner's changes and every read of them (#1347).

`genre_list_changes` is a ledger table: one append-only row per change, with
the library's list revision it made (ADR-0118 decisions 3 and 11). A library's
list at a revision is the shipped list with its rows up to that revision folded
on in order. Two derived tables sit beside the reports: the genre names each
report holds or is sent (`metadata_report_genre_names`), and the revision each
proposal set read under an owner's changes was read under
(`proposal_set_genre_lists`); a set without a row was read under the shipped
list. Every list lookup goes through this module.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final

from mechanical_librarian.domain.genre_list import (
    EffectiveGenreList,
    GenreList,
    GenreListChange,
    apply_genre_list_changes,
    starter_effective_list,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report

if TYPE_CHECKING:
    from mechanical_librarian.adapters.persistence.activity_documents import (
        ActivityDocuments,
    )

GENRE_LIST_CHANGES_SQL: Final = (
    "CREATE TABLE genre_list_changes ("
    "library_name TEXT NOT NULL CHECK(typeof(library_name)='text' AND length(library_name) BETWEEN 1 AND 128), "
    "revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision BETWEEN 1 AND 20000), "
    "change TEXT NOT NULL CHECK(change IN ('map_name','leave_out','make_unknown','undo_name','add_genre','rename_genre','remove_genre','undo_genre')), "
    "name TEXT CHECK(name IS NULL OR (typeof(name)='text' AND length(name) BETWEEN 1 AND 512)), "
    "name_key TEXT CHECK(name_key IS NULL OR (typeof(name_key)='text' AND length(name_key) BETWEEN 1 AND 2048)), "
    "genre_id TEXT CHECK(genre_id IS NULL OR (length(genre_id)=64 AND genre_id NOT GLOB '*[^0-9a-f]*')), "
    "genres TEXT CHECK(genres IS NULL OR (json_valid(genres) AND json_array_length(genres) BETWEEN 1 AND 2)), "
    "idempotency_digest TEXT NOT NULL UNIQUE CHECK(length(idempotency_digest)=64 AND idempotency_digest NOT GLOB '*[^0-9a-f]*'), "
    "request_digest TEXT NOT NULL CHECK(length(request_digest)=64 AND request_digest NOT GLOB '*[^0-9a-f]*'), "
    "created_at INTEGER NOT NULL CHECK(typeof(created_at)='integer' AND created_at>=0), "
    "CHECK((change='map_name' AND name IS NOT NULL AND name_key IS NOT NULL AND genres IS NOT NULL AND genre_id IS NULL) "
    "OR (change IN ('leave_out','make_unknown','undo_name') AND name IS NOT NULL AND name_key IS NOT NULL AND genres IS NULL AND genre_id IS NULL) "
    "OR (change IN ('add_genre','rename_genre') AND name IS NOT NULL AND name_key IS NOT NULL AND genre_id IS NOT NULL AND genres IS NULL) "
    "OR (change IN ('remove_genre','undo_genre') AND genre_id IS NOT NULL AND name IS NULL AND name_key IS NULL AND genres IS NULL)), "
    "PRIMARY KEY(library_name,revision)) WITHOUT ROWID"
)
GENRE_LIST_CHANGE_TRIGGERS: Final = {
    f"genre_list_changes_no_{operation}": (
        f"CREATE TRIGGER genre_list_changes_no_{operation} BEFORE "
        f"{operation.upper()} ON genre_list_changes BEGIN SELECT "
        "RAISE(ABORT, 'genre list changes are append-only'); END"
    )
    for operation in ("update", "delete")
}
# Each genres value a report's target holds and each its sources send that a
# list can read, with its key and token from the same domain functions every
# list reading uses, so counts and re-preparation read them in SQL.
REPORT_GENRE_NAMES_SQL: Final = (
    "CREATE TABLE metadata_report_genre_names ("
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "origin TEXT NOT NULL CHECK(origin IN ('held','offered')), "
    "name TEXT NOT NULL, name_key TEXT NOT NULL, "
    "name_digest TEXT NOT NULL CHECK(length(name_digest)=64 AND name_digest NOT GLOB '*[^0-9a-f]*'), "
    "PRIMARY KEY(report_id,origin,name)) WITHOUT ROWID"
)
REPORT_GENRE_NAMES_DIGEST_INDEX_SQL: Final = (
    "CREATE INDEX metadata_report_genre_names_digest "
    "ON metadata_report_genre_names(name_digest,report_id)"
)
# The list revision a set read under an owner's changes was read under; no row
# is the shipped list (revision 0).
PROPOSAL_SET_GENRE_LISTS_SQL: Final = (
    "CREATE TABLE proposal_set_genre_lists ("
    "proposal_set_id TEXT PRIMARY KEY NOT NULL REFERENCES proposal_sets(proposal_set_id), "
    "library_name TEXT NOT NULL CHECK(length(library_name) BETWEEN 1 AND 128), "
    "revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>=1)) WITHOUT ROWID"
)


def report_genre_name_values_sql(source: str, document: str) -> str:
    """A report's genre names, keys and tokens, from the three parts of its
    document `report_genre_names` reads."""
    return (
        "json_extract(pair.value,'$[0]'),json_extract(pair.value,'$[1]'),"
        "ml_genre_name_key(json_extract(pair.value,'$[1]')),"
        "ml_genre_name_digest(json_extract(pair.value,'$[1]')) FROM "
        + source
        + "json_each(ml_report_genre_names(json_extract("
        + document
        + ",'$.target.fields'),json_extract("
        + document
        + ",'$.providers'),json_extract("
        + document
        + ",'$.local.claims'))) pair"
    )


def genre_list_changes(
    connection: sqlite3.Connection, library: str, revision: int | None = None
) -> tuple[GenreListChange, ...]:
    """A library's changes in revision order, up to `revision` when given."""
    rows = connection.execute(
        "SELECT change,name,name_key,genre_id,genres FROM genre_list_changes "
        "WHERE library_name=? AND revision<=? ORDER BY revision",
        (library, 20_000 if revision is None else revision),
    ).fetchall()
    return tuple(
        GenreListChange(
            change,
            name,
            name_key,
            genre_id,
            None if genres is None else tuple(json.loads(genres)),
        )
        for change, name, name_key, genre_id, genres in rows
    )


def genre_list_revision(connection: sqlite3.Connection, library: str) -> int:
    """A library's current revision: its newest change's, or 0 with none."""
    (revision,) = connection.execute(
        "SELECT COALESCE(max(revision),0) FROM genre_list_changes WHERE library_name=?",
        (library,),
    ).fetchone()
    return int(revision)


def genre_list_at(
    connection: sqlite3.Connection,
    library: str,
    revision: int,
    documents: ActivityDocuments | None = None,
) -> EffectiveGenreList:
    """A library's list at one revision; revision 0 is the shipped list."""
    if revision == 0:
        return starter_effective_list()
    # The newest row the revision reaches binds the memo to the rows read, so
    # a store put back from a restore point never reads another store's list.
    row = connection.execute(
        "SELECT idempotency_digest FROM genre_list_changes "
        "WHERE library_name=? AND revision=?",
        (library, revision),
    ).fetchone()
    if row is None:
        raise sqlite3.DatabaseError("genre list revision is missing")

    def build() -> EffectiveGenreList:
        changes = genre_list_changes(connection, library, revision)
        if len(changes) != revision:
            raise sqlite3.DatabaseError("genre list revisions are not continuous")
        return apply_genre_list_changes(changes)

    if documents is None:
        return build()
    return documents.genre_list((library, revision, row[0]), build)


def current_genre_list(
    connection: sqlite3.Connection,
    library: str,
    documents: ActivityDocuments | None = None,
) -> tuple[int, EffectiveGenreList]:
    revision = genre_list_revision(connection, library)
    return revision, genre_list_at(connection, library, revision, documents)


def proposal_genre_list(
    connection: sqlite3.Connection,
    proposal_set_id: str,
    library: str,
    documents: ActivityDocuments | None = None,
) -> tuple[int, GenreList]:
    """The list one stored set was read under: its side row's revision, or
    the shipped list without one."""
    row = connection.execute(
        "SELECT library_name,revision FROM proposal_set_genre_lists "
        "WHERE proposal_set_id=?",
        (proposal_set_id,),
    ).fetchone()
    if row is None:
        return 0, starter_effective_list().reader
    if row[0] != library:
        raise sqlite3.DatabaseError("proposal genre list library disagrees")
    return int(row[1]), genre_list_at(
        connection, library, int(row[1]), documents
    ).reader


def genre_list_current(
    connection: sqlite3.Connection,
    proposal: ProposalSet,
    report: MetadataReport,
    destinations: Mapping[str, str] | None,
    documents: ActivityDocuments | None = None,
) -> bool:
    """Whether a stored set is what the library's current list reads: read
    under the current revision, or evaluated alike under it."""
    library = report.target.library
    revision, _ = proposal_genre_list(
        connection, proposal.proposal_set_id, library, documents
    )
    current, effective = current_genre_list(connection, library, documents)
    return revision == current or (
        evaluate_report(
            report,
            proposal.resolved_policy_id,
            destinations,
            derived_epoch=proposal.derived_epoch,
            genre_list=effective.reader,
        ).to_json()
        == proposal.to_json()
    )


def record_proposal_genre_list(
    connection: sqlite3.Connection, proposal_set_id: str, library: str, revision: int
) -> None:
    """Name the revision a published set was read under, once; revision 0
    writes nothing."""
    if revision >= 1:
        connection.execute(
            "INSERT OR IGNORE INTO proposal_set_genre_lists"
            "(proposal_set_id,library_name,revision) VALUES(?,?,?)",
            (proposal_set_id, library, revision),
        )
