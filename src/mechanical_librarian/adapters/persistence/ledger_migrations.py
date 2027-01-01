"""The ledger's migrations (ADR-0108, "Ledger format and migrations").

Each step migrates the ledger from exactly one `ledger_format_version` to the
next, in code: no generic SQL, no configured step, no downgrade and no
import. Only `regenerate-derived` runs the chain, once on admission's private
scratch copy and once inside its one transaction, straight after the derived
drop, so a step reads only its connection and is deterministic.

A step declares the earlier ledger objects it drops or alters (`replaced`)
and the ones it creates or alters (`created`), so the ledger objects of an
earlier format are derived backwards from this build's, and admission checks
an earlier ledger at its own format.

The chain keeps what the owner decided: `human_decisions` and its order, the
record (`owner_field_answers`, its question halves included) and Resume's
history (`owner_field_events`) leave it exactly as they entered, over the
columns they entered with, and no authority or consent appears, disappears or
becomes current. Authority a migration invalidates becomes history through
the revocation that follows it in the same transaction. Each consent binds
the destination set, the envelope schema and the resolution it was granted
under, so the run then carries every consent current under the earlier
format's envelope (`CONSENT_ENVELOPES`) to this build's, a rewritten
resolution included, and adds each destination this build adds. At an
unbound generation 1, whose resolution is this build's code, every consent
current for a resolved library carries (#2184).

A step may also reset what a change cannot keep (#2156): it names the source
format's tables it empties (`resets`, each child before its parent) and the
words the owner reads for them (`reset_words`). The runner empties them at
the step's own place in the chain, before the step runs, and the checks of
what the chain keeps skip exactly those tables. No reset ever names the
ledger's own record, what every reset keeps (`RESET_KEPT`), consent or the
policy resolutions its carry reads, the write holds and their back-off steps,
or write history, and around each reset step the kept tables' rows stay exactly as
they were. A run only resets once the owner confirmed it. This build's chain
resets nothing.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.upgrade_notice import (
    RESET_WORD_CHARACTERS_MAX,
    RESET_WORDS_MAX,
)

LedgerObject = tuple[str, str, str, str | None]  # type, name, owning table, sql

_INCOMPATIBLE = "database is unavailable or incompatible"
# Each table the chain must leave exactly as it was, in stored order.
_PRESERVED = (
    ("human_decisions", "rowid"),
    ("owner_field_answers", "connection_name,library_name,item_id,destination"),
    ("owner_field_events", "rowid"),
)
# Each authority table, by its key, whose rows the chain never adds, removes
# or makes current.
_AUTHORITY = (
    ("field_effect_authorities", "decision_id"),
    ("field_effect_consents", "consent_id"),
)
# What every reset keeps, row for row: the owner's settings and source keys,
# reviewer access and its keys, the owner password (a secret of the settings)
# and the owner's half of preparation control (#2156).
RESET_KEPT = (
    "owner_settings",
    "owner_setting_secrets",
    "reviewer_access",
    "reviewer_access_secrets",
    "review_preparation_owner_control",
)
# What no reset names: the ledger's own record, what every reset keeps,
# consent, which no upgrade asks for again (#2184), the policy resolutions
# its carry reads, the write holds and their back-off steps, which ADR-0039
# keeps across upgrades, and write history, a durable audit record
# (AGENTS.md, "Product contract"). Every table that references
# `field_effects` is write history too, found at the source format.
_NEVER_RESET = frozenset(
    {
        "ledger_meta",
        *RESET_KEPT,
        "field_effect_consents",
        "metadata_policy_resolutions",
        "field_effect_suspensions",
        "field_effect_hold_steps",
        "field_effect_authorities",
        "field_effect_no_changes",
        "field_effects",
        # The applied genre answers: an audit record, and what binds each
        # unwritten applied decision's value when it is carried (#1347).
        "genre_answer_applications",
        "genre_answer_application_works",
    }
)


@dataclass(frozen=True, slots=True)
class LedgerMigration:
    """One step, from ledger format `source` to exactly `source + 1`."""

    source: int
    migrate: Callable[[sqlite3.Connection], None]
    # The source format's ledger objects this step drops or alters, as stored.
    replaced: tuple[LedgerObject, ...] = ()
    # The (type, name) of each target-format object it creates or alters.
    created: frozenset[tuple[str, str]] = frozenset()
    # The source format's tables it empties before it runs, each child before
    # its parent, and what the owner reads it resets, one line each (#2156).
    resets: tuple[str, ...] = ()
    reset_words: tuple[str, ...] = ()


# --- Format 1 -> 2: reviewer-access-v7 (ADR-0109 s7, #2097) -------------------
# Each format's reviewer access tables, frozen as stored: a step never reads
# this build's DDL or document model, so it keeps its meaning when they move.
_V1_REVIEWER_ACCESS_SQL = "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1),revision INTEGER NOT NULL CHECK(revision>=1),document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 262144 AND json_extract(document,'$.schema_version')='reviewer-access-v6'))"
_V1_REVIEWER_ACCESS_SECRETS_SQL = "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY NOT NULL CHECK(field_id='openrouter.api_key'),value TEXT NOT NULL CHECK(typeof(value)='text' AND length(CAST(value AS BLOB)) BETWEEN 1 AND 2048))"
V2_REVIEWER_ACCESS_SQL = "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1),revision INTEGER NOT NULL CHECK(revision>=1),document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 262144 AND json_extract(document,'$.schema_version')='reviewer-access-v7'))"
V2_REVIEWER_ACCESS_SECRETS_SQL = "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY NOT NULL CHECK(field_id IN ('anthropic.api_key','openai.api_key','openrouter.api_key')),value TEXT NOT NULL CHECK(typeof(value)='text' AND length(CAST(value AS BLOB)) BETWEEN 1 AND 2048))"
_V6_KEYS = frozenset(
    {
        "schema_version",
        "revision",
        "cover_observation",
        "description_rewrite",
        "description_metadata",
        "cover_metadata",
        "cover_taste_build",
        "taste_metadata",
        "cover_taste_judge",
        "judge_metadata",
    }
)
_V6_TASKS = (
    "cover_observation",
    "description_rewrite",
    "cover_taste_build",
    "cover_taste_judge",
)


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate key")
    return value


def _reviewer_access_v7(revision: object, document: object) -> tuple[int, str]:
    """The v7 document for one stored v6 row: each Codex task off, every
    OpenRouter selection and all metadata kept, the next revision. Plain
    dict edits over the exact v6 shape; any other shape is refused."""
    if type(revision) is not int or type(document) is not str:
        raise ValueError("not a reviewer-access-v6 row")
    value = json.loads(document, object_pairs_hook=_no_duplicate_keys)
    if (
        type(value) is not dict
        or value.keys() != _V6_KEYS
        or value["schema_version"] != "reviewer-access-v6"
        or type(value["revision"]) is not int
        or value["revision"] != revision
        or _canonical_json(value) != document
    ):
        raise ValueError("not a reviewer-access-v6 row")
    for task in _V6_TASKS:
        selection = value[task]
        if selection == {"engine": "codex"}:
            value[task] = None
        elif selection is not None and (
            type(selection) is not dict
            or selection.keys() != {"engine", "model"}
            or selection["engine"] != "openrouter"
            or type(selection["model"]) is not str
        ):
            raise ValueError("not a reviewer-access-v6 row")
    value["schema_version"] = "reviewer-access-v7"
    value["revision"] = revision + 1
    return revision + 1, _canonical_json(value)


def _migrate_reviewer_access_v7(connection: sqlite3.Connection) -> None:
    """Recreate both reviewer access tables from the frozen format-2 DDL
    (dropped and created, never renamed, so the stored SQL is the DDL's own
    text), with the one document upgraded and every key kept as it was."""
    rows = connection.execute(
        "SELECT singleton,revision,document FROM reviewer_access"
    ).fetchall()
    secrets = connection.execute(
        "SELECT field_id,value FROM reviewer_access_secrets ORDER BY field_id"
    ).fetchall()
    upgraded = [(singleton, *_reviewer_access_v7(*row)) for singleton, *row in rows]
    connection.execute("DROP TABLE reviewer_access_secrets")
    connection.execute("DROP TABLE reviewer_access")
    connection.execute(V2_REVIEWER_ACCESS_SQL)
    connection.execute(V2_REVIEWER_ACCESS_SECRETS_SQL)
    connection.executemany(
        "INSERT INTO reviewer_access(singleton,revision,document) VALUES(?,?,?)",
        upgraded,
    )
    connection.executemany(
        "INSERT INTO reviewer_access_secrets(field_id,value) VALUES(?,?)", secrets
    )


# --- Format 2 -> 3: an owner's chosen description keeps its question (#2153) --
# The table and its two triggers, frozen as format 3 creates them. It starts
# empty: a description chosen before format 3 has no question, so the next
# reading asks it again once (ADR-0108, step 5).
V3_AUTHORED_DESCRIPTION_QUESTIONS_SQL = "CREATE TABLE owner_authored_description_questions (decision_id TEXT PRIMARY KEY NOT NULL REFERENCES owner_authored_descriptions(decision_id), offer_digest TEXT NOT NULL CHECK(length(offer_digest)=64 AND offer_digest NOT GLOB '*[^0-9a-f]*'), seen_target_digest TEXT NOT NULL CHECK(length(seen_target_digest)=64 AND seen_target_digest NOT GLOB '*[^0-9a-f]*'), carried_from TEXT REFERENCES owner_authored_descriptions(decision_id) CHECK(carried_from IS NULL OR carried_from<>decision_id))"
V3_AUTHORED_DESCRIPTION_QUESTION_TRIGGERS = {
    f"owner_authored_description_questions_no_{operation}": (
        f"CREATE TRIGGER owner_authored_description_questions_no_{operation} "
        f"BEFORE {operation.upper()} ON owner_authored_description_questions "
        "BEGIN SELECT RAISE(ABORT, 'description history is immutable'); END"
    )
    for operation in ("update", "delete")
}


def _create_authored_description_questions(connection: sqlite3.Connection) -> None:
    """Create the empty question table and its triggers; no row is written."""
    connection.execute(V3_AUTHORED_DESCRIPTION_QUESTIONS_SQL)
    for statement in V3_AUTHORED_DESCRIPTION_QUESTION_TRIGGERS.values():
        connection.execute(statement)


# --- Format 3 -> 4: the question check records a cover's outcome (#2154) ----
# `carry_outcomes` as format 3 stored it, which refused a cover row, and as
# format 4 creates it, which admits one; its two triggers are unchanged but
# listed, as dropping the table drops them. A CHECK cannot be altered, so the
# table is dropped and created again, never renamed, and every row is kept in
# stored order. No earlier build wrote a cover row, so nothing is backfilled.
_V3_CARRY_OUTCOMES_SQL = "CREATE TABLE carry_outcomes (answer_id TEXT NOT NULL CHECK(answer_id GLOB 'human_decision_[0-9a-f]*' AND length(answer_id)=79), review_case_id TEXT NOT NULL CHECK(review_case_id GLOB 'review_case_[0-9a-f]*' AND length(review_case_id)=76), episode INTEGER NOT NULL CHECK(typeof(episode)='integer' AND episode>=0), connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, destination TEXT NOT NULL CHECK(length(destination) BETWEEN 1 AND 64 AND destination<>'cover'), outcome TEXT NOT NULL CHECK(outcome IN ('carried','resume_pending','deferred','asked_again','question_changed','target_changed','invalid')), carried_decision_id TEXT CHECK(carried_decision_id IS NULL OR (carried_decision_id GLOB 'human_decision_[0-9a-f]*' AND length(carried_decision_id)=79)), checked_at INTEGER NOT NULL CHECK(typeof(checked_at)='integer' AND checked_at>=0), derived_epoch INTEGER NOT NULL CHECK(typeof(derived_epoch)='integer' AND derived_epoch>=0), CHECK((outcome='carried')=(carried_decision_id IS NOT NULL)), PRIMARY KEY(answer_id,review_case_id,episode)) WITHOUT ROWID"
V4_CARRY_OUTCOMES_SQL = "CREATE TABLE carry_outcomes (answer_id TEXT NOT NULL CHECK(answer_id GLOB 'human_decision_[0-9a-f]*' AND length(answer_id)=79), review_case_id TEXT NOT NULL CHECK(review_case_id GLOB 'review_case_[0-9a-f]*' AND length(review_case_id)=76), episode INTEGER NOT NULL CHECK(typeof(episode)='integer' AND episode>=0), connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, destination TEXT NOT NULL CHECK(length(destination) BETWEEN 1 AND 64), outcome TEXT NOT NULL CHECK(outcome IN ('carried','resume_pending','deferred','asked_again','question_changed','target_changed','invalid')), carried_decision_id TEXT CHECK(carried_decision_id IS NULL OR (carried_decision_id GLOB 'human_decision_[0-9a-f]*' AND length(carried_decision_id)=79)), checked_at INTEGER NOT NULL CHECK(typeof(checked_at)='integer' AND checked_at>=0), derived_epoch INTEGER NOT NULL CHECK(typeof(derived_epoch)='integer' AND derived_epoch>=0), CHECK((outcome='carried')=(carried_decision_id IS NOT NULL)), PRIMARY KEY(answer_id,review_case_id,episode)) WITHOUT ROWID"
V4_CARRY_OUTCOME_TRIGGERS = {
    "carry_outcomes_no_delete": "CREATE TRIGGER carry_outcomes_no_delete BEFORE DELETE ON carry_outcomes BEGIN SELECT RAISE(ABORT, 'carry outcomes are kept'); END",
    "carry_outcomes_final": "CREATE TRIGGER carry_outcomes_final BEFORE UPDATE ON carry_outcomes WHEN OLD.outcome NOT IN ('deferred','resume_pending') BEGIN SELECT RAISE(ABORT, 'a final carry outcome is kept'); END",
}
_CARRY_OUTCOME_COLUMNS = (
    "answer_id,review_case_id,episode,connection_name,library_name,item_id,"
    "destination,outcome,carried_decision_id,checked_at,derived_epoch"
)


def _carry_outcomes_admit_covers(connection: sqlite3.Connection) -> None:
    """Create `carry_outcomes` again from the frozen format-4 DDL, which
    admits a cover row, with its triggers and every row in stored order.
    Dropping the table fires no trigger."""
    rows = connection.execute(
        f"SELECT {_CARRY_OUTCOME_COLUMNS} FROM carry_outcomes ORDER BY "
        "answer_id,review_case_id,episode"
    ).fetchall()
    connection.execute("DROP TABLE carry_outcomes")
    connection.execute(V4_CARRY_OUTCOMES_SQL)
    for statement in V4_CARRY_OUTCOME_TRIGGERS.values():
        connection.execute(statement)
    connection.executemany(
        f"INSERT INTO carry_outcomes({_CARRY_OUTCOME_COLUMNS}) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )


# --- Format 4 -> 5: what each regeneration set aside (#2155) ----------------
# The table and its two triggers, frozen as format 5 creates them. It starts
# empty: no earlier run kept its list, so the notice after an earlier run
# lists nothing.
V5_REGENERATION_SET_ASIDE_SQL = "CREATE TABLE regeneration_set_aside (regeneration_id INTEGER NOT NULL REFERENCES derived_regenerations(regeneration_id), position INTEGER NOT NULL CHECK(typeof(position)='integer' AND position>=1), kind TEXT NOT NULL CHECK(kind IN ('resume_closed','policy_settled','description_asked','cover_asked')), connection_name TEXT, library_name TEXT, item_id TEXT, destination TEXT CHECK(length(destination) BETWEEN 1 AND 64), CHECK((kind='policy_settled')=(connection_name IS NULL) AND (connection_name IS NULL)=(library_name IS NULL) AND (connection_name IS NULL)=(item_id IS NULL) AND (connection_name IS NULL)=(destination IS NULL)), CHECK(kind<>'description_asked' OR destination='description'), CHECK(kind<>'cover_asked' OR destination='cover'), PRIMARY KEY(regeneration_id,position)) WITHOUT ROWID"
V5_REGENERATION_SET_ASIDE_TRIGGERS = {
    f"regeneration_set_aside_no_{operation}": (
        f"CREATE TRIGGER regeneration_set_aside_no_{operation} BEFORE "
        f"{operation.upper()} ON regeneration_set_aside "
        "BEGIN SELECT RAISE(ABORT, 'set-aside lists are append-only'); END"
    )
    for operation in ("update", "delete")
}


def _create_regeneration_set_aside(connection: sqlite3.Connection) -> None:
    """Create the empty set-aside table and its triggers; no row is
    written."""
    connection.execute(V5_REGENERATION_SET_ASIDE_SQL)
    for statement in V5_REGENERATION_SET_ASIDE_TRIGGERS.values():
        connection.execute(statement)


# --- Format 5 -> 6: how far along its holds each field is (#2188) ----------
# The table, frozen as format 6 creates it. It starts empty: a hold an earlier
# build recorded reads as the first step, so it lifts an hour after its latest
# unexpected answer.
V6_FIELD_EFFECT_HOLD_STEPS_SQL = "CREATE TABLE field_effect_hold_steps (connection_name TEXT NOT NULL CHECK(length(connection_name) BETWEEN 1 AND 128), destination TEXT NOT NULL CHECK(length(destination) BETWEEN 1 AND 64), step INTEGER NOT NULL CHECK(typeof(step)='integer' AND step BETWEEN 1 AND 6), written INTEGER NOT NULL CHECK(written IN (0,1)), updated_at INTEGER NOT NULL CHECK(typeof(updated_at)='integer' AND updated_at>=0), PRIMARY KEY(connection_name,destination)) WITHOUT ROWID"


def _create_field_effect_hold_steps(connection: sqlite3.Connection) -> None:
    """Create the empty hold-step table; no row is written."""
    connection.execute(V6_FIELD_EFFECT_HOLD_STEPS_SQL)


# --- Format 6 -> 7: an upgrade run carries consent (#2184) -------------------
# A consent's basis may name the run that carried or added it. No row and no
# object changes: the run's own carry writes those bases after the chain.
def _consent_bases_admit_upgrades(_connection: sqlite3.Connection) -> None:
    """Change nothing; format 7 only admits the two upgrade bases."""


# --- Format 7 -> 8: values changed in Audiobookshelf (ADR-0085 Amendment 7) --
# The table, its index and triggers, and an index on the no-change rows,
# frozen as format 8 creates them. It
# starts empty: the next reading of each book notices a field the library
# changed since the product last left it.
V8_OWNER_LIBRARY_EDITS_SQL = "CREATE TABLE owner_library_edits (edit_id TEXT PRIMARY KEY NOT NULL CHECK(edit_id GLOB 'library_edit_[0-9a-f]*' AND length(edit_id)=77), connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, destination TEXT NOT NULL CHECK(length(destination) BETWEEN 1 AND 64 AND destination<>'cover'), ordinal INTEGER NOT NULL UNIQUE CHECK(typeof(ordinal)='integer' AND ordinal>0), basis_kind TEXT NOT NULL CHECK(basis_kind IN ('write','no_change')), basis_id TEXT NOT NULL CHECK(length(basis_id) BETWEEN 1 AND 128), basis_version TEXT NOT NULL CHECK(length(basis_version)=64 AND basis_version NOT GLOB '*[^0-9a-f]*'), observed_version TEXT NOT NULL CHECK(length(observed_version)=64 AND observed_version NOT GLOB '*[^0-9a-f]*'), observed_value_document TEXT NOT NULL CHECK(typeof(observed_value_document)='text' AND json_valid(observed_value_document) AND length(CAST(observed_value_document AS BLOB)) BETWEEN 2 AND 1048576), review_case_id TEXT NOT NULL CHECK(review_case_id GLOB 'review_case_[0-9a-f]*' AND length(review_case_id)=76), recorded_at INTEGER NOT NULL CHECK(typeof(recorded_at)='integer' AND recorded_at>=0), CHECK(basis_version<>observed_version)) WITHOUT ROWID"
V8_OWNER_LIBRARY_EDITS_KEY_INDEX_SQL = "CREATE INDEX owner_library_edits_key ON owner_library_edits(connection_name,library_name,item_id,destination,ordinal)"
V8_FIELD_EFFECT_NO_CHANGES_KEY_INDEX_SQL = "CREATE INDEX field_effect_no_changes_key ON field_effect_no_changes(connection_name,library_name,work_id,destination,occurred_at DESC,decision_id DESC)"
V8_OWNER_LIBRARY_EDIT_TRIGGERS = {
    f"owner_library_edits_no_{operation}": (
        f"CREATE TRIGGER owner_library_edits_no_{operation} BEFORE "
        f"{operation.upper()} ON owner_library_edits BEGIN SELECT "
        "RAISE(ABORT, 'owner library edits are append-only'); END"
    )
    for operation in ("update", "delete")
}


def _create_owner_library_edits(connection: sqlite3.Connection) -> None:
    """Create the empty table, its index and triggers, and the index the
    basis lookup reads the latest no-change row by; no row is written."""
    connection.execute(V8_OWNER_LIBRARY_EDITS_SQL)
    connection.execute(V8_OWNER_LIBRARY_EDITS_KEY_INDEX_SQL)
    connection.execute(V8_FIELD_EFFECT_NO_CHANGES_KEY_INDEX_SQL)
    for statement in V8_OWNER_LIBRARY_EDIT_TRIGGERS.values():
        connection.execute(statement)


# --- Format 8 -> 9: the library a write permission was given for (#2418) ---
# The table, frozen as format 9 creates it. It starts empty: a permission an
# earlier build kept is bound to the library the process starts with.
V9_FIELD_EFFECT_CONSENT_LIBRARIES_SQL = "CREATE TABLE field_effect_consent_libraries (connection_name TEXT NOT NULL CHECK(length(connection_name) BETWEEN 1 AND 128), library_name TEXT NOT NULL CHECK(length(library_name) BETWEEN 1 AND 128), library_id TEXT CHECK(library_id IS NULL OR (typeof(library_id)='text' AND length(library_id) BETWEEN 1 AND 128)), bound_at INTEGER NOT NULL CHECK(typeof(bound_at)='integer' AND bound_at>=0), PRIMARY KEY(connection_name,library_name)) WITHOUT ROWID"


def _create_field_effect_consent_libraries(connection: sqlite3.Connection) -> None:
    """Create the empty consent library table; no row is written."""
    connection.execute(V9_FIELD_EFFECT_CONSENT_LIBRARIES_SQL)


# --- Format 9 -> 10: scans run every 5 minutes by default (#2373) -----------
# The owner settings document's schema names the polling interval's default,
# 300 seconds where it was 900. A stored document names its interval
# explicitly, so no row and no object changes: a saved 900 stays 900.
def _settings_default_polls_sooner(_connection: sqlite3.Connection) -> None:
    """Change nothing; format 10 only names a shorter default interval."""


# --- Format 10 -> 11: a daily limit on cover and description requests (#2773)
# `reviewer_task_requests` as format 10 stored it, which counted only the
# taste tasks, and as format 11 creates it, which counts cover comparisons and
# description rewrites too and records when a limit was reached and when the
# descriptions it refused were asked again. A CHECK cannot be altered, so the
# table is dropped and created again, never renamed, and every row is kept in
# stored order with neither time: no earlier build refused at these limits.
_V10_REVIEWER_TASK_REQUESTS_SQL = "CREATE TABLE reviewer_task_requests (task TEXT NOT NULL CHECK(task IN ('cover_taste_build','cover_taste_judge')), day INTEGER NOT NULL CHECK(typeof(day)='integer' AND day>=0), requests INTEGER NOT NULL CHECK(typeof(requests)='integer' AND requests>=0), stopped TEXT CHECK(stopped IS NULL OR stopped='unknown_charge'), PRIMARY KEY(task,day))"
V11_REVIEWER_TASK_REQUESTS_SQL = "CREATE TABLE reviewer_task_requests (task TEXT NOT NULL CHECK(task IN ('cover_taste_build','cover_taste_judge','cover_observation','description_rewrite')), day INTEGER NOT NULL CHECK(typeof(day)='integer' AND day>=0), requests INTEGER NOT NULL CHECK(typeof(requests)='integer' AND requests>=0), stopped TEXT CHECK(stopped IS NULL OR stopped='unknown_charge'), reached_at INTEGER CHECK(reached_at IS NULL OR (typeof(reached_at)='integer' AND reached_at>=0 AND task IN ('cover_observation','description_rewrite'))), resumed_at INTEGER CHECK(resumed_at IS NULL OR (typeof(resumed_at)='integer' AND reached_at IS NOT NULL AND resumed_at>=reached_at)), PRIMARY KEY(task,day))"


def _task_requests_admit_daily_limits(connection: sqlite3.Connection) -> None:
    """Create `reviewer_task_requests` again from the frozen format-11 DDL,
    with every row in stored order and neither limit time set."""
    rows = connection.execute(
        "SELECT task,day,requests,stopped FROM reviewer_task_requests ORDER BY task,day"
    ).fetchall()
    connection.execute("DROP TABLE reviewer_task_requests")
    connection.execute(V11_REVIEWER_TASK_REQUESTS_SQL)
    connection.executemany(
        "INSERT INTO reviewer_task_requests(task,day,requests,stopped,reached_at,"
        "resumed_at) VALUES(?,?,?,?,NULL,NULL)",
        rows,
    )


# --- Format 11 -> 12: a browser address per connection (#2876) --------------
# The owner settings document's schema admits an optional `browser_address` on
# each connection. A document that names none is stored without the key, so no
# row and no object changes.
def _settings_admit_a_browser_address(_connection: sqlite3.Connection) -> None:
    """Change nothing; format 12 only admits an optional settings key."""


# --- Format 12 -> 13: what each reviewer question costs (ADR-0120, #2278) --
# The open charges and the month's totals, frozen as format 13 creates them.
# Both start empty: no earlier question was charged.
V13_REVIEWER_OPEN_CHARGES_SQL = "CREATE TABLE reviewer_open_charges (charge_id INTEGER PRIMARY KEY, month TEXT NOT NULL CHECK(typeof(month)='text' AND length(month)=7 AND month GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]'), task TEXT NOT NULL CHECK(task IN ('cover_observation','description_rewrite','cover_taste_build','cover_taste_judge')), engine TEXT NOT NULL CHECK(engine IN ('anthropic','openai','openrouter')), model TEXT NOT NULL CHECK(typeof(model)='text' AND length(model) BETWEEN 1 AND 256), worst_case INTEGER CHECK(worst_case IS NULL OR (typeof(worst_case)='integer' AND worst_case>=0)), opened_at INTEGER NOT NULL CHECK(typeof(opened_at)='integer' AND opened_at>=0))"
V13_REVIEWER_SPENDING_SQL = "CREATE TABLE reviewer_spending (month TEXT NOT NULL CHECK(typeof(month)='text' AND length(month)=7 AND month GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]'), task TEXT NOT NULL CHECK(task IN ('cover_observation','description_rewrite','cover_taste_build','cover_taste_judge')), engine TEXT NOT NULL CHECK(engine IN ('anthropic','openai','openrouter')), model TEXT NOT NULL CHECK(typeof(model)='text' AND length(model) BETWEEN 1 AND 256), questions INTEGER NOT NULL CHECK(typeof(questions)='integer' AND questions>=1), reported INTEGER NOT NULL CHECK(typeof(reported)='integer' AND reported>=0), unconfirmed_questions INTEGER NOT NULL CHECK(typeof(unconfirmed_questions)='integer' AND unconfirmed_questions>=0), unconfirmed INTEGER NOT NULL CHECK(typeof(unconfirmed)='integer' AND unconfirmed>=0), unpriced_questions INTEGER NOT NULL CHECK(typeof(unpriced_questions)='integer' AND unpriced_questions>=0), PRIMARY KEY(month,task,engine,model), CHECK(unconfirmed_questions+unpriced_questions<=questions))"


def _create_reviewer_spending(connection: sqlite3.Connection) -> None:
    """Create the empty open-charge and monthly total tables; no row is
    written."""
    connection.execute(V13_REVIEWER_OPEN_CHARGES_SQL)
    connection.execute(V13_REVIEWER_SPENDING_SQL)


# --- Format 13 -> 14: each library's genre list changes (#1347) ---
# The table and its triggers, frozen as format 14 creates them. It starts
# empty: every library's list is the shipped one until the owner changes it.
V14_GENRE_LIST_CHANGES_SQL = "CREATE TABLE genre_list_changes (library_name TEXT NOT NULL CHECK(typeof(library_name)='text' AND length(library_name) BETWEEN 1 AND 128), revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision BETWEEN 1 AND 20000), change TEXT NOT NULL CHECK(change IN ('map_name','leave_out','make_unknown','undo_name','add_genre','rename_genre','remove_genre','undo_genre')), name TEXT CHECK(name IS NULL OR (typeof(name)='text' AND length(name) BETWEEN 1 AND 512)), name_key TEXT CHECK(name_key IS NULL OR (typeof(name_key)='text' AND length(name_key) BETWEEN 1 AND 2048)), genre_id TEXT CHECK(genre_id IS NULL OR (length(genre_id)=64 AND genre_id NOT GLOB '*[^0-9a-f]*')), genres TEXT CHECK(genres IS NULL OR (json_valid(genres) AND json_array_length(genres) BETWEEN 1 AND 2)), idempotency_digest TEXT NOT NULL UNIQUE CHECK(length(idempotency_digest)=64 AND idempotency_digest NOT GLOB '*[^0-9a-f]*'), request_digest TEXT NOT NULL CHECK(length(request_digest)=64 AND request_digest NOT GLOB '*[^0-9a-f]*'), created_at INTEGER NOT NULL CHECK(typeof(created_at)='integer' AND created_at>=0), CHECK((change='map_name' AND name IS NOT NULL AND name_key IS NOT NULL AND genres IS NOT NULL AND genre_id IS NULL) OR (change IN ('leave_out','make_unknown','undo_name') AND name IS NOT NULL AND name_key IS NOT NULL AND genres IS NULL AND genre_id IS NULL) OR (change IN ('add_genre','rename_genre') AND name IS NOT NULL AND name_key IS NOT NULL AND genre_id IS NOT NULL AND genres IS NULL) OR (change IN ('remove_genre','undo_genre') AND genre_id IS NOT NULL AND name IS NULL AND name_key IS NULL AND genres IS NULL)), PRIMARY KEY(library_name,revision)) WITHOUT ROWID"
V14_GENRE_LIST_CHANGE_TRIGGERS = {
    f"genre_list_changes_no_{operation}": (
        f"CREATE TRIGGER genre_list_changes_no_{operation} BEFORE "
        f"{operation.upper()} ON genre_list_changes BEGIN SELECT "
        "RAISE(ABORT, 'genre list changes are append-only'); END"
    )
    for operation in ("update", "delete")
}


def _create_genre_list_changes(connection: sqlite3.Connection) -> None:
    """Create the empty table and its triggers; no row is written."""
    connection.execute(V14_GENRE_LIST_CHANGES_SQL)
    for statement in V14_GENRE_LIST_CHANGE_TRIGGERS.values():
        connection.execute(statement)


# --- Format 14 -> 15: the reviewer's monthly spending limit (ADR-0120, #2278)
# The limit and the owner's latest answer, frozen as format 15 creates them.
# It starts with no row, which is no limit: none is the state after an
# upgrade (decision 1).
V15_REVIEWER_SPENDING_LIMIT_SQL = "CREATE TABLE reviewer_spending_limit (singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1), limit_dollars INTEGER CHECK(limit_dollars IS NULL OR (typeof(limit_dollars)='integer' AND limit_dollars BETWEEN 1 AND 10000)), revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>=1), changed_at INTEGER NOT NULL CHECK(typeof(changed_at)='integer' AND changed_at>=0), answer TEXT CHECK(answer IS NULL OR answer IN ('ask','without')), answer_month TEXT CHECK(answer_month IS NULL OR (typeof(answer_month)='text' AND length(answer_month)=7 AND answer_month GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]')), answer_revision INTEGER CHECK(answer_revision IS NULL OR (typeof(answer_revision)='integer' AND answer_revision>=1)), answered_at INTEGER CHECK(answered_at IS NULL OR (typeof(answered_at)='integer' AND answered_at>=0)), pressed INTEGER NOT NULL DEFAULT 0 CHECK(pressed IN (0,1)), CHECK((answer IS NULL)=(answer_month IS NULL) AND (answer IS NULL)=(answer_revision IS NULL) AND (answer IS NULL)=(answered_at IS NULL)), CHECK(answer IS NOT NULL OR pressed=0))"


def _create_reviewer_spending_limit(connection: sqlite3.Connection) -> None:
    """Create the empty monthly limit table; no row is written."""
    connection.execute(V15_REVIEWER_SPENDING_LIMIT_SQL)


# --- Format 15 -> 16: an answer for a genre name applied to its works (#1347) -
# The tables, index and triggers, frozen as format 16 creates them. They start
# empty: no answer has been applied before this format.
V16_GENRE_ANSWER_APPLICATIONS_SQL = "CREATE TABLE genre_answer_applications (application_id TEXT PRIMARY KEY NOT NULL CHECK(length(application_id)=64 AND application_id NOT GLOB '*[^0-9a-f]*'), library_name TEXT NOT NULL CHECK(typeof(library_name)='text' AND length(library_name) BETWEEN 1 AND 128), revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision BETWEEN 1 AND 20000), name TEXT NOT NULL CHECK(typeof(name)='text' AND length(name) BETWEEN 1 AND 512), name_key TEXT NOT NULL CHECK(typeof(name_key)='text' AND length(name_key) BETWEEN 1 AND 2048), genres TEXT CHECK(genres IS NULL OR (json_valid(genres) AND json_array_length(genres) BETWEEN 1 AND 2)), group_digest TEXT NOT NULL CHECK(length(group_digest)=64 AND group_digest NOT GLOB '*[^0-9a-f]*'), listed INTEGER NOT NULL CHECK(typeof(listed)='integer' AND listed BETWEEN 1 AND 200), idempotency_digest TEXT NOT NULL UNIQUE CHECK(length(idempotency_digest)=64 AND idempotency_digest NOT GLOB '*[^0-9a-f]*'), request_digest TEXT NOT NULL CHECK(length(request_digest)=64 AND request_digest NOT GLOB '*[^0-9a-f]*'), created_at INTEGER NOT NULL CHECK(typeof(created_at)='integer' AND created_at>=0))"
V16_GENRE_ANSWER_APPLICATION_WORKS_SQL = "CREATE TABLE genre_answer_application_works (application_id TEXT NOT NULL REFERENCES genre_answer_applications(application_id), connection_name TEXT NOT NULL CHECK(typeof(connection_name)='text' AND length(connection_name) BETWEEN 1 AND 128), item_id TEXT NOT NULL CHECK(typeof(item_id)='text' AND length(item_id) BETWEEN 1 AND 512), position INTEGER NOT NULL CHECK(typeof(position)='integer' AND position BETWEEN 0 AND 199), review_case_id TEXT CHECK(review_case_id IS NULL OR (review_case_id GLOB 'review_case_[0-9a-f]*' AND length(review_case_id)=76)), outcome TEXT NOT NULL CHECK(outcome IN ('chosen','no_case','changed','no_permission','pinned','owner_answer','library_edit','preparing','no_other_genre','full')), decision_id TEXT UNIQUE CHECK(decision_id IS NULL OR (decision_id GLOB 'human_decision_[0-9a-f]*' AND length(decision_id)=79)), recorded_at INTEGER NOT NULL CHECK(typeof(recorded_at)='integer' AND recorded_at>=0), CHECK((outcome='chosen')=(decision_id IS NOT NULL)), CHECK(outcome<>'chosen' OR review_case_id IS NOT NULL), PRIMARY KEY(application_id,connection_name,item_id))"
V16_GENRE_ANSWER_APPLICATION_WORKS_ITEM_INDEX_SQL = "CREATE INDEX genre_answer_application_works_item ON genre_answer_application_works(connection_name,item_id)"
V16_GENRE_ANSWER_TRIGGERS = {
    f"{table}_no_{operation}": (
        f"CREATE TRIGGER {table}_no_{operation} BEFORE {operation.upper()} ON "
        f"{table} BEGIN SELECT RAISE(ABORT, 'genre answer applications are "
        "append-only'); END"
    )
    for table in ("genre_answer_applications", "genre_answer_application_works")
    for operation in ("update", "delete")
}


def _create_genre_answer_applications(connection: sqlite3.Connection) -> None:
    """Create the empty tables, their index and triggers; no row is written."""
    connection.execute(V16_GENRE_ANSWER_APPLICATIONS_SQL)
    connection.execute(V16_GENRE_ANSWER_APPLICATION_WORKS_SQL)
    connection.execute(V16_GENRE_ANSWER_APPLICATION_WORKS_ITEM_INDEX_SQL)
    for statement in V16_GENRE_ANSWER_TRIGGERS.values():
        connection.execute(statement)


# Each format's consent envelope inputs, frozen as that format's build had
# them: (envelope schema, sorted destination set). A run reads the earlier
# format's entry to know which consents were current before it, and which
# destinations this build adds.
_V1_CONSENT_ENVELOPE = (
    "field-effect-consent-envelope-v1",
    (
        "asin",
        "authors",
        "cover",
        "description",
        "explicit",
        "genres",
        "isbn",
        "language",
        "narrators",
        "publishedDate",
        "publishedYear",
        "publisher",
        "series",
        "subtitle",
        "tags",
        "title",
    ),
)
CONSENT_ENVELOPES: dict[int, tuple[str, tuple[str, ...]]] = {
    1: _V1_CONSENT_ENVELOPE,
    2: _V1_CONSENT_ENVELOPE,
    3: _V1_CONSENT_ENVELOPE,
    4: _V1_CONSENT_ENVELOPE,
    5: _V1_CONSENT_ENVELOPE,
    6: _V1_CONSENT_ENVELOPE,
    7: _V1_CONSENT_ENVELOPE,
    8: _V1_CONSENT_ENVELOPE,
    9: _V1_CONSENT_ENVELOPE,
    10: _V1_CONSENT_ENVELOPE,
    11: _V1_CONSENT_ENVELOPE,
    12: _V1_CONSENT_ENVELOPE,
    13: _V1_CONSENT_ENVELOPE,
    14: _V1_CONSENT_ENVELOPE,
    15: _V1_CONSENT_ENVELOPE,
    16: _V1_CONSENT_ENVELOPE,
}


# This build's chain, in order of `source`.
LEDGER_MIGRATIONS: tuple[LedgerMigration, ...] = (
    LedgerMigration(
        1,
        _migrate_reviewer_access_v7,
        replaced=(
            ("table", "reviewer_access", "reviewer_access", _V1_REVIEWER_ACCESS_SQL),
            (
                "table",
                "reviewer_access_secrets",
                "reviewer_access_secrets",
                _V1_REVIEWER_ACCESS_SECRETS_SQL,
            ),
        ),
        created=frozenset(
            {("table", "reviewer_access"), ("table", "reviewer_access_secrets")}
        ),
    ),
    LedgerMigration(
        2,
        _create_authored_description_questions,
        created=frozenset(
            {
                ("table", "owner_authored_description_questions"),
                *(
                    ("trigger", name)
                    for name in V3_AUTHORED_DESCRIPTION_QUESTION_TRIGGERS
                ),
            }
        ),
    ),
    LedgerMigration(
        3,
        _carry_outcomes_admit_covers,
        replaced=(
            ("table", "carry_outcomes", "carry_outcomes", _V3_CARRY_OUTCOMES_SQL),
            *(
                ("trigger", name, "carry_outcomes", sql)
                for name, sql in V4_CARRY_OUTCOME_TRIGGERS.items()
            ),
        ),
        created=frozenset(
            {
                ("table", "carry_outcomes"),
                *(("trigger", name) for name in V4_CARRY_OUTCOME_TRIGGERS),
            }
        ),
    ),
    LedgerMigration(
        4,
        _create_regeneration_set_aside,
        created=frozenset(
            {
                ("table", "regeneration_set_aside"),
                *(("trigger", name) for name in V5_REGENERATION_SET_ASIDE_TRIGGERS),
            }
        ),
    ),
    LedgerMigration(
        5,
        _create_field_effect_hold_steps,
        created=frozenset({("table", "field_effect_hold_steps")}),
    ),
    LedgerMigration(6, _consent_bases_admit_upgrades),
    LedgerMigration(
        7,
        _create_owner_library_edits,
        created=frozenset(
            {
                ("table", "owner_library_edits"),
                ("index", "owner_library_edits_key"),
                ("index", "field_effect_no_changes_key"),
                *(("trigger", name) for name in V8_OWNER_LIBRARY_EDIT_TRIGGERS),
            }
        ),
    ),
    LedgerMigration(
        8,
        _create_field_effect_consent_libraries,
        created=frozenset({("table", "field_effect_consent_libraries")}),
    ),
    LedgerMigration(9, _settings_default_polls_sooner),
    LedgerMigration(
        10,
        _task_requests_admit_daily_limits,
        replaced=(
            (
                "table",
                "reviewer_task_requests",
                "reviewer_task_requests",
                _V10_REVIEWER_TASK_REQUESTS_SQL,
            ),
        ),
        created=frozenset({("table", "reviewer_task_requests")}),
    ),
    LedgerMigration(11, _settings_admit_a_browser_address),
    LedgerMigration(
        12,
        _create_reviewer_spending,
        created=frozenset(
            {("table", "reviewer_open_charges"), ("table", "reviewer_spending")}
        ),
    ),
    LedgerMigration(
        13,
        _create_genre_list_changes,
        created=frozenset(
            {
                ("table", "genre_list_changes"),
                *(("trigger", name) for name in V14_GENRE_LIST_CHANGE_TRIGGERS),
            }
        ),
    ),
    LedgerMigration(
        14,
        _create_reviewer_spending_limit,
        created=frozenset({("table", "reviewer_spending_limit")}),
    ),
    LedgerMigration(
        15,
        _create_genre_answer_applications,
        created=frozenset(
            {
                ("table", "genre_answer_applications"),
                ("table", "genre_answer_application_works"),
                ("index", "genre_answer_application_works_item"),
                *(("trigger", name) for name in V16_GENRE_ANSWER_TRIGGERS),
            }
        ),
    ),
)


def steps_from(version: int, current: int) -> tuple[LedgerMigration, ...] | None:
    """The steps from `version` to `current` in order, or None when
    `version` is not earlier than `current` or the chain does not reach it."""
    if version >= current:
        return None
    by_source = {step.source: step for step in LEDGER_MIGRATIONS}
    steps = [by_source.get(source) for source in range(version, current)]
    if any(step is None for step in steps):
        return None
    return tuple(step for step in steps if step is not None)


def ledger_objects_at(
    version: int, current: int, build_objects: tuple[LedgerObject, ...]
) -> tuple[LedgerObject, ...]:
    """The ledger objects of format `version`, worked backwards from this
    build's: each step from the newest down takes away what it created and
    puts back what it replaced, in the replaced object's place."""
    if version == current:
        return build_objects
    steps = steps_from(version, current)
    if steps is None:
        raise MetadataReportError(_INCOMPATIBLE)
    objects = list(build_objects)
    for step in reversed(steps):
        replaced = {(value[0], value[1]): value for value in step.replaced}
        earlier: list[LedgerObject] = []
        for value in objects:
            key = (value[0], value[1])
            if key not in step.created:
                earlier.append(value)
            elif key in replaced:
                earlier.append(replaced.pop(key))
        objects = earlier + list(replaced.values())
    return tuple(objects)


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [
        _quoted(str(row[1]))
        for row in connection.execute(f"PRAGMA table_info({table})")
    ]


