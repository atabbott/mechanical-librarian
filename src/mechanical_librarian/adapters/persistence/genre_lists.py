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

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Final

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.genre_answers import written_away_sql
from mechanical_librarian.adapters.persistence.review_sql import (
    _CURRENT_LIBRARY_FROM_SQL,
    _REPORT_AUTHORS_VALUE_SQL,
)
from mechanical_librarian.application.genre_lists import (
    MOST_GENRE_LIST_CHANGES,
    GenreListChangeOutcome,
    GenreListChangeRequest,
    GenreListRefused,
    GenreNameUse,
    GenreWork,
)
from mechanical_librarian.domain.genre_list import (
    EffectiveGenreList,
    GenreList,
    GenreListChange,
    GenreListError,
    apply_genre_list_changes,
    changed_genre_list,
    genre_id_for_owner,
    genre_name_digest,
    genre_name_key,
    starter_effective_list,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    reads_held_genres,
    resolve_policy,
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
    # The memo is bound to the content of every row the revision reaches, so
    # a store put back from a restore point, or another store sharing the
    # memo, never reads a list folded from other rows. One connection reads
    # that content once: its rows never change in its database.
    rows: list[tuple[int, str, str | None, str | None, str | None, str | None]] = []

    def read() -> str:
        rows[:] = connection.execute(
            "SELECT revision,change,name,name_key,genre_id,genres "
            "FROM genre_list_changes WHERE library_name=? AND revision<=? "
            "ORDER BY revision",
            (library, revision),
        ).fetchall()
        if len(rows) != revision or any(
            row[0] != number for number, row in enumerate(rows, start=1)
        ):
            raise sqlite3.DatabaseError("genre list revisions are not continuous")
        return hashlib.sha256(
            json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    content = (
        read()
        if documents is None
        else documents.genre_list_content(connection, library, revision, read)
    )

    def build() -> EffectiveGenreList:
        if not rows and read() != content:
            raise sqlite3.DatabaseError("genre list rows changed")
        return apply_genre_list_changes(
            GenreListChange(
                change,
                name,
                name_key,
                genre_id,
                None if genres is None else tuple(json.loads(genres)),
            )
            for _, change, name, name_key, genre_id, genres in rows
        )

    if documents is None:
        return build()
    return documents.genre_list((library, revision, content), build)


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
            level_fills=proposal.level_fills,
            reads_held_genres=resolution_reads_held_genres(
                connection, proposal.resolved_policy_id, library
            ),
        ).to_json()
        == proposal.to_json()
    )


def resolution_reads_held_genres(
    connection: sqlite3.Connection, resolved_policy_id: str, library: str
) -> bool:
    """Whether the resolution a set was evaluated under has Automatic decide
    genres from the names a work holds (#1347 S8): a stored resolution, or,
    as a first generation stores none, the built-in policy or a saved one
    resolved for the library. Any other is refused, never read as False."""
    row = connection.execute(
        "SELECT document FROM metadata_policy_resolutions "
        "WHERE resolved_policy_id=? LIMIT 1",
        (resolved_policy_id,),
    ).fetchone()
    if row is not None:
        return reads_held_genres(ResolvedMetadataPolicy.from_data(json.loads(row[0])))
    for profile in (
        MetadataPolicyProfile.builtin(),
        *(
            MetadataPolicyProfile.from_data(json.loads(document))
            for (document,) in connection.execute(
                "SELECT document FROM metadata_policy_drafts"
            )
        ),
    ):
        resolved = resolve_policy(profile, library)
        if resolved.resolved_id == resolved_policy_id:
            return reads_held_genres(resolved)
    raise GenreListError("proposal policy resolution is unavailable")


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


