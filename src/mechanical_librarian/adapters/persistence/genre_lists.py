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

from typing import Final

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