def _preserved(
    connection: sqlite3.Connection,
    columns: dict[str, list[str]],
    preserved: tuple[tuple[str, str], ...],
) -> list[list[tuple[object, ...]]]:
    return [
        connection.execute(
            f"SELECT {','.join(columns[table])} FROM {table} ORDER BY {order}"
        ).fetchall()
        for table, order in preserved
    ]


def _currentness(connection: sqlite3.Connection) -> list[dict[object, object]]:
    return [
        dict(connection.execute(f"SELECT {key},current FROM {table}").fetchall())
        for table, key in _AUTHORITY
    ]


def _tables(connection: sqlite3.Connection) -> list[str]:
    return [
        name
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT GLOB 'sqlite_*' ORDER BY name"
        )
    ]


def _write_history(connection: sqlite3.Connection) -> set[str]:
    """`field_effects` and every table whose foreign keys reach it."""
    tables = _tables(connection)
    parents = {
        table: {
            row[2]
            for row in connection.execute(f"PRAGMA foreign_key_list({_quoted(table)})")
        }
        for table in tables
    }
    found = {"field_effects"}
    while more := {table for table in tables if parents[table] & found} - found:
        found |= more
    return found


def _require_resettable(connection: sqlite3.Connection, step: LedgerMigration) -> None:
    """The step's reset names tables of its source format, each once, with
    the words the owner reads, none blank or over its length, and never
    one no reset may name."""
    named = set(step.resets)
    if (
        not step.resets
        or not step.reset_words
        or not all(
            type(word) is str
            and word.strip()
            and len(word) <= RESET_WORD_CHARACTERS_MAX
            for word in step.reset_words
        )
        or len(named) != len(step.resets)
        or not named <= set(_tables(connection))
        or named & (_NEVER_RESET | _write_history(connection))
    ):
        raise MetadataReportError(_INCOMPATIBLE)


