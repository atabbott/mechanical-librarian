"""The File health view's read: every work with something wrong with its files.

One statement joins three sources and keeps one of them for each work, in this
order: the latest preparation failed on the files; the current catalogue keeps
a reason the item is not prepared; the current report's insert derived
media-health kinds (`metadata_report_media_health`). It counts every kind and
returns one page of works. Only the page's reports are read, and only the
parts of each that its findings come from (#1343).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from mechanical_librarian.adapters.persistence.review_sql import (
    _CURRENT_LIBRARY_FROM_SQL,
    _REPORT_AUTHORS_VALUE_SQL,
    _REPORT_BROWSE_FACTS_JOIN_SQL,
    _REPORT_TITLE_VALUE_SQL,
)
from mechanical_librarian.application.file_health import (
    EXCLUDED_KINDS,
    STOPPED_KINDS,
    FileHealthPage,
    FileHealthWork,
)
from mechanical_librarian.domain.audio_health import document_audio_health


def _listed(values: tuple[str, ...]) -> str:
    return "(" + ",".join(f"'{value}'" for value in values) + ")"


# The works Library lists a report for, as Library selects them.
_REPORTED_SQL = (
    "reported AS MATERIALIZED (SELECT ml.connection_name AS connection,"
    "ml.library_name AS library,ml.item_id AS item_id,mr.report_id AS report_id,"
    "ml.review_case_id AS review_case_id,facts.title_key AS title_key "
    + _CURRENT_LIBRARY_FROM_SQL
    + _REPORT_BROWSE_FACTS_JOIN_SQL
    + "WHERE COALESCE(c.outcome,'')<>'tombstoned')"
)
# A work whose latest preparation failed on its files.
_STOPPED_SQL = (
    "stopped AS MATERIALIZED (SELECT w.connection_name AS connection,"
    "w.library_name AS library,w.item_id AS item_id,w.work_id AS work_id,"
    "w.failure_code AS kind,w.failure_root AS root "
    "FROM review_preparation_work w WHERE w.state='failed' AND w.failure_code IN "
    + _listed(STOPPED_KINDS)
    + " AND NOT EXISTS (SELECT 1 FROM review_preparation_work later "
    "WHERE later.connection_name=w.connection_name "
    "AND later.library_name=w.library_name AND later.item_id=w.item_id "
    "AND (later.updated_at,later.work_id)>(w.updated_at,w.work_id)))"
)
_SAME_WORK_SQL = (
    "{0}.connection={1}.connection AND {0}.library={1}.library "
    "AND {0}.item_id={1}.item_id"
)
_NOT_IN_SQL = "NOT EXISTS (SELECT 1 FROM {0} WHERE " + _SAME_WORK_SQL + ")"
# Works the current catalogue keeps a reason not to prepare.
_EXCLUDED_SQL = (
    "excluded AS MATERIALIZED (SELECT e.connection AS connection,"
    "e.library AS library,e.item_id AS item_id,e.excluded AS kind "
    "FROM retained_catalogue.catalogue_generations g "
    "JOIN retained_catalogue.catalogue_entries e ON e.generation=g.generation "
    "WHERE g.current=1 AND g.fingerprint=:fingerprint AND e.excluded IN "
    + _listed(EXCLUDED_KINDS)
    + " AND "
    + _NOT_IN_SQL.format("stopped", "e")
    + ")"
)
# Each work's current catalogue entry, searched by its key.
_ENTRY_JOIN_SQL = (
    " LEFT JOIN retained_catalogue.catalogue_generations g "
    "ON g.current=1 AND g.fingerprint=:fingerprint "
    "LEFT JOIN retained_catalogue.catalogue_entries e ON e.generation=g.generation "
    "AND " + _SAME_WORK_SQL.format("e", "works")
)
# With no catalogue attached nothing is excluded and no work has an entry.
_NO_EXCLUDED_SQL = (
    "excluded AS (SELECT NULL AS connection,NULL AS library,NULL AS item_id,"
    "NULL AS kind WHERE 0)"
)
_NO_ENTRY_JOIN_SQL = (
    " LEFT JOIN (SELECT NULL AS title,NULL AS authors,NULL AS format,"
    "NULL AS has_audio) e ON 1"
)


# Match the same title and authors the row shows. Report browse keys avoid
# opening documents outside the page. A typed % or _ is a literal character.
_SEARCH_SQL = (
    "(:search IS NULL OR instr(ml_casefold(works.library),:search) "
    "OR EXISTS (SELECT 1 FROM json_each(:libraries) label "
    "WHERE label.value->>0=works.connection AND label.value->>1=works.library "
    "AND instr(ml_casefold(label.value->>2),:search)) "
    "OR instr(COALESCE(NULLIF(reported.title_key,''),ml_casefold(COALESCE("
    "NULLIF(e.title,''),'Preparation unavailable'))),:search) "
    "OR CASE WHEN reported.report_id IS NULL THEN EXISTS "
    "(SELECT 1 FROM json_each(e.authors) WHERE instr(ml_casefold(value),:search)) "
    "ELSE EXISTS (SELECT 1 FROM metadata_report_browse_authors author "
    "WHERE author.report_id=reported.report_id AND instr(author.author_key,:search)) END)"
)


def _file_health_sql(attached: bool) -> str:
    """Count findings across all configured libraries, then filter before paging."""
    return (
        "WITH "
        + _REPORTED_SQL
        + ","
        + _STOPPED_SQL
        + ","
        + (_EXCLUDED_SQL if attached else _NO_EXCLUDED_SQL)
        + ",found AS MATERIALIZED (SELECT * FROM ("
        "SELECT connection,library,item_id,'stopped' AS source,kind FROM stopped "
        "UNION ALL SELECT connection,library,item_id,'excluded',kind FROM excluded "
        "UNION ALL SELECT reported.connection,reported.library,reported.item_id,"
        "'reported',health.kind FROM reported JOIN metadata_report_media_health health "
        "ON health.report_id=reported.report_id WHERE "
        + _NOT_IN_SQL.format("stopped", "reported")
        + " AND "
        + _NOT_IN_SQL.format("excluded", "reported")
        + ") WHERE :libraries IS NULL OR (connection,library) IN "
        "(SELECT value->>0,value->>1 FROM json_each(:libraries))),"
        "works AS MATERIALIZED (SELECT connection,library,item_id,source,"
        "max(:kind IS NULL OR kind=:kind) AS kept FROM found "
        "GROUP BY connection,library,item_id,source),"
        "matching AS MATERIALIZED (SELECT works.*,reported.report_id AS report_id,"
        "reported.review_case_id AS review_case_id,"
        "COALESCE(NULLIF(e.title,''),'Preparation unavailable') AS title,"
        "e.authors AS authors,e.format AS format,e.has_audio AS has_audio,"
        "COALESCE(NULLIF(reported.title_key,''),ml_casefold(COALESCE("
        "NULLIF(e.title,''),'Preparation unavailable'))) AS title_order "
        "FROM works LEFT JOIN reported ON "
        + _SAME_WORK_SQL.format("reported", "works")
        + (_ENTRY_JOIN_SQL if attached else _NO_ENTRY_JOIN_SQL)
        + " WHERE works.kept AND (:library IS NULL OR works.library=:library) AND "
        + _SEARCH_SQL
        + "),totals AS (SELECT (SELECT json_group_object(kind,works) FROM "
        "(SELECT kind,count(*) AS works FROM found GROUP BY kind)) AS counts,"
        "(SELECT count(*) FROM works) AS works,count(*) AS total FROM matching),"
        "page AS MATERIALIZED (SELECT * FROM matching ORDER BY title_order,"
        "library,item_id,connection LIMIT :limit OFFSET :offset) "
        "SELECT totals.counts,totals.works,totals.total,page.connection,page.library,"
        "page.item_id,page.source,COALESCE("
        + _REPORT_TITLE_VALUE_SQL
        + ",page.title),CASE WHEN page.report_id IS NULL THEN page.authors ELSE "
        + _REPORT_AUTHORS_VALUE_SQL
        + " END,page.report_id IS NOT NULL,page.review_case_id,"
        "stopped.work_id,stopped.kind,stopped.root,excluded.kind,page.format,"
        "page.has_audio,"
        "CASE WHEN page.source='reported' THEN report.document END,"
        "page.source='reported' AND "
        "report.document->>'$.local.kindle.facts.encryption'='declared' "
        "FROM totals LEFT JOIN page ON 1 "
        "LEFT JOIN metadata_reports report ON report.report_id=page.report_id "
        "LEFT JOIN stopped ON "
        + _SAME_WORK_SQL.format("stopped", "page")
        + " LEFT JOIN excluded ON "
        + _SAME_WORK_SQL.format("excluded", "page")
        + " ORDER BY page.title_order,page.library,page.item_id,page.connection"
    )


def _work(row: tuple[Any, ...]) -> FileHealthWork:
    source = row[3]
    return FileHealthWork(
        row[0],
        row[1],
        row[2],
        row[4],
        tuple(json.loads(row[5] or "[]")),
        bool(row[6]),
        row[7],
        document_audio_health(row[14]) if source == "reported" else (),
        bool(row[15]),
        (row[8], row[9], row[10]) if source == "stopped" else None,
        (row[11], row[12], bool(row[13])) if source == "excluded" else None,
    )


def read_file_health(
    connection: sqlite3.Connection,
    fingerprint: str | None,
    libraries: tuple[tuple[str, str, str], ...] | None,
    kind: str | None,
    limit: int,
    offset: int,
    search: str | None = None,
    library: str | None = None,
) -> FileHealthPage:
    """One page of the listed works, under the counts of all of them.

    `fingerprint` names the attached catalogue, None when there is none;
    `libraries` are the ones to list, None for every library.
    """
    rows = connection.execute(
        _file_health_sql(fingerprint is not None),
        {
            "libraries": None if libraries is None else json.dumps(libraries),
            "kind": kind,
            "library": library,
            "search": search,
            "limit": limit,
            "offset": offset,
            "fingerprint": fingerprint,
        },
    ).fetchall()
    counts, works, total = rows[0][:3]
    return FileHealthPage(
        json.loads(counts),
        works,
        total,
        tuple(_work(row[3:]) for row in rows if row[3] is not None),
    )


__all__ = ["read_file_health"]
