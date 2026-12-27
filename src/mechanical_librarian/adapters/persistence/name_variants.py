"""The Names view's reads over the name forms reports derive (#1522).

Each read is one statement over the reports Library shows, selected through
Library's own FROM fragment, and the `metadata_report_name_forms` rows their
insert derived. Forming groups and counting them reads no report document; a
page of a form's works reads the title and authors of that page's reports
only.
"""

from __future__ import annotations

import json
import sqlite3

from mechanical_librarian.adapters.persistence.review_sql import (
    _CURRENT_LIBRARY_FROM_SQL,
    _REPORT_AUTHORS_VALUE_SQL,
)
from mechanical_librarian.application.name_variants import (
    HeldNameForm,
    HeldNameGroup,
    NameGroupsPage,
    NameRole,
    NameVariantCount,
    NameWork,
    NameWorksPage,
)

# The forms of the reports Library shows, as Library selects them.
_LIBRARY_FORMS_SQL = (
    _CURRENT_LIBRARY_FROM_SQL
    + " JOIN metadata_report_name_forms nf ON nf.report_id=mr.report_id "
    "WHERE COALESCE(c.outcome,'')<>'tombstoned'"
)
NAME_VARIANT_COUNTS_SQL = (
    "WITH forms AS MATERIALIZED (SELECT ml.connection_name AS connection_name,"
    "ml.library_name AS library_name,nf.destination AS destination,nf.form AS form,"
    "nf.form_key AS form_key,mr.report_id AS report_id "
    + _LIBRARY_FORMS_SQL
    + "),grouped AS MATERIALIZED (SELECT connection_name,library_name,destination,"
    "form_key FROM forms GROUP BY connection_name,library_name,destination,form_key "
    "HAVING count(DISTINCT form)>1) "
    "SELECT connection_name,library_name,destination,count(DISTINCT form_key),"
    "count(DISTINCT report_id) FROM forms "
    "WHERE (connection_name,library_name,destination,form_key) IN "
    "(SELECT connection_name,library_name,destination,form_key FROM grouped) "
    "GROUP BY connection_name,library_name,destination "
    "ORDER BY connection_name,library_name,destination"
)
# One library and role's page of groups, ordered by key, with every form of
# each and the totals: binds connection, library, role, limit and offset.
NAME_GROUPS_SQL = (
    "WITH forms AS MATERIALIZED (SELECT nf.form AS form,nf.form_key AS form_key,"
    "nf.form_digest AS form_digest,mr.report_id AS report_id "
    + _LIBRARY_FORMS_SQL
    + " AND ml.connection_name=:connection AND ml.library_name=:library "
    "AND nf.destination=:role),keys AS MATERIALIZED (SELECT form_key,"
    "count(DISTINCT report_id) AS works FROM forms GROUP BY form_key "
    "HAVING count(DISTINCT form)>1),totals AS (SELECT "
    "(SELECT count(*) FROM keys) AS total_groups,(SELECT count(DISTINCT report_id) "
    "FROM forms WHERE form_key IN (SELECT form_key FROM keys)) AS total_works),"
    "page AS MATERIALIZED (SELECT form_key,works FROM keys ORDER BY form_key "
    "LIMIT :limit OFFSET :offset),held AS (SELECT page.form_key AS form_key,"
    "page.works AS group_works,forms.form AS form,min(forms.form_digest) AS form_digest,"
    "count(DISTINCT forms.report_id) AS works FROM page JOIN forms "
    "ON forms.form_key=page.form_key GROUP BY page.form_key,forms.form) "
    "SELECT totals.total_groups,totals.total_works,held.form_key,held.group_works,"
    "held.form,held.form_digest,held.works FROM totals LEFT JOIN held ON 1 "
    "ORDER BY held.form_key,held.form"
)
# One form's page of works, by title: binds connection, library, role, the
# form's token, limit and offset.
NAME_WORKS_SQL = (
    "WITH held AS MATERIALIZED (SELECT mr.report_id AS report_id,"
    "ml.item_id AS item_id,rc.review_case_id AS review_case_id,nf.form AS form,"
    "facts.title_key AS title_key "
    + _CURRENT_LIBRARY_FROM_SQL
    + " JOIN metadata_report_name_forms nf ON nf.report_id=mr.report_id "
    "AND nf.destination=:role AND nf.form_digest=:form "
    "JOIN metadata_report_browse_facts facts ON facts.report_id=mr.report_id "
    "WHERE COALESCE(c.outcome,'')<>'tombstoned' "
    "AND ml.connection_name=:connection AND ml.library_name=:library),"
    "totals AS (SELECT count(*) AS total,min(form) AS form FROM held),"
    "page AS MATERIALIZED (SELECT report_id,item_id,review_case_id,title_key "
    "FROM held ORDER BY title_key,item_id LIMIT :limit OFFSET :offset) "
    "SELECT totals.total,totals.form,page.item_id,page.review_case_id,"
    "CASE WHEN json_extract(report.document,'$.target.fields[0].state')='value' "
    "THEN json_extract(report.document,'$.target.fields[0].value') END,"
    + _REPORT_AUTHORS_VALUE_SQL
    + " FROM totals LEFT JOIN page ON 1 "
    "LEFT JOIN metadata_reports report ON report.report_id=page.report_id "
    "ORDER BY page.title_key,page.item_id"
)


def read_name_variant_counts(
    connection: sqlite3.Connection,
) -> tuple[NameVariantCount, ...]:
    return tuple(
        NameVariantCount(row[0], row[1], row[2], row[3], row[4])
        for row in connection.execute(NAME_VARIANT_COUNTS_SQL)
    )


def read_name_groups(
    connection: sqlite3.Connection,
    connection_name: str,
    library: str,
    role: NameRole,
    limit: int,
    offset: int,
) -> NameGroupsPage:
    total_groups = total_works = 0
    groups: dict[str, tuple[int, list[HeldNameForm]]] = {}
    for row in connection.execute(
        NAME_GROUPS_SQL,
        {
            "connection": connection_name,
            "library": library,
            "role": role,
            "limit": limit,
            "offset": offset,
        },
    ):
        total_groups, total_works = row[0], row[1]
        if row[2] is not None:
            groups.setdefault(row[2], (row[3], []))[1].append(
                HeldNameForm(row[4], row[5], row[6])
            )
    return NameGroupsPage(
        total_groups,
        total_works,
        tuple(HeldNameGroup(works, tuple(forms)) for works, forms in groups.values()),
    )


def read_name_works(
    connection: sqlite3.Connection,
    connection_name: str,
    library: str,
    role: NameRole,
    form_digest: str,
    limit: int,
    offset: int,
) -> NameWorksPage:
    total, form, works = 0, None, []
    for row in connection.execute(
        NAME_WORKS_SQL,
        {
            "connection": connection_name,
            "library": library,
            "role": role,
            "form": form_digest,
            "limit": limit,
            "offset": offset,
        },
    ):
        total, form = row[0], row[1]
        if row[2] is not None:
            works.append(
                NameWork(
                    row[2],
                    row[4],
                    () if row[5] is None else tuple(json.loads(row[5])),
                    row[3],
                )
            )
    return NameWorksPage(form, total, tuple(works))


__all__ = [
    "NAME_GROUPS_SQL",
    "NAME_VARIANT_COUNTS_SQL",
    "NAME_WORKS_SQL",
    "read_name_groups",
    "read_name_variant_counts",
    "read_name_works",
]