# The genres values of the reports Library shows in one library, as Library
# selects them (#1347 contract 5): binds the library.
_LIBRARY_GENRE_NAMES_SQL = (
    _CURRENT_LIBRARY_FROM_SQL
    + " JOIN metadata_report_genre_names gn ON gn.report_id=mr.report_id "
    "WHERE COALESCE(c.outcome,'')<>'tombstoned' AND ml.library_name=?"
)
# A work an applied answer for the name was written to no longer holds it,
# until a later reading brings it back (#1347 S-5).
_STILL_HELD_SQL = (
    " AND NOT (gn.origin='held' AND "
    + written_away_sql("ml", "mr.report_id", "gn.name_key")
    + ")"
)
GENRE_NAME_USES_SQL = (
    "SELECT ml.connection_name,ml.item_id,gn.origin,gn.name,gn.name_key "
    + _LIBRARY_GENRE_NAMES_SQL
    + _STILL_HELD_SQL
)
# What a change can move: each value a work holds or is offered, with the
# work and the report Library shows for it.
GENRE_NAMED_VALUES_SQL = (
    "SELECT ml.connection_name,ml.item_id,ml.report_id,gn.origin,gn.name "
    + _LIBRARY_GENRE_NAMES_SQL
)
# The forms a token names in one library: binds the library and the token.
GENRE_TOKEN_FORMS_SQL = (
    "SELECT gn.name,gn.name_key,count(*) "
    + _LIBRARY_GENRE_NAMES_SQL
    + " AND gn.name_digest=? GROUP BY gn.name,gn.name_key"
)
# The works that hold a name, by title as Names orders them: binds the
# library, the token, the limit and the offset.
GENRE_WORKS_SQL = (
    "WITH held AS MATERIALIZED (SELECT DISTINCT mr.report_id AS report_id,"
    "ml.connection_name AS connection_name,ml.item_id AS item_id,"
    "rc.review_case_id AS review_case_id,facts.title_key AS title_key "
    + _CURRENT_LIBRARY_FROM_SQL
    + " JOIN metadata_report_genre_names gn ON gn.report_id=mr.report_id "
    "AND gn.origin='held' AND gn.name_digest=:token "
    "JOIN metadata_report_browse_facts facts ON facts.report_id=mr.report_id "
    "WHERE COALESCE(c.outcome,'')<>'tombstoned' AND ml.library_name=:library "
    # The key is read only for a work an answer was written to, so the
    # token's covering index still finds the rest (S-5).
    "AND NOT "
    + written_away_sql(
        "ml",
        "mr.report_id",
        "(SELECT held_key.name_key FROM metadata_report_genre_names held_key "
        "WHERE held_key.report_id=mr.report_id AND held_key.origin='held' "
        "AND held_key.name_digest=:token)",
    )
    + "),totals AS (SELECT count(*) AS total FROM held),"
    "page AS MATERIALIZED (SELECT report_id,connection_name,item_id,"
    "review_case_id,title_key FROM held "
    "ORDER BY title_key,connection_name,item_id LIMIT :limit OFFSET :offset) "
    "SELECT totals.total,page.connection_name,page.item_id,page.review_case_id,"
    "CASE WHEN json_extract(report.document,'$.target.fields[0].state')='value' "
    "THEN json_extract(report.document,'$.target.fields[0].value') END,"
    + _REPORT_AUTHORS_VALUE_SQL
    + " FROM totals LEFT JOIN page ON 1 "
    "LEFT JOIN metadata_reports report ON report.report_id=page.report_id "
    "ORDER BY page.title_key,page.connection_name,page.item_id"
)

Restart = Callable[[tuple[str, str, str], str, int, None], tuple[str | None, str]]


def _work(connection_name: str, item_id: str) -> str:
    return connection_name + "\0" + item_id


def read_genre_name_uses(
    connection: sqlite3.Connection, library: str
) -> tuple[GenreNameUse, ...]:
    return tuple(
        GenreNameUse(_work(row[0], row[1]), row[2], row[3], row[4])
        for row in connection.execute(GENRE_NAME_USES_SQL, (library,))
    )


def read_genre_works(
    connection: sqlite3.Connection,
    library: str,
    name_token: str,
    limit: int,
    offset: int,
) -> tuple[int, tuple[GenreWork, ...]]:
    total = 0
    works: list[GenreWork] = []
    for row in connection.execute(
        GENRE_WORKS_SQL,
        {"library": library, "token": name_token, "limit": limit, "offset": offset},
    ):
        total = row[0]
        if row[1] is not None:
            works.append(
                GenreWork(
                    row[1],
                    row[2],
                    row[4],
                    () if row[5] is None else tuple(json.loads(row[5])),
                    row[3],
                )
            )
    return total, tuple(works)


def _named(
    connection: sqlite3.Connection,
    effective: EffectiveGenreList,
    request: GenreListChangeRequest,
) -> tuple[str, str] | None:
    """The name a change is about, and its key: typed, or resolved from its
    token against the list and then the library's own values."""
    if request.name is not None:
        return request.name, genre_name_key(request.name)
    if request.name_token is None:
        return None
    for key, name_row in effective.names.items():
        if genre_name_digest(key) == request.name_token:
            return name_row.name, key
    for genre_row in effective.genres:
        key = genre_name_key(genre_row.name)
        if (
            genre_row.state != "removed"
            and genre_name_digest(key) == request.name_token
        ):
            return genre_row.name, key
    forms = connection.execute(
        GENRE_TOKEN_FORMS_SQL, (request.library, request.name_token)
    ).fetchall()
    if not forms:
        raise GenreListRefused("invalid")
    name, key, _ = min(forms, key=lambda form: (-form[2], form[0]))
    return name, key