def _kept_rows(connection: sqlite3.Connection) -> list[list[tuple[object, ...]]]:
    return [
        sorted(connection.execute(f"SELECT * FROM {table}").fetchall(), key=repr)
        for table in RESET_KEPT
    ]


def _reset(connection: sqlite3.Connection, tables: tuple[str, ...]) -> None:
    """Empty `tables` in the declared order. Their triggers are dropped
    first and created again from their stored SQL, which admission checked
    is this format's own, so a table that refuses a delete is emptied too."""
    triggers = connection.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name IN "
        f"({','.join('?' * len(tables))}) ORDER BY rowid",
        tables,
    ).fetchall()
    for name, _ in triggers:
        connection.execute(f"DROP TRIGGER {_quoted(name)}")
    for table in tables:
        connection.execute(f"DELETE FROM {_quoted(table)}")
    for _, sql in triggers:
        connection.execute(sql)


def _emptied(connection: sqlite3.Connection, tables: tuple[str, ...]) -> bool:
    """Each named table is empty or gone after its step."""
    present = set(_tables(connection))
    return all(
        connection.execute(f"SELECT 1 FROM {_quoted(table)} LIMIT 1").fetchone() is None
        for table in tables
        if table in present
    )


def migrate_ledger(connection: sqlite3.Connection, version: int, current: int) -> None:
    """Run each step from `version` to `current` in the caller's transaction,
    naming each step's target format in `ledger_meta` after it runs; refuse
    when the chain does not reach `version` or changed what it must keep.

    A step that resets empties its tables first; the kept tables' rows must
    be exactly as they were once it ran, and the chain's own checks skip
    only the tables some step empties."""
    if version == current:
        return
    steps = steps_from(version, current)
    if steps is None:
        raise MetadataReportError(_INCOMPATIBLE)
    # The page and the notice list every word the chain names.
    if sum(len(step.reset_words) for step in steps) > RESET_WORDS_MAX:
        raise MetadataReportError(_INCOMPATIBLE)
    # No reset names an authority table (`_NEVER_RESET`), so only the
    # preserved tables' check skips what some step resets.
    reset = {table for step in steps for table in step.resets}
    preserved = tuple(entry for entry in _PRESERVED if entry[0] not in reset)
    columns = {table: _columns(connection, table) for table, _ in preserved}
    kept = _preserved(connection, columns, preserved)
    authority = _currentness(connection)
    for step in steps:
        if connection.execute(
            "SELECT ledger_format_version FROM ledger_meta WHERE singleton=1"
        ).fetchone() != (step.source,):
            raise MetadataReportError(_INCOMPATIBLE)
        if step.resets or step.reset_words:
            _require_resettable(connection, step)
            unchanged = _kept_rows(connection)
            _reset(connection, step.resets)
        try:
            step.migrate(connection)
        except (sqlite3.Error, MetadataReportError):
            raise
        except Exception as error:
            # A step's own failure is the run's one value-free refusal, on
            # admission's dry run as in the transaction, never internal text.
            raise MetadataReportError(_INCOMPATIBLE) from error
        if step.resets and (
            not _emptied(connection, step.resets) or _kept_rows(connection) != unchanged
        ):
            raise MetadataReportError(_INCOMPATIBLE)
        connection.execute(
            "UPDATE ledger_meta SET ledger_format_version=? WHERE singleton=1",
            (step.source + 1,),
        )
    after = _currentness(connection)
    if _preserved(connection, columns, preserved) != kept or any(
        then.keys() != now.keys() or any(now[key] and not then[key] for key in now)
        for then, now in zip(authority, after, strict=True)
    ):
        raise MetadataReportError(_INCOMPATIBLE)


__all__ = [
    "CONSENT_ENVELOPES",
    "LEDGER_MIGRATIONS",
    "RESET_KEPT",
    "V2_REVIEWER_ACCESS_SECRETS_SQL",
    "V2_REVIEWER_ACCESS_SQL",
    "V3_AUTHORED_DESCRIPTION_QUESTIONS_SQL",
    "V3_AUTHORED_DESCRIPTION_QUESTION_TRIGGERS",
    "V4_CARRY_OUTCOMES_SQL",
    "V4_CARRY_OUTCOME_TRIGGERS",
    "V5_REGENERATION_SET_ASIDE_SQL",
    "V5_REGENERATION_SET_ASIDE_TRIGGERS",
    "V6_FIELD_EFFECT_HOLD_STEPS_SQL",
    "LedgerMigration",
    "LedgerObject",
    "ledger_objects_at",
    "migrate_ledger",
    "steps_from",
]
