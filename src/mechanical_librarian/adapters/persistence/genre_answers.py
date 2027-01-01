"""An answer for a genre name applied to the works that hold it (#1347).

`genre_answer_applications` keeps one row per owner request: the answer it
applied, at which list revision, over which covered spellings and how many
works it listed. `genre_answer_application_works` keeps one row per work it
reached, with the outcome; a `chosen` row names the owner decision recorded in
the same transaction, and is what admits that decision's value outside the
union, now and whenever the question check carries it (ADR-0085 Amendment 10,
ADR-0118 decisions 7, 8 and 11). Both are ledger tables and append-only.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Final

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.review_sql import (
    _CURRENT_LIBRARY_FROM_SQL,
    library_edit_item_hold_sql,
)
from mechanical_librarian.application.genre_answers import (
    GENRE_ANSWER_OUTCOMES,
    GenreAnswerApplicationRow,
    GenreAnswerWorkState,
)


def written_away_sql(item: str, report: str, key: str) -> str:
    """Whether an applied answer for the name `key` was written to the book
    whose item key columns row `item` names, and verified, on its report
    `report`: the reading that still shows the name predates the write, so
    the work no longer holds it until a later reading brings it back (#1347
    S-5). A verified write makes no new report or case, so the report is
    what stays; a copy the question check carried counts as its original. A
    work whose latest verified genres write put the name back, as its
    Previous genres do, holds it again."""
    kept = (
        "SELECT json_extract(last_plan.document,'$.plan.desired_value') "
        "FROM field_effects last_plan INDEXED BY field_effects_target "
        "JOIN human_decisions last_decision "
        "ON last_decision.decision_id=last_plan.decision_id "
        "WHERE last_plan.connection_name=written_work.connection_name "
        f"AND last_plan.library_name={item}.library_name "
        "AND last_plan.work_id=written_work.item_id "
        "AND last_plan.destination='genres' AND last_plan.state='verified' "
        "ORDER BY last_decision.ordinal DESC LIMIT 1"
    )
    return (
        "EXISTS (SELECT 1 FROM genre_answer_application_works written_work "
        "JOIN genre_answer_applications written_press "
        "ON written_press.application_id=written_work.application_id "
        "JOIN field_effects written_plan INDEXED BY field_effects_target "
        "ON written_plan.connection_name=written_work.connection_name "
        f"AND written_plan.library_name={item}.library_name "
        "AND written_plan.work_id=written_work.item_id "
        "AND written_plan.destination='genres' AND written_plan.state='verified' "
        "JOIN human_decisions written_decision "
        "ON written_decision.decision_id=written_plan.decision_id "
        "AND (written_decision.decision_id=written_work.decision_id "
        "OR written_decision.carried_from=written_work.decision_id) "
        "JOIN review_cases written_case "
        "ON written_case.review_case_id=written_decision.review_case_id "
        f"WHERE written_work.connection_name={item}.connection_name "
        f"AND written_work.item_id={item}.item_id "
        "AND written_work.outcome='chosen' "
        f"AND written_press.library_name={item}.library_name "
        f"AND written_press.name_key={key} "
        f"AND written_case.report_id={report} "
        f"AND NOT EXISTS (SELECT 1 FROM json_each(({kept})) kept_genre "
        "JOIN metadata_report_genre_names kept_form "
        f"ON kept_form.report_id={report} AND kept_form.origin='held' "
        "AND kept_form.name=kept_genre.value "
        "AND kept_form.name_key=written_press.name_key))"
    )


GENRE_ANSWER_APPLICATIONS_SQL: Final = (
    "CREATE TABLE genre_answer_applications ("
    "application_id TEXT PRIMARY KEY NOT NULL CHECK(length(application_id)=64 AND application_id NOT GLOB '*[^0-9a-f]*'), "
    "library_name TEXT NOT NULL CHECK(typeof(library_name)='text' AND length(library_name) BETWEEN 1 AND 128), "
    "revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision BETWEEN 1 AND 20000), "
    "name TEXT NOT NULL CHECK(typeof(name)='text' AND length(name) BETWEEN 1 AND 512), "
    "name_key TEXT NOT NULL CHECK(typeof(name_key)='text' AND length(name_key) BETWEEN 1 AND 2048), "
    "genres TEXT CHECK(genres IS NULL OR (json_valid(genres) AND json_array_length(genres) BETWEEN 1 AND 2)), "
    "group_digest TEXT NOT NULL CHECK(length(group_digest)=64 AND group_digest NOT GLOB '*[^0-9a-f]*'), "
    "listed INTEGER NOT NULL CHECK(typeof(listed)='integer' AND listed BETWEEN 1 AND 200), "
    "idempotency_digest TEXT NOT NULL UNIQUE CHECK(length(idempotency_digest)=64 AND idempotency_digest NOT GLOB '*[^0-9a-f]*'), "
    "request_digest TEXT NOT NULL CHECK(length(request_digest)=64 AND request_digest NOT GLOB '*[^0-9a-f]*'), "
    "created_at INTEGER NOT NULL CHECK(typeof(created_at)='integer' AND created_at>=0))"
)
GENRE_ANSWER_APPLICATION_WORKS_SQL: Final = (
    "CREATE TABLE genre_answer_application_works ("
    "application_id TEXT NOT NULL REFERENCES genre_answer_applications(application_id), "
    "connection_name TEXT NOT NULL CHECK(typeof(connection_name)='text' AND length(connection_name) BETWEEN 1 AND 128), "
    "item_id TEXT NOT NULL CHECK(typeof(item_id)='text' AND length(item_id) BETWEEN 1 AND 512), "
    "position INTEGER NOT NULL CHECK(typeof(position)='integer' AND position BETWEEN 0 AND 199), "
    "review_case_id TEXT CHECK(review_case_id IS NULL OR (review_case_id GLOB 'review_case_[0-9a-f]*' AND length(review_case_id)=76)), "
    "outcome TEXT NOT NULL CHECK(outcome IN ("
    + ",".join(f"'{outcome}'" for outcome in GENRE_ANSWER_OUTCOMES)
    + ")), "
    "decision_id TEXT UNIQUE CHECK(decision_id IS NULL OR (decision_id GLOB 'human_decision_[0-9a-f]*' AND length(decision_id)=79)), "
    "recorded_at INTEGER NOT NULL CHECK(typeof(recorded_at)='integer' AND recorded_at>=0), "
    "CHECK((outcome='chosen')=(decision_id IS NOT NULL)), "
    "CHECK(outcome<>'chosen' OR review_case_id IS NOT NULL), "
    "PRIMARY KEY(application_id,connection_name,item_id))"
)
GENRE_ANSWER_APPLICATION_WORKS_ITEM_INDEX_SQL: Final = (
    "CREATE INDEX genre_answer_application_works_item "
    "ON genre_answer_application_works(connection_name,item_id)"
)
GENRE_ANSWER_TRIGGERS: Final = {
    f"{table}_no_{operation}": (
        f"CREATE TRIGGER {table}_no_{operation} BEFORE {operation.upper()} ON "
        f"{table} BEGIN SELECT RAISE(ABORT, 'genre answer applications are "
        "append-only'); END"
    )
    for table in ("genre_answer_applications", "genre_answer_application_works")
    for operation in ("update", "delete")
}

# The works that hold a name in one library, by title as the works read
# orders them, less those an earlier application of the same answer already
# reached on the work's current case (a work being prepared again is reached
# again): binds the library, the token, the key, the answer's genres and the
# limit (#1347 contract 4.3).
GENRE_ANSWER_LISTING_SQL: Final = (
    "WITH held AS MATERIALIZED (SELECT DISTINCT ml.connection_name AS "
    "connection_name,ml.item_id AS item_id,rc.review_case_id AS review_case_id,"
    "facts.title_key AS title_key "
    + _CURRENT_LIBRARY_FROM_SQL
    + " JOIN metadata_report_genre_names gn ON gn.report_id=mr.report_id "
    "AND gn.origin='held' AND gn.name_digest=:token "
    "JOIN metadata_report_browse_facts facts ON facts.report_id=mr.report_id "
    "WHERE COALESCE(c.outcome,'')<>'tombstoned' AND ml.library_name=:library "
    # Not a work whose write of this answer is verified (S-5), nor one being
    # prepared again, as in the gap after a list change, until ready (S-7).
    "AND NOT "
    + written_away_sql("ml", "mr.report_id", ":key")
    + " AND NOT EXISTS (SELECT 1 FROM review_preparation_work preparing "
    "WHERE preparing.connection_name=ml.connection_name "
    "AND preparing.library_name=ml.library_name "
    "AND preparing.item_id=ml.item_id AND preparing.state<>'complete')),"
    "open AS MATERIALIZED (SELECT * FROM held WHERE NOT EXISTS (SELECT 1 "
    "FROM genre_answer_application_works reached "
    "JOIN genre_answer_applications earlier "
    "ON earlier.application_id=reached.application_id "
    "WHERE reached.connection_name=held.connection_name "
    "AND reached.item_id=held.item_id AND earlier.library_name=:library "
    "AND earlier.name_key=:key AND earlier.genres IS :genres "
    "AND reached.outcome<>'preparing' "
    "AND reached.review_case_id IS held.review_case_id)),"
    "totals AS (SELECT count(*) AS total FROM open) "
    "SELECT totals.total,page.connection_name,page.item_id,page.review_case_id "
    "FROM totals LEFT JOIN (SELECT * FROM open "
    "ORDER BY title_key,connection_name,item_id LIMIT :limit) page ON 1 "
    "ORDER BY page.title_key,page.connection_name,page.item_id"
)
# The exact spellings works of one library hold under a token.
GENRE_HELD_FORMS_SQL: Final = (
    "SELECT DISTINCT gn.name "
    + _CURRENT_LIBRARY_FROM_SQL
    + " JOIN metadata_report_genre_names gn ON gn.report_id=mr.report_id "
    "WHERE COALESCE(c.outcome,'')<>'tombstoned' AND ml.library_name=? "
    "AND gn.origin='held' AND gn.name_digest=? AND NOT "
    + written_away_sql("ml", "mr.report_id", "gn.name_key")
    + " ORDER BY gn.name"
)
# Each work row of one application, with where its chosen decision's write
# stands: the latest plan of the decision or a copy the question check
# carried from it, a no-change row, or whether the record still holds it.
GENRE_ANSWER_WORK_STATES_SQL: Final = (
    "SELECT work.connection_name,work.item_id,work.outcome,"
    "(SELECT plan.state||':'||COALESCE(json_extract(plan.document,'$.failure'),'')"
    "||':'||plan.plan_id FROM field_effects plan WHERE plan.decision_id IN "
    "(SELECT work.decision_id UNION ALL SELECT copy.decision_id FROM "
    "human_decisions copy WHERE copy.carried_from=work.decision_id) "
    "ORDER BY plan.updated_at DESC,plan.plan_id DESC LIMIT 1),"
    "EXISTS (SELECT 1 FROM field_effect_no_changes unchanged WHERE "
    "unchanged.decision_id=work.decision_id OR unchanged.decision_id IN "
    "(SELECT copy.decision_id FROM human_decisions copy "
    "WHERE copy.carried_from=work.decision_id)),"
    "EXISTS (SELECT 1 FROM owner_field_answers answer WHERE "
    "answer.answer_id=work.decision_id OR answer.answer_id IN "
    "(SELECT copy.decision_id FROM human_decisions copy "
    "WHERE copy.carried_from=work.decision_id)) "
    "FROM genre_answer_application_works work WHERE work.application_id=? "
    "ORDER BY work.position"
)


_APPLICATION_COLUMNS = (
    "application_id,library_name,revision,name,name_key,genres,group_digest,"
    "listed,idempotency_digest,request_digest,created_at"
)


def _application(row: tuple[Any, ...]) -> GenreAnswerApplicationRow:
    return GenreAnswerApplicationRow(
        row[0],
        row[1],
        row[2],
        row[3],
        row[4],
        None if row[5] is None else tuple(json.loads(row[5])),
        *row[6:],
    )


def genres_document(genres: tuple[str, ...] | None) -> str | None:
    return None if genres is None else _canonical_json(list(genres))


def read_listing(
    connection: sqlite3.Connection,
    library: str,
    token: str,
    name_key: str,
    genres: tuple[str, ...] | None,
    limit: int,
) -> tuple[int, tuple[tuple[str, str, str | None], ...]]:
    total = 0
    works: list[tuple[str, str, str | None]] = []
    for row in connection.execute(
        GENRE_ANSWER_LISTING_SQL,
        {
            "library": library,
            "token": token,
            "key": name_key,
            "genres": genres_document(genres),
            "limit": limit,
        },
    ):
        total = row[0]
        if row[1] is not None:
            works.append((row[1], row[2], row[3]))
    return total, tuple(works)


def held_forms(
    connection: sqlite3.Connection, library: str, token: str
) -> tuple[str, ...]:
    return tuple(
        row[0] for row in connection.execute(GENRE_HELD_FORMS_SQL, (library, token))
    )


def application_by_key(
    connection: sqlite3.Connection, idempotency_digest: str
) -> GenreAnswerApplicationRow | None:
    row = connection.execute(
        f"SELECT {_APPLICATION_COLUMNS} FROM genre_answer_applications "
        "WHERE idempotency_digest=?",
        (idempotency_digest,),
    ).fetchone()
    return None if row is None else _application(row)


def application_by_id(
    connection: sqlite3.Connection, application_id: str
) -> GenreAnswerApplicationRow | None:
    row = connection.execute(
        f"SELECT {_APPLICATION_COLUMNS} FROM genre_answer_applications "
        "WHERE application_id=?",
        (application_id,),
    ).fetchone()
    return None if row is None else _application(row)


def latest_application(
    connection: sqlite3.Connection,
    library: str,
    name_key: str,
    genres: tuple[str, ...] | None,
) -> GenreAnswerApplicationRow | None:
    row = connection.execute(
        f"SELECT {_APPLICATION_COLUMNS} FROM genre_answer_applications "
        "WHERE library_name=? AND name_key=? AND genres IS ? "
        "ORDER BY created_at DESC,application_id DESC LIMIT 1",
        (library, name_key, genres_document(genres)),
    ).fetchone()
    return None if row is None else _application(row)


def insert_application(
    connection: sqlite3.Connection, application: GenreAnswerApplicationRow
) -> None:
    connection.execute(
        f"INSERT INTO genre_answer_applications({_APPLICATION_COLUMNS}) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (
            application.application_id,
            application.library,
            application.revision,
            application.name,
            application.name_key,
            genres_document(application.genres),
            application.group_digest,
            application.listed,
            application.idempotency_digest,
            application.request_digest,
            application.created_at,
        ),
    )


def insert_skip(
    connection: sqlite3.Connection,
    application_id: str,
    work: tuple[str, str],
    position: int,
    review_case_id: str | None,
    outcome: str,
    recorded_at: int,
) -> None:
    """One work the application reached and did not decide; a row already
    there (the same request resumed past it) is kept."""
    connection.execute(
        "INSERT OR IGNORE INTO genre_answer_application_works(application_id,"
        "connection_name,item_id,position,review_case_id,outcome,decision_id,"
        "recorded_at) VALUES(?,?,?,?,?,?,NULL,?)",
        (application_id, *work, position, review_case_id, outcome, recorded_at),
    )


def work_states(
    connection: sqlite3.Connection, application_id: str
) -> tuple[GenreAnswerWorkState, ...]:
    states = []
    for (
        connection_name,
        item_id,
        outcome,
        plan,
        unchanged,
        standing,
    ) in connection.execute(GENRE_ANSWER_WORK_STATES_SQL, (application_id,)):
        state, failure, plan_id = (None, None, None)
        if plan is not None:
            state, failure, plan_id = plan.split(":", 2)
        states.append(
            GenreAnswerWorkState(
                (connection_name, item_id),
                outcome,
                write_state(state, failure or None, bool(unchanged), bool(standing))
                if outcome == "chosen"
                else None,
                plan_id,
            )
        )
    return tuple(states)


# What holds a work's genres against an applied answer, in the order a
# press counts it (#1347 contract 3.1): a pin, any answer of the record, then
# a change made in Audiobookshelf. Binds the connection, library and item.
GENRE_ANSWER_HOLD_SQL: Final = (
    "SELECT EXISTS (SELECT 1 FROM owner_field_answers answer WHERE "
    "answer.connection_name=work.connection_name AND "
    "answer.library_name=work.library_name AND "
    "answer.item_id=work.item_id AND answer.destination='genres' AND "
    "answer.pin_fingerprint IS NOT NULL),"
    "EXISTS (SELECT 1 FROM owner_field_answers answer WHERE "
    "answer.connection_name=work.connection_name AND "
    "answer.library_name=work.library_name AND "
    "answer.item_id=work.item_id AND answer.destination='genres'),"
    + library_edit_item_hold_sql("work", "'genres'")
    + " FROM (SELECT ? AS connection_name,? AS library_name,"
    "? AS item_id) work"
)


def genre_hold(
    connection: sqlite3.Connection, connection_name: str, library: str, item: str
) -> str | None:
    """`pinned`, `owner_answer` or `library_edit` when one holds the work's
    genres, else None."""
    pinned, answered, edited = connection.execute(
        GENRE_ANSWER_HOLD_SQL, (connection_name, library, item)
    ).fetchone()
    if pinned:
        return "pinned"
    if answered:
        return "owner_answer"
    return "library_edit" if edited else None


def work_outcome(
    connection: sqlite3.Connection, application_id: str, work: tuple[str, str]
) -> tuple[str, str | None] | None:
    """The outcome and case of one work an application already reached."""
    row = connection.execute(
        "SELECT outcome,review_case_id FROM genre_answer_application_works "
        "WHERE application_id=? AND connection_name=? AND item_id=?",
        (application_id, *work),
    ).fetchone()
    return None if row is None else (row[0], row[1])


def write_state(
    state: str | None, failure: str | None, unchanged: bool, standing: bool
) -> str | None:
    """Where a chosen decision's write stands: `changed`, `writing`,
    `stopped_connection` or `not_changed` (#1347 contract 5), or `unplanned`
    while the record still holds it and no write is planned yet, which is
    writing only while the library has genres consent (S-3). A connection
    whose retries are used up is not stopped: Try again cannot move it (S-6)."""
    connection_failure = failure in {"connection", "circuit_open"}
    if state is None:
        if unchanged:
            return "changed"
        return "unplanned" if standing else "not_changed"
    if state == "verified":
        return "changed"
    if failure == "connection_exhausted":
        return "not_changed"
    if state in {"planned", "claimed", "applying", "reconciling"}:
        return "writing"
    if state == "retryable":
        return "stopped_connection" if connection_failure else "writing"
    if state in {"stale", "abandoned"} and connection_failure:
        return "stopped_connection"
    return "not_changed"
