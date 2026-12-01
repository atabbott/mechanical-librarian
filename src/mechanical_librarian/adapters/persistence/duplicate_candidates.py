"""The Duplicates view's read over the attached catalogue and current reports.

One statement reads every current catalogue entry with its current report's
identity, if any. The titles are bucketed in Python, and report facts are
extracted only for the copies that share a bucket, one `json_extract` per
report: parsing every report on each read would cost too much (#1342).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from mechanical_librarian.application.duplicate_works import (
    DuplicateCandidate,
    DuplicateCandidates,
)
from mechanical_librarian.domain.duplicate_works import compared_candidates

_ENTRIES_SQL = (
    "SELECT e.connection,e.library,e.item_id,e.title,e.authors,e.has_audio,"
    "e.format,e.size,e.added_at,e.mount,e.item_path,r.report_id,r.content_digest,"
    "e.classification "
    "FROM retained_catalogue.catalogue_generations g "
    "JOIN retained_catalogue.catalogue_entries e ON e.generation=g.generation "
    "LEFT JOIN current_metadata_reports c ON c.connection_name=e.connection "
    "AND c.library_name=e.library AND c.item_id=e.item_id "
    "AND c.file_identity=e.file_identity "
    "LEFT JOIN metadata_reports r ON r.report_id=c.report_id "
    "WHERE g.current=1 AND g.fingerprint=? ORDER BY e.connection,e.library,e.item_id"
)
_FACTS_SQL = (
    "SELECT report_id,json_extract(document,'$.target.fields','$.local.claims',"
    "'$.audio.tracks') FROM metadata_reports WHERE report_id IN ({})"
)
_FACTS_CHUNK = 500
_TEXT_FIELDS = {
    "isbn": "isbn",
    "asin": "asin",
    "publisher": "publisher",
    "publishedYear": "year",
    "language": "language",
}


def _facts(value: str) -> dict[str, Any]:
    fields, claims, tracks = json.loads(value)
    facts: dict[str, Any] = {}
    for field in fields or ():
        if field.get("state") != "value":
            continue
        destination, stated = field.get("destination"), field.get("value")
        if destination in _TEXT_FIELDS and type(stated) is str and stated.strip():
            facts[_TEXT_FIELDS[destination]] = stated
        elif destination == "narrators" and type(stated) is list:
            facts["narrators"] = tuple(
                name for name in stated if type(name) is str and name.strip()
            )
    facts["duration"] = next(
        (
            claim.get("canonical") or claim.get("observed")
            for claim in claims or ()
            if claim.get("kind") == "duration" and claim.get("state") == "valid"
        ),
        None,
    )
    if type(tracks) is list and tracks:
        facts["tracks"] = len(tracks)
    return facts


def read_duplicate_candidates(
    connection: sqlite3.Connection, fingerprint: str
) -> DuplicateCandidates:
    """Read the compared copies, the other prepared copies and the rest."""
    members: list[tuple[Any, ...]] = []
    left_out: list[tuple[str, str, str]] = []
    left_out_titles: list[str] = []
    for row in connection.execute(_ENTRIES_SQL, (fingerprint,)):
        # Only an eligible entry is ever prepared (`CatalogueEntry.eligible`),
        # and a copy whose folder the service does not state has no path the
        # owner could move, so it is not compared either.
        if (
            row[11] is None
            or row[9] is None
            or row[10] is None
            or row[13] != "singular-supported"
        ):
            left_out.append((row[0], row[1], row[2]))
            left_out_titles.append(row[3])
        else:
            members.append(row)
    wanted = compared_candidates((row[11], row[3]) for row in members)
    facts: dict[str, dict[str, Any]] = {}
    ordered = sorted(wanted)
    for start in range(0, len(ordered), _FACTS_CHUNK):
        chunk = ordered[start : start + _FACTS_CHUNK]
        statement = _FACTS_SQL.format(",".join("?" * len(chunk)))
        for report_id, value in connection.execute(statement, chunk):
            facts[report_id] = _facts(value)
    return DuplicateCandidates(
        tuple(
            DuplicateCandidate(
                row[0],
                row[1],
                row[2],
                row[3],
                tuple(json.loads(row[4])),
                bool(row[5]),
                row[6],
                row[7],
                row[8],
                row[9],
                row[10],
                row[12],
                **facts[row[11]],
            )
            for row in members
            if row[11] in wanted
        ),
        tuple((row[0], row[1], row[2]) for row in members if row[11] not in wanted),
        tuple(left_out),
        tuple(left_out_titles),
    )


__all__ = ["read_duplicate_candidates"]