def record_genre_list_change(
    connection: sqlite3.Connection,
    request: GenreListChangeRequest,
    idempotency_digest: str,
    created_at: int,
    restart: Restart,
    documents: ActivityDocuments | None = None,
) -> tuple[GenreListChangeOutcome, tuple[str, ...]]:
    """Check one change, append it, and send back to the proposal stage the
    works whose offered values it reads otherwise (contract 3.1), and those
    holding one where Automatic tidies genres (#1347 S8).

    Call it inside the caller's write transaction. Every refusal is raised
    before any row is written. Returns the outcome and the restarted works.
    """
    replay = connection.execute(
        "SELECT library_name,revision,request_digest FROM genre_list_changes "
        "WHERE idempotency_digest=?",
        (idempotency_digest,),
    ).fetchone()
    if replay is not None:
        if replay[2] != request.digest() or replay[0] != request.library:
            raise GenreListRefused("idempotency_conflict")
        return GenreListChangeOutcome(int(replay[1]), True, 0), ()
    current, effective = current_genre_list(connection, request.library, documents)
    if request.revision != current:
        raise GenreListRefused("genre_list_changed")
    named = _named(connection, effective, request)
    name, name_key = (None, None) if named is None else named
    revision = current + 1
    genre_id = (
        genre_id_for_owner(request.library, revision)
        if request.change == "add_genre"
        else request.genre_id
    )
    if request.change in {"remove_genre", "undo_genre"}:
        name = name_key = None
    try:
        change = GenreListChange(
            request.change, name, name_key, genre_id, request.genres
        )
    except GenreListError as error:
        raise GenreListRefused("invalid") from error
    prior = genre_list_changes(connection, request.library, current)
    after = changed_genre_list(effective, prior, change, replace=request.replace)
    if isinstance(after, str):
        raise GenreListRefused(after)
    if current >= MOST_GENRE_LIST_CHANGES:
        raise GenreListRefused("changes_full")
    connection.execute(
        "INSERT INTO genre_list_changes(library_name,revision,change,name,name_key,"
        "genre_id,genres,idempotency_digest,request_digest,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            request.library,
            revision,
            change.kind,
            change.name,
            change.name_key,
            change.genre_id,
            None if change.genres is None else _canonical_json(list(change.genres)),
            idempotency_digest,
            request.digest(),
            created_at,
        ),
    )
    restarted = _restart_changed_works(
        connection, request.library, effective, after, created_at, restart
    )
    return GenreListChangeOutcome(revision, False, len(restarted)), restarted


def _restart_changed_works(
    connection: sqlite3.Connection,
    library: str,
    before: EffectiveGenreList,
    after: EffectiveGenreList,
    updated_at: int,
    restart: Restart,
) -> tuple[str, ...]:
    """Restart each work whose current report offers a value the change reads
    otherwise (contract 3.1), or, where Automatic decides genres from the
    names a work holds, holds one (#1347 S8). An offered value that is unknown
    or left out offers no genre either way; a held one is kept when unknown
    and dropped when left out by Tidy and add, so it is told apart."""
    reads_held = _automatic_reads_held_genres(connection, library)
    named = connection.execute(GENRE_NAMED_VALUES_SQL, (library,)).fetchall()
    moved: dict[tuple[str, str], bool] = {}
    candidates: dict[tuple[str, str], str] = {}
    for connection_name, item_id, report_id, origin, value in named:
        if origin == "held" and not reads_held:
            continue
        if (origin, value) not in moved:
            read_before = before.reader.read(value)
            read_after = after.reader.read(value)
            moved[(origin, value)] = (
                read_before != read_after
                if origin == "held"
                else (read_before or ()) != (read_after or ())
            )
        if moved[(origin, value)]:
            candidates[(connection_name, item_id)] = report_id
    restarted: list[str] = []
    for (connection_name, item_id), report_id in sorted(candidates.items()):
        work_id, outcome = restart(
            (connection_name, library, item_id), report_id, updated_at, None
        )
        if outcome == "restarted" and work_id is not None:
            restarted.append(work_id)
    return tuple(restarted)


def _automatic_reads_held_genres(connection: sqlite3.Connection, library: str) -> bool:
    """Whether the library's current resolution sends genres to Automatic
    under an option that reads the names a work holds."""
    resolved = current_library_resolution(connection, library)
    return resolved is not None and reads_held_genres(resolved)


def current_library_resolution(
    connection: sqlite3.Connection, library: str
) -> ResolvedMetadataPolicy | None:
    """The active policy's resolution for a library: the one stored at the
    current generation, or, for a library none of whose books was proposed
    since the policy was saved, the saved policy resolved for it, as
    preparation does (#2941), though without a configured override, which
    only its first proposal reads. None before any policy is active."""
    row = connection.execute(
        "SELECT r.document,d.document FROM metadata_policy_state s "
        "JOIN metadata_policy_drafts d ON d.policy_id=s.active_policy_id "
        "LEFT JOIN metadata_policy_resolutions r "
        "ON r.generation=s.generation AND r.library_name=? WHERE s.singleton=1",
        (library,),
    ).fetchone()
    if row is None:
        return None
    return (
        resolve_policy(MetadataPolicyProfile.from_data(json.loads(row[1])), library)
        if row[0] is None
        else ResolvedMetadataPolicy.from_data(json.loads(row[0]))
    )
