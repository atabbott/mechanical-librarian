"""The shared SQLite schema: the exact DDL text and its open-time validation.

This module owns the exact submitted schema text and the total validation that
runs whenever a database is opened. Filesystem authority is a separate concern
and lives in `binding.py`.

`sqlite_master` stores submitted DDL text verbatim, so no statement below may be
reflowed and none may be reordered: either silently changes the persisted
schema, and `_validate_schema` sorts before comparing, so it will not catch a
reordering. `ruff format` cannot reflow them because they are string literals
and it never rewrites string contents; `E501` is unenforced across the whole
backend rather than waived for this module, for the reasons `pyproject.toml`
records beside it.

Aggregate modules import from this module; this module imports from no aggregate
module, so the spine stays acyclic.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

from mechanical_librarian.adapters.persistence.activity_documents import (
    ActivityDocuments,
)
from mechanical_librarian.adapters.persistence.binding import (
    _validate_connection_binding,
)
from mechanical_librarian.adapters.persistence.cover_consideration_documents import (
    expand_cover_consideration,
)
from mechanical_librarian.adapters.persistence.cover_taste import (
    validate_cover_taste_versions,
)
from mechanical_librarian.adapters.persistence.cover_taste_judge import (
    validate_cover_taste_verdicts,
)
from mechanical_librarian.adapters.persistence.description_advice import (
    validate_description_history,
)
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    _validate_field_effect_state,
)
from mechanical_librarian.adapters.persistence.genre_answers import (
    GENRE_ANSWER_APPLICATION_WORKS_ITEM_INDEX_SQL,
    GENRE_ANSWER_APPLICATION_WORKS_SQL,
    GENRE_ANSWER_APPLICATIONS_SQL,
    GENRE_ANSWER_TRIGGERS,
)
from mechanical_librarian.adapters.persistence.genre_lists import (
    GENRE_LIST_CHANGE_TRIGGERS,
    GENRE_LIST_CHANGES_SQL,
    PROPOSAL_SET_GENRE_LISTS_SQL,
    REPORT_GENRE_NAMES_DIGEST_INDEX_SQL,
    REPORT_GENRE_NAMES_SQL,
    report_genre_name_values_sql,
)
from mechanical_librarian.adapters.persistence.ledger_migrations import steps_from
from mechanical_librarian.adapters.persistence.level_sql import (
    _reconciled_level_sql,
    _unchecked_effect_case_sql,
)
from mechanical_librarian.adapters.persistence.library_edits import (
    FIELD_EFFECT_NO_CHANGES_KEY_INDEX_SQL,
    OWNER_LIBRARY_EDIT_TRIGGERS,
    OWNER_LIBRARY_EDITS_KEY_INDEX_SQL,
    OWNER_LIBRARY_EDITS_SQL,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    OWNER_ANSWER_ORDINAL_SQL,
    OWNER_FIELD_ANSWERS_SQL,
    OWNER_FIELD_EVENT_TRIGGERS,
    OWNER_FIELD_EVENTS_KEY_INDEX_SQL,
    OWNER_FIELD_EVENTS_REQUEST_INDEX_SQL,
    OWNER_FIELD_EVENTS_SQL,
    SETUP_OWNER_ANSWER_ORDINAL_ROW,
    case_record_sql,
    validate_owner_field_answers,
)
from mechanical_librarian.adapters.persistence.owner_settings import (
    _validate_owner_settings_content,
)
from mechanical_librarian.adapters.persistence.preparation_presentation import (
    validate_preparation_presentation,
)

# C4' question check (#2040).
from mechanical_librarian.adapters.persistence.question_check import (
    CARRY_OUTCOME_TRIGGERS,
    CARRY_OUTCOMES_SQL,
    validate_carry_outcomes,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _ATTENTION_FACT_SOURCE_SQL,
    _AUTOMATIC_EFFECT_HELD_SQL,
    _CURRENT_LIBRARY_FROM_SQL,
    _CURRENT_REVIEW_FROM_SQL,
    _OWNER_SELECTION_COPIES,
    _OWNER_SELECTION_COPY_JOIN_SQL,
    _PLAN_OWNER_SQL,
    _PLAN_REPORT_JOIN_SQL,
    _REPORT_AUTHORS_VALUE_SQL,
    _REPORT_KEPT_VALUE_SQL,
    _REPORT_TITLE_VALUE_SQL,
    _STOPPED_WRITE_BLOCKED_SQL,
    _description_field_automatic_sql,
)
from mechanical_librarian.application.cover_consideration import (
    cover_consideration_currentness_document,
)
from mechanical_librarian.application.metadata_report import (
    DerivedIndexUpdateRequired,
    DerivedRegenerationRequired,
    LedgerAltered,
    LedgerFromNewerBuild,
    LedgerMigrationRequired,
    LedgerRebuildRequired,
    MetadataReportError,
)
from mechanical_librarian.domain.audio_health import (
    AudioHealthKind,
    document_audio_health,
)
from mechanical_librarian.domain.automatic_decision import (
    AUTOMATIC_POSTURE,
    AutomaticDecisionError,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    SCHEMA_VERSION as COVER_AUTOMATIC_DECISION_SCHEMA,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    CoverAutomaticDecision,
)
from mechanical_librarian.domain.cover_taste import (
    COVER_TASTE_PROFILE_SCHEMA,
    COVER_TASTE_VERDICT_SCHEMA,
)
from mechanical_librarian.domain.genre_list import (
    GenreList,
    genre_name_digest,
    genre_name_key,
    report_genre_names,
)
from mechanical_librarian.domain.human_decision import (
    AUTOMATIC_COVER_SELECTION_AUTHORITY_SCHEMA,
    COVER_SELECTION_AUTHORITY_SCHEMA,
    HUMAN_DECISION_EVENT_KINDS,
    HumanDecision,
    HumanDecisionError,
    field_fingerprint,
    keeps_unread_cover,
    manual_cover_eligible,
    owner_cover_selection_kind,
    validate_cover_confirmation,
)
from mechanical_librarian.domain.kindle_inspection import (
    EBOOK_ENCRYPTED,
    KindleEncryption,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyError,
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
)
from mechanical_librarian.domain.metadata_report import (
    COVER_ONLY_AUDIOBOOK_AUTHORITIES,
    REPORT_SCHEMA,
    MetadataReport,
    ReportValueError,
    TargetFacts,
    creator_name_key,
)
from mechanical_librarian.domain.name_variants import name_form_digest
from mechanical_librarian.domain.offer_without_asking import OFFER_RULES, offer_rule
from mechanical_librarian.domain.owner_settings import OwnerSettingsError
from mechanical_librarian.domain.proposal_set import (
    MEDIA_KINDS,
    POLICY_VERSION,
    ProposalSet,
    evaluate_report,
)
from mechanical_librarian.domain.review_case import LEVEL_OFFER_SCHEMA, ReviewCase
from mechanical_librarian.domain.reviewer_access import REVIEWER_ACCESS_SCHEMA
from mechanical_librarian.domain.search_fold import search_fold
from mechanical_librarian.domain.shadow_decision import (
    DECISION_POLICY_SHA256,
    DECISION_POLICY_VERSION,
)
from mechanical_librarian.domain.shadow_outcome import SHADOW_OUTCOME_SCHEMA
from mechanical_librarian.domain.value_flags import (
    VALUE_FLAG_RULES,
    VALUE_FLAG_RULES_VERSION,
    report_source_titles,
    value_flags,
)

if sys.platform.startswith("linux"):
    import fcntl
else:
    fcntl = None

if TYPE_CHECKING:
    pass


_REPORTS_SQL = (
    "CREATE TABLE metadata_reports ("
    "report_id TEXT PRIMARY KEY NOT NULL CHECK (report_id GLOB 'report_[0-9a-f]*' AND length(report_id) = 71), "
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, "
    "file_identity TEXT NOT NULL CHECK (length(file_identity) = 64 AND file_identity NOT GLOB '*[^0-9a-f]*'), "
    "content_digest TEXT NOT NULL CHECK (length(content_digest) = 64 AND content_digest NOT GLOB '*[^0-9a-f]*'), "
    f"schema_version TEXT NOT NULL CHECK (schema_version = '{REPORT_SCHEMA}'), "
    "document_digest TEXT NOT NULL CHECK (length(document_digest) = 64 AND document_digest NOT GLOB '*[^0-9a-f]*'), "
    "document TEXT NOT NULL CHECK (typeof(document) = 'text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 2097152), "
    "UNIQUE (connection_name, library_name, item_id, file_identity, document_digest))"
)
# #1199: what the Library, Attention, search and count statements read from a
# report, derived once at insert instead of on every request. `title_key` is
# both the search value and the order key; `format` keeps the raw value the
# attention predicates compare. Authors are one row per distinct folded value,
# because a pattern may contain any separator and must never match across two.
_REPORT_BROWSE_FACTS_SQL = (
    "CREATE TABLE metadata_report_browse_facts ("
    "report_id TEXT PRIMARY KEY NOT NULL REFERENCES metadata_reports(report_id), "
    "title_key TEXT NOT NULL, format TEXT, format_key TEXT NOT NULL, "
    "provider_limited INTEGER NOT NULL CHECK(provider_limited IN (0,1)), "
    "provider_match_state TEXT NOT NULL CHECK(provider_match_state IN "
    "('matched','refused','unavailable','adapter_fault','no_match'))) WITHOUT ROWID"
)
_REPORT_BROWSE_AUTHORS_SQL = (
    "CREATE TABLE metadata_report_browse_authors ("
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "author_key TEXT NOT NULL, PRIMARY KEY(report_id,author_key)) WITHOUT ROWID"
)
# #1334: each rule a report's current values meet, one row per destination and
# rule, derived at insert by `value_flags` so the Looks wrong lens filters and
# counts in SQL. Only a contributor list carries a credit label.
_REPORT_VALUE_FLAGS_SQL = (
    "CREATE TABLE metadata_report_value_flags ("
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "destination TEXT NOT NULL CHECK(destination IN ('title','authors','narrators')), "
    "rule TEXT NOT NULL CHECK(rule IN ("
    + ",".join(f"'{rule}'" for rule in VALUE_FLAG_RULES)
    + ")), CHECK((rule='credit_label')=(destination<>'title')), "
    "PRIMARY KEY(report_id,destination,rule)) WITHOUT ROWID"
)
# #1522: each distinct author and narrator form a report's target holds as a
# value, with its listing key (`creator_name_key`) and its opaque token, so
# the Names view groups forms in SQL without reading a document.
_REPORT_NAME_FORMS_SQL = (
    "CREATE TABLE metadata_report_name_forms ("
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "destination TEXT NOT NULL CHECK(destination IN ('authors','narrators')), "
    "form TEXT NOT NULL, form_key TEXT NOT NULL, "
    "form_digest TEXT NOT NULL CHECK(length(form_digest)=64 AND form_digest NOT GLOB '*[^0-9a-f]*'), "
    "PRIMARY KEY(report_id,destination,form)) WITHOUT ROWID"
)
# #1343: each kind of media-health observation an audiobook's report supports,
# one row per kind, derived at insert by `document_audio_health`, so File
# health counts and filters in SQL; and `ebook_encrypted` for an AZW3 or MOBI
# whose header declares encryption (#2845). Reports never state
# `media_unreadable`; the CHECK holds the domain's whole vocabulary.
_REPORT_MEDIA_HEALTH_SQL = (
    "CREATE TABLE metadata_report_media_health ("
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "kind TEXT NOT NULL CHECK(kind IN ("
    + ",".join(f"'{kind}'" for kind in (*AudioHealthKind, EBOOK_ENCRYPTED))
    + ")), PRIMARY KEY(report_id,kind)) WITHOUT ROWID"
)


# The lane statuses that leave a lookup without usable evidence for a reason a
# later attempt can change: what `provider_limited` flags, and what an
# unmatched work's `unavailable` state is.
_LIMITING_PROVIDER_STATUSES_SQL = (
    "'authentication','authorization','rate_limited','unavailable',"
    "'incomplete','malformed','oversized','candidate_limit_exceeded',"
    "'query_limit_exceeded'"
)


def _cover_only_provider_sql(document: str) -> str:
    """The provider that `provider_supplies_field_evidence` refuses, in SQL.

    A cover-only authority on an audio report is asked for a cover alone
    (#1779), so its lanes neither limit nor match the audiobook. The
    authorities come from the same domain constant as the predicate.
    """
    return (
        "(json_extract(" + document + ",'$.audio') IS NOT NULL AND COALESCE("
        "json_extract(provider.value,'$.authority') IN ("
        + ",".join(f"'{value}'" for value in sorted(COVER_ONLY_AUDIOBOOK_AUTHORITIES))
        + "),0))"
    )


def _provider_lanes_sql(document: str) -> tuple[str, str]:
    # Provider lanes are current evidence, not a second workflow state.
    # Aggregate-only observations have no lanes, so the LEFT JOIN falls back to
    # their own status.
    lanes = (
        "FROM json_each(" + document + ",'$.providers') provider "
        "LEFT JOIN json_each(provider.value,'$.lanes') lane ON 1 WHERE NOT "
        + _cover_only_provider_sql(document)
        + " AND "
    )
    status = "COALESCE(json_extract(lane.value,'$.status'),json_extract(provider.value,'$.status'))"
    return lanes, status


# A lane the adapter itself failed: its own diagnostics, or an aggregate-only
# observation's, name an adapter fault (#1498). No later attempt changes it,
# so it never limits a lookup.
_LANE_ADAPTER_FAULT_SQL = (
    "EXISTS(SELECT 1 FROM json_each(COALESCE(lane.value,provider.value),"
    "'$.diagnostics') diagnostic WHERE "
    "json_extract(diagnostic.value,'$.category')='adapter_fault')"
)


def _provider_limited_sql(document: str) -> str:
    lanes, status = _provider_lanes_sql(document)
    return (
        "EXISTS(SELECT 1 "
        + lanes
        + status
        + " IN ("
        + _LIMITING_PROVIDER_STATUSES_SQL
        + ") AND NOT "
        + _LANE_ADAPTER_FAULT_SQL
        + ")"
    )


def _report_provider_match_state_sql(document: str) -> str:
    """#1407: whether any provider returned candidates, and if none did, why.

    The owner's precedence: a lane whose candidates work-identity admission
    refused, then a lookup a later attempt can change, then a lane the adapter
    itself failed (#1498), then no match. `empty_or_refused` cannot say which,
    so it is no match.
    """
    lanes, status = _provider_lanes_sql(document)
    return (
        "CASE WHEN EXISTS(SELECT 1 "
        + lanes
        + status
        + "='candidates') THEN 'matched' WHEN EXISTS(SELECT 1 "
        + lanes
        + "json_extract(lane.value,'$.status')='no_match' AND "
        "(json_extract(lane.value,'$.dispatch.outcome')='refused' OR EXISTS("
        "SELECT 1 FROM json_each(lane.value,'$.diagnostics') diagnostic WHERE "
        "json_extract(diagnostic.value,'$.category')='work_identity_refused'))) "
        "THEN 'refused' WHEN "
        + _provider_limited_sql(document)
        + " THEN 'unavailable' WHEN EXISTS(SELECT 1 "
        + lanes
        + _LANE_ADAPTER_FAULT_SQL
        + ") THEN 'adapter_fault' ELSE 'no_match' END"
    )


def _report_browse_fact_values_sql(document: str) -> str:
    return (
        "ml_casefold(COALESCE(json_extract("
        + document
        + ",'$.target.fields[0].value'),'')),json_extract("
        + document
        + ",'$.file.format'),ml_casefold(COALESCE(json_extract("
        + document
        + ",'$.file.format'),'')),CASE WHEN "
        + _provider_limited_sql(document)
        + " THEN 1 ELSE 0 END,"
        + _report_provider_match_state_sql(document)
    )


def _report_browse_author_values_sql(source: str, document: str) -> str:
    return (
        "ml_casefold(COALESCE(author.value,'')) FROM "
        + source
        + "json_each("
        + document
        + ",'$.target.fields') author_field,"
        "json_each(author_field.value,'$.value') author "
        "WHERE json_extract(author_field.value,'$.destination')='authors'"
    )


def _report_value_flag_values_sql(source: str, document: str) -> str:
    """A report's flags, from its target and its candidates' title claims.

    The SQL function receives the report's own target and provider list and
    reads both through `value_flags` and `report_source_titles`, the same
    domain rules the Library row applies (#1334).
    """
    return (
        "json_extract(flag.value,'$[0]'),json_extract(flag.value,'$[1]') FROM "
        + source
        + "json_each(ml_value_flags(json_extract("
        + document
        + ",'$.target'),json_extract("
        + document
        + ",'$.providers'))) flag"
    )


def _report_name_form_values_sql(source: str, document: str) -> str:
    """A report's author and narrator forms held as a value, with their key
    and token from the same domain functions the Names view reads (#1522)."""
    return (
        "json_extract(field.value,'$.destination'),form.value,"
        "ml_name_form_key(form.value),ml_name_form_digest(form.value) FROM "
        + source
        + "json_each("
        + document
        + ",'$.target.fields') field,json_each(field.value,'$.value') form "
        "WHERE json_extract(field.value,'$.destination') IN ('authors','narrators') "
        "AND json_extract(field.value,'$.state')='value'"
    )


def _report_media_health_values_sql(source: str, document: str) -> str:
    """A report's media-health kinds (#1343, #2845). An ebook's document is not
    passed: only its header's encryption can state a kind."""
    return (
        "health.value FROM "
        + source
        + "json_each(ml_media_health(CASE WHEN json_extract("
        + document
        + ",'$.audio') IS NOT NULL THEN "
        + document
        + " END,json_extract("
        + document
        + ",'$.local.kindle.facts.encryption'))) health"
    )


_REPORT_BROWSE_FACTS_INSERT_SQL = (
    "CREATE TRIGGER metadata_reports_project_browse_facts AFTER INSERT ON metadata_reports "
    "BEGIN INSERT INTO metadata_report_browse_facts("
    "report_id,title_key,format,format_key,provider_limited,provider_match_state) "
    "SELECT NEW.report_id,"
    + _report_browse_fact_values_sql("NEW.document")
    + "; INSERT INTO metadata_report_browse_authors(report_id,author_key) "
    "SELECT DISTINCT NEW.report_id,"
    + _report_browse_author_values_sql("", "NEW.document")
    + "; INSERT INTO metadata_report_value_flags(report_id,destination,rule) "
    "SELECT NEW.report_id,"
    + _report_value_flag_values_sql("", "NEW.document")
    + "; INSERT INTO metadata_report_name_forms(report_id,destination,form,"
    "form_key,form_digest) SELECT DISTINCT NEW.report_id,"
    + _report_name_form_values_sql("", "NEW.document")
    + "; INSERT INTO metadata_report_media_health(report_id,kind) "
    "SELECT NEW.report_id,"
    + _report_media_health_values_sql("", "NEW.document")
    + "; INSERT INTO metadata_report_genre_names(report_id,origin,name,name_key,"
    "name_digest) SELECT NEW.report_id,"
    + report_genre_name_values_sql("", "NEW.document")
    + "; END"
)


# The fold applies `search_fold`, then collapses each run of whitespace to one
# space and trims the ends, as a typed search does (#2238); both read the
# interpreter's Unicode database, so the facts are bound to the version they
# were folded under. Open refuses any other version: a clean rebuild
# re-derives them (#1199). The value flags are bound the same way to the rule
# list they were derived by (#1334). The name form keys read the same Unicode
# database, so the same version binds them (#1522), as it binds the genre name
# keys (#1347).
_BROWSE_FACT_IDENTITY_SQL = (
    "CREATE TABLE browse_fact_identity (singleton INTEGER PRIMARY KEY NOT NULL "
    "CHECK(singleton=1), unicode_version TEXT NOT NULL "
    "CHECK(length(unicode_version) BETWEEN 1 AND 32), value_flag_rules TEXT NOT NULL "
    "CHECK(length(value_flag_rules) BETWEEN 1 AND 64))"
)


def _review_casefold(value: object) -> str:
    if type(value) is not str:
        raise ValueError("review search value is invalid")
    # Folding can drop a letter between two spaces, so spaces are joined last.
    return " ".join(search_fold(value).split())


def _review_value_flags(target: object, providers: object) -> str:
    """A report's value flags as a JSON list of [destination, rule] pairs."""
    if type(target) is not str or type(providers) is not str:
        raise ValueError("review value flag input is invalid")
    fields = TargetFacts.from_data(json.loads(target)).fields
    return json.dumps(
        [
            list(flag)
            for flag in value_flags(fields, report_source_titles(json.loads(providers)))
        ]
    )


def _review_media_health(document: object, encryption: object) -> str:
    """A report's distinct media-health kinds as a sorted JSON list.
    `document` is an audiobook's report, null for an ebook; `encryption` is
    what a Kindle header declares, null for any other file."""
    if (document is not None and type(document) is not str) or encryption not in (
        None,
        *KindleEncryption,
    ):
        raise ValueError("review media health input is invalid")
    kinds = (
        set()
        if document is None
        else {value.kind.value for value in document_audio_health(document)}
    )
    if encryption == KindleEncryption.DECLARED:
        kinds.add(EBOOK_ENCRYPTED)
    return json.dumps(sorted(kinds))


def _name_form_key(form: object) -> str:
    if type(form) is not str:
        raise ValueError("name form is invalid")
    return creator_name_key(form)


def _name_form_digest(form: object) -> str:
    if type(form) is not str:
        raise ValueError("name form is invalid")
    return name_form_digest(form)


def _report_genre_names(fields: object, providers: object, claims: object) -> str:
    """A report's held and offered genre names as a JSON list of pairs."""
    texts: list[str | None] = []
    for value in (fields, providers, claims):
        if value is not None and not isinstance(value, str):
            raise ValueError("review genre name input is invalid")
        texts.append(value)
    return json.dumps(
        [
            list(pair)
            for pair in report_genre_names(
                *(None if text is None else json.loads(text) for text in texts)
            )
        ]
    )


def _genre_name_key(name: object) -> str:
    if type(name) is not str:
        raise ValueError("genre name is invalid")
    return genre_name_key(name)


def _genre_name_digest(name: object) -> str:
    if type(name) is not str:
        raise ValueError("genre name is invalid")
    return genre_name_digest(genre_name_key(name))


def _pin_fingerprint(destination: object, field: object) -> str | None:
    """`field_fingerprint` of one case's target field as stored JSON, or of
    none: what a pin on the field is compared with when it is read (S15)."""
    if type(destination) is not str or (field is not None and type(field) is not str):
        raise ValueError("pin fingerprint input is invalid")
    value = None if field is None else json.loads(field)
    return field_fingerprint(destination, value if type(value) is dict else None)


def _offer_rule(
    result: object,
    alternatives: object,
    media_kind: object,
    asking: object,
    split_asking: object,
    title: object,
) -> str | None:
    """`offer_rule` over one case result as the field facts state it (#2252).

    The facts pass the current title for a subtitle alone, the one rule that
    reads it. They read no report or proposal document, so open-time
    validation parses nothing for them (#1231).
    """
    if (
        type(result) is not str
        or type(alternatives) is not str
        or media_kind not in MEDIA_KINDS
        or any(
            type(flag) is not int or flag not in (0, 1)
            for flag in (asking, split_asking)
        )
        or (title is not None and type(title) is not str)
    ):
        raise ValueError("offer rule input is invalid")
    data = json.loads(result)
    offered = json.loads(alternatives)
    if type(data) is not dict or type(offered) is not list:
        raise ValueError("offer rule input is invalid")
    return offer_rule(
        data,
        offered,
        media_kind=media_kind,
        asking=asking == 1,
        split_asking=split_asking == 1,
        current_title=title,
    )


def _register_casefold(connection: sqlite3.Connection) -> None:
    """Give a connection the deterministic functions its facts were derived by.

    Every connection that inserts a report fires the browse-fact trigger, and
    every connection that validates facts recomputes them, through the fold
    and the value flags (#1334), the name form key and token (#1522) and the
    media-health kinds (#1343). Every connection that writes an input of the
    attention facts reads a pin's fingerprint (ADR-0108), and every one that
    derives a case's field facts reads its offer rule (#2252). One that lacks
    them fails with `no such function` and writes or accepts nothing.
    """
    connection.create_function("ml_casefold", 1, _review_casefold, deterministic=True)
    connection.create_function(
        "ml_value_flags", 2, _review_value_flags, deterministic=True
    )
    connection.create_function(
        "ml_media_health", 2, _review_media_health, deterministic=True
    )
    connection.create_function(
        "ml_name_form_key", 1, _name_form_key, deterministic=True
    )
    connection.create_function(
        "ml_name_form_digest", 1, _name_form_digest, deterministic=True
    )
    connection.create_function(
        "ml_report_genre_names", 3, _report_genre_names, deterministic=True
    )
    connection.create_function(
        "ml_genre_name_key", 1, _genre_name_key, deterministic=True
    )
    connection.create_function(
        "ml_genre_name_digest", 1, _genre_name_digest, deterministic=True
    )
    connection.create_function(
        "ml_pin_fingerprint", 2, _pin_fingerprint, deterministic=True
    )
    connection.create_function("ml_offer_rule", 6, _offer_rule, deterministic=True)


_CURRENT_SQL = (
    "CREATE TABLE current_metadata_reports ("
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, file_identity TEXT NOT NULL, "
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "PRIMARY KEY (connection_name, library_name, item_id, file_identity))"
)
_CURRENT_LINEAGE_SQL = (
    "CREATE TABLE current_metadata_report_lineages ("
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, "
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "PRIMARY KEY (connection_name, library_name, item_id))"
)
_COVER_REFERENCES_SQL = (
    "CREATE TABLE metadata_report_cover_references ("
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "source_id TEXT NOT NULL, artifact_id TEXT, preview_digest TEXT, preview_variant TEXT, "
    "PRIMARY KEY (report_id, source_id), "
    "CHECK ((artifact_id IS NULL AND preview_digest IS NULL AND preview_variant IS NULL) OR "
    "(length(artifact_id) = 70 AND artifact_id GLOB 'cover_[0-9a-f]*' "
    "AND length(preview_digest) = 64 AND preview_digest NOT GLOB '*[^0-9a-f]*' AND preview_variant = 'preview-320x480-rgba-png-v1')))"
)
_COVER_ARTIFACT_INDEX_SQL = (
    "CREATE INDEX metadata_report_cover_references_artifact_id "
    "ON metadata_report_cover_references(artifact_id) WHERE artifact_id IS NOT NULL"
)
_COVER_PREVIEW_INDEX_SQL = (
    "CREATE INDEX metadata_report_cover_references_preview_digest "
    "ON metadata_report_cover_references(preview_digest) WHERE preview_digest IS NOT NULL"
)
_PROPOSAL_SETS_SQL = (
    "CREATE TABLE proposal_sets ("
    "proposal_set_id TEXT PRIMARY KEY NOT NULL CHECK (proposal_set_id GLOB 'proposal_set_[0-9a-f]*' AND length(proposal_set_id) = 77), "
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "policy_version TEXT NOT NULL CHECK (policy_version = '" + POLICY_VERSION + "'), "
    "document TEXT NOT NULL CHECK (typeof(document) = 'text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 2097152))"
)
# #1199: the policy-ask attention clause joins each candidate's proposal to its
# library's resolved policy; reading that id here spares a proposal document
# parse per candidate. A missing id stays NULL and joins nothing, as before.
_PROPOSAL_BROWSE_FACTS_SQL = (
    "CREATE TABLE proposal_set_browse_facts ("
    "proposal_set_id TEXT PRIMARY KEY NOT NULL REFERENCES proposal_sets(proposal_set_id), "
    "resolved_policy_id TEXT) WITHOUT ROWID"
)


def _proposal_browse_fact_value_sql(document: str) -> str:
    return "json_extract(" + document + ",'$.resolved_policy_id')"


_PROPOSAL_BROWSE_FACTS_INSERT_SQL = (
    "CREATE TRIGGER proposal_sets_project_browse_facts AFTER INSERT ON proposal_sets "
    "BEGIN INSERT INTO proposal_set_browse_facts(proposal_set_id,resolved_policy_id) "
    "VALUES(NEW.proposal_set_id,"
    + _proposal_browse_fact_value_sql("NEW.document")
    + "); END"
)
_METADATA_POLICY_DRAFTS_SQL = (
    "CREATE TABLE metadata_policy_drafts ("
    "policy_id TEXT PRIMARY KEY NOT NULL CHECK (policy_id GLOB 'policy_[0-9a-f]*' AND length(policy_id)=71), "
    "document TEXT NOT NULL CHECK (typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 16384))"
)
_METADATA_POLICY_DRAFT_NO_UPDATE_SQL = (
    "CREATE TRIGGER metadata_policy_drafts_no_update BEFORE UPDATE ON metadata_policy_drafts "
    "BEGIN SELECT RAISE(ABORT,'immutable metadata policy draft'); END"
)
_METADATA_POLICY_DRAFT_NO_DELETE_SQL = (
    "CREATE TRIGGER metadata_policy_drafts_no_delete BEFORE DELETE ON metadata_policy_drafts "
    "BEGIN SELECT RAISE(ABORT,'immutable metadata policy draft'); END"
)
_METADATA_POLICY_STATE_SQL = (
    "CREATE TABLE metadata_policy_state ("
    "singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1), "
    "active_policy_id TEXT NOT NULL REFERENCES metadata_policy_drafts(policy_id), "
    "generation INTEGER NOT NULL CHECK(generation>=1), activated_at INTEGER NOT NULL CHECK(activated_at>=0), "
    "posture TEXT NOT NULL CHECK(posture IN ('review','preview','automatic')))"
)
_METADATA_POLICY_RESOLUTIONS_SQL = (
    "CREATE TABLE metadata_policy_resolutions ("
    "generation INTEGER NOT NULL, library_name TEXT NOT NULL, "
    "resolved_policy_id TEXT NOT NULL CHECK(resolved_policy_id GLOB 'resolved_policy_[0-9a-f]*' AND length(resolved_policy_id)=80), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 16384), "
    "PRIMARY KEY(generation,library_name))"
)
# Browse probes a proposal's resolution by library and resolved id per field;
# the primary key leads with generation, so history made that a scan (#1202).
# The resolved id leads because field facts look a policy up by that id alone
# (#1310); every other probe fixes both columns.
_METADATA_POLICY_RESOLUTIONS_RESOLVED_INDEX_SQL = (
    "CREATE INDEX metadata_policy_resolutions_resolved "
    "ON metadata_policy_resolutions(resolved_policy_id,library_name,generation)"
)
_METADATA_POLICY_TRANSITIONS_SQL = (
    "CREATE TABLE metadata_policy_transitions ("
    "transition_id TEXT PRIMARY KEY NOT NULL CHECK(transition_id GLOB 'policy_transition_[0-9a-f]*' AND length(transition_id)=82), "
    "from_policy_id TEXT NOT NULL REFERENCES metadata_policy_drafts(policy_id), "
    "to_policy_id TEXT NOT NULL REFERENCES metadata_policy_drafts(policy_id), "
    "generation INTEGER NOT NULL UNIQUE CHECK(generation>=1), "
    "state TEXT NOT NULL CHECK(state IN ('processing','completed','completed_with_failures')), "
    "total INTEGER NOT NULL CHECK(total>=0), acknowledged INTEGER NOT NULL DEFAULT 0 CHECK(acknowledged IN (0,1)), "
    "created_at INTEGER NOT NULL CHECK(created_at>=0), updated_at INTEGER NOT NULL CHECK(updated_at>=created_at), "
    "completed INTEGER NOT NULL DEFAULT 0 CHECK(completed>=0), failed INTEGER NOT NULL DEFAULT 0 CHECK(failed>=0), "
    "CHECK(completed+failed<=total))"
)
_METADATA_POLICY_TRANSITION_ITEMS_SQL = (
    "CREATE TABLE metadata_policy_transition_items ("
    "transition_id TEXT NOT NULL REFERENCES metadata_policy_transitions(transition_id), "
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, "
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "work_id TEXT REFERENCES review_preparation_work(work_id), "
    "state TEXT NOT NULL CHECK(state IN ('pending','complete','failed')), "
    "failure_code TEXT CHECK(failure_code IS NULL OR failure_code IN ('pipeline_unavailable','stale','failed')), "
    "updated_at INTEGER NOT NULL CHECK(updated_at>=0), "
    "PRIMARY KEY(transition_id,connection_name,library_name,item_id))"
)
_REVIEW_CASES_SQL = (
    "CREATE TABLE review_cases ("
    "review_case_id TEXT PRIMARY KEY NOT NULL CHECK (review_case_id GLOB 'review_case_[0-9a-f]*' AND length(review_case_id)=76), "
    "proposal_set_id TEXT NOT NULL REFERENCES proposal_sets(proposal_set_id), report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "document TEXT NOT NULL CHECK (typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 2097152))"
)
# Library, Attention, their counts and progress join each current package to
# its case for the proposal and report ids alone; the primary key's autoindex
# would read each wide case row for them (#2116). `review_sql` names it with
# INDEXED BY, because the planner keeps the autoindex otherwise.
_REVIEW_CASES_LISTING_INDEX_SQL = (
    "CREATE INDEX review_cases_listing "
    "ON review_cases(review_case_id,proposal_set_id,report_id)"
)
_REVIEW_CASE_FIELD_FACTS_SQL = (
    "CREATE TABLE review_case_field_facts ("
    "review_case_id TEXT NOT NULL REFERENCES review_cases(review_case_id), "
    "destination TEXT NOT NULL, unresolved_choice INTEGER NOT NULL "
    "CHECK(unresolved_choice IN (0,1)), "
    "manual_bibliographic_attention INTEGER NOT NULL "
    "CHECK(manual_bibliographic_attention IN (0,1)), "
    "has_owner_decision_actions INTEGER NOT NULL "
    "CHECK(has_owner_decision_actions IN (0,1)), "
    "offer_rule TEXT CHECK(offer_rule IS NULL OR offer_rule IN ("
    + ",".join(f"'{rule}'" for rule in OFFER_RULES)
    + ")), "
    "PRIMARY KEY(review_case_id,destination)) WITHOUT ROWID"
)
_REVIEW_CASE_FIELD_FACT_COLUMNS = (
    "review_case_id,destination,unresolved_choice,manual_bibliographic_attention,"
    "has_owner_decision_actions,offer_rule"
)


def _policy_settles_choice_sql(proposal_set: str) -> str:
    """Whether the resolved policy's options settle an undecided choice (#1310).

    The policy is the one the proposal set was evaluated under. A populated
    description or genre list that passes the floor (the proposal's
    `populated_value_meets_floor`) is kept when its option only fills an empty
    field, and tags are never asked about while their option is `off`. Such a
    choice is not queued; a populated value stays the owner's to choose.
    """
    return (
        "EXISTS (SELECT 1 FROM proposal_set_browse_facts settling_proposal "
        "JOIN metadata_policy_resolutions settling_policy "
        "ON settling_policy.resolved_policy_id=settling_proposal.resolved_policy_id "
        "WHERE settling_proposal.proposal_set_id=" + proposal_set + " AND ("
        "(json_extract(result.value,'$.destination')='tags' "
        "AND json_extract(settling_policy.document,'$.options.tags')='off') OR "
        "(EXISTS (SELECT 1 FROM json_each(result.value,'$.reasons') reason "
        "WHERE reason.value='populated_value_meets_floor') AND ("
        "(json_extract(result.value,'$.destination')='genres' "
        "AND json_extract(settling_policy.document,'$.options.genres')='fill_empty') OR "
        "(json_extract(result.value,'$.destination')='description' "
        "AND json_extract(settling_policy.document,'$.options.description_fill') "
        "IN ('safe_plain_text','google_visible_text'))))))"
    )


# One alternative only one source states, with nothing to corroborate it: the
# choice stays the owner's but is not queued, because residual uncertainty
# alone does not justify asking (#1310). The case page reads the same shape.
def _single_source_choice_sql(alternatives: str) -> str:
    return (
        "(json_extract(result.value,'$.outcome')='unresolved_choice' "
        "AND json_array_length(json_extract(result.value,'$.reasons'))=1 "
        "AND json_extract(result.value,'$.reasons[0]')="
        "'insufficient_independent_corroboration' "
        f"AND (SELECT count(*) FROM json_each({alternatives}) single_source "
        "WHERE json_extract(single_source.value,'$.assessment')<>'preserves_target')=1 "
        f"AND NOT EXISTS (SELECT 1 FROM json_each({alternatives}) single_source "
        "WHERE json_extract(single_source.value,'$.assessment')<>'preserves_target' "
        "AND json_array_length(json_extract(single_source.value,'$.correlations'))>=2))"
    )


def _title_and_subtitle_pair_sql(case_document: str) -> str:
    """Whether some combination the case holds selects a new title and a new
    subtitle, as a split of the current title does (#2766)."""
    return (
        "EXISTS (SELECT 1 FROM json_each("
        + case_document
        + ",'$.relationships.bibliographic_combinations') pair "
        "WHERE (SELECT count(*) FROM json_each(pair.value,'$.selections') selection "
        "WHERE json_extract(selection.value,'$.destination') IN ('title','subtitle') "
        "AND json_extract(selection.value,'$.kind')='candidate')=2)"
    )


def _offer_rule_asking_sql(case_document: str) -> str:
    """Whether the field's policy is Ask me, for `offer_rule` (#2252).

    It is the policy the proposal set was evaluated under, and the posture of
    each field a rule reads by it: ISBN form, date precision, and for a
    subtitle its own setting. A case with no stored policy row reads as
    asking, so no rule quiets it before `refresh_policy_settled_field_facts`
    derives its facts again.
    """
    proposal_set = case_document.removesuffix(".document") + ".proposal_set_id"
    destinations = "json_extract(offer_policy.document,'$.destinations.{}')"
    return (
        "NOT EXISTS (SELECT 1 FROM proposal_set_browse_facts offer_proposal "
        "JOIN metadata_policy_resolutions offer_policy "
        "ON offer_policy.resolved_policy_id=offer_proposal.resolved_policy_id "
        "WHERE offer_proposal.proposal_set_id=" + proposal_set + " AND "
        "CASE json_extract(result.value,'$.destination') "
        "WHEN 'isbn' THEN " + destinations.format("isbn_form") + "<>'ask' "
        "WHEN 'publishedDate' THEN "
        + destinations.format("date_precision")
        + "<>'ask' WHEN 'subtitle' THEN "
        + destinations.format("subtitle")
        + "<>'ask' ELSE 1 END)"
    )


def _split_asking_sql(case_document: str) -> str:
    """Whether Title and subtitle is Ask me and the case may split its title,
    for `offer_rule`, which reads whether the subtitle comes out of the title
    (#2766)."""
    proposal_set = case_document.removesuffix(".document") + ".proposal_set_id"
    return (
        "(EXISTS (SELECT 1 FROM proposal_set_browse_facts split_proposal "
        "JOIN metadata_policy_resolutions split_policy "
        "ON split_policy.resolved_policy_id=split_proposal.resolved_policy_id "
        "WHERE split_proposal.proposal_set_id="
        + proposal_set
        + " AND json_extract(split_policy.document,"
        "'$.destinations.title_layout')='ask') AND "
        + _title_and_subtitle_pair_sql(case_document)
        + ")"
    )


def _offer_rule_sql(case_document: str, alternatives: str) -> str:
    """The rule that offers a case result without asking (#2252): the domain's
    `offer_rule` through `ml_offer_rule`, with the current title passed for a
    subtitle alone."""
    subtitle = "json_extract(result.value,'$.destination')='subtitle'"
    # Every rule reads a choice or a proposed change; skipping the call for
    # any other outcome keeps open-time validation cheap.
    return (
        "CASE WHEN json_extract(result.value,'$.outcome') IN "
        "('unresolved_choice','propose_change') THEN "
        "ml_offer_rule(result.value," + alternatives + ",json_extract("
        "json_extract("
        + case_document
        + ",'$.proposal_document'),'$.media_kind'),"
        + _offer_rule_asking_sql(case_document)
        + ",CASE WHEN "
        + subtitle
        + " THEN "
        + _split_asking_sql(case_document)
        + " ELSE 0 END,CASE WHEN "
        + subtitle
        + " THEN (SELECT json_extract(title_field.value,"
        "'$.value') FROM json_each("
        + case_document
        + ",'$.target.fields') title_field "
        "WHERE json_extract(title_field.value,'$.destination')='title') END) END"
    )


_LIVE_ALTERNATIVES_SQL = "result.value,'$.alternatives'"
_SINGLE_SOURCE_CHOICE_SQL = _single_source_choice_sql(_LIVE_ALTERNATIVES_SQL)


def _offered_alternatives_sql(review_case_id: str) -> str:
    """A field's offered alternatives: its case's current level offer's, or live.

    The works list and attention count a field as the owner's by what the
    case page offers (#1355, amendment 14), so a field that gains level
    alternatives where live had none asks the owner. The offer is the one at
    the level the case was last reconciled at, marker first, as
    ``current_level_offer`` reads it; no offer there means the live
    proposal's alternatives.
    """
    return (
        "COALESCE((SELECT json_extract(offered_field.value,'$.alternatives') "
        + _offered_field_sql(review_case_id)
        + "),json_extract(result.value,'$.alternatives'))"
    )


def _offered_field_sql(review_case_id: str) -> str:
    """The FROM and WHERE of a result's field in its case's current offer."""
    return (
        "FROM review_case_level_offers offered_offer,"
        "json_each(offered_offer.document,'$.fields') offered_field "
        f"WHERE offered_offer.review_case_id={review_case_id} "
        "AND offered_offer.work_identity_level="
        + _reconciled_level_sql(review_case_id)
        + " AND json_extract(offered_field.value,'$.destination')="
        "json_extract(result.value,'$.destination')"
    )


def _review_case_field_fact_values_sql(
    case_document: str, *, offered: bool = False
) -> str:
    """One case result's field facts; ``offered`` reads its current offer.

    The insert trigger runs before any level offer of the case exists, so it
    reads the live alternatives; every later derivation reads the offer. A
    field the offer substitutes is the owner's to settle, as
    ``compose_offer``'s ``manual_required`` says (amendment 24).
    """
    review_case_id = case_document.removesuffix(".document") + ".review_case_id"
    alternatives = (
        _offered_alternatives_sql(review_case_id) if offered else _LIVE_ALTERNATIVES_SQL
    )
    offered_alternatives = (
        alternatives if offered else "json_extract(" + _LIVE_ALTERNATIVES_SQL + ")"
    )
    substituted = (
        " OR EXISTS (SELECT 1 " + _offered_field_sql(review_case_id) + ")"
        if offered
        else ""
    )
    no_combination = (
        "EXISTS (SELECT 1 FROM json_each(" + case_document + ",'$.results') sibling "
        "WHERE json_extract(sibling.value,'$.destination') IN ('title','subtitle','series') "
        "AND json_array_length(json_extract(sibling.value,'$.reasons'))=1 "
        "AND json_extract(sibling.value,'$.reasons[0]')='no_safe_bibliographic_combination')"
    )
    return (
        "json_extract(result.value,'$.destination'),"
        "CASE WHEN json_extract(result.value,'$.outcome')='unresolved_choice' "
        "AND NOT EXISTS (SELECT 1 FROM json_each(result.value,'$.reasons') reason "
        "WHERE reason.value='work_alternative_immaterial' OR ("
        "json_extract(result.value,'$.destination')='cover' "
        "AND reason.value='current_cover_verified')) AND NOT "
        + _single_source_choice_sql(alternatives)
        + " AND NOT "
        + _policy_settles_choice_sql(
            case_document.removesuffix(".document") + ".proposal_set_id"
        )
        + " THEN 1 ELSE 0 END,CASE WHEN "
        "json_extract(result.value,'$.destination') IN ('title','subtitle','series') "
        "AND "
        # A title, subtitle or series the current offer substitutes asks too,
        # as compose_offer says; the attention predicate then drops one with
        # no value to change to (has_owner_decision_actions).
        + (f"({no_combination}{substituted})" if substituted else no_combination)
        + " THEN 1 ELSE 0 END,CASE WHEN ("
        "json_extract(result.value,'$.outcome') IN "
        "('propose_change','acceptable_choice','unresolved_choice') OR ("
        "json_extract(result.value,'$.destination') IN ('title','subtitle','series') "
        "AND " + no_combination + ")" + substituted + ") "
        f"AND EXISTS (SELECT 1 FROM json_each({alternatives}) alternative "
        "WHERE json_extract(alternative.value,'$.assessment')<>'preserves_target') "
        "THEN 1 ELSE 0 END," + _offer_rule_sql(case_document, offered_alternatives)
    )


_REVIEW_CASE_FIELD_FACT_VALUES_SQL = _review_case_field_fact_values_sql("NEW.document")
_POLICY_CASES_SQL = (
    "SELECT rc.review_case_id FROM review_cases rc "
    "JOIN proposal_set_browse_facts policy ON policy.proposal_set_id=rc.proposal_set_id "
    "WHERE policy.resolved_policy_id=?"
)


def refresh_policy_settled_field_facts(
    connection: sqlite3.Connection, resolved_policy_id: str
) -> None:
    """Re-derive the field facts of cases evaluated under a newly stored policy.

    Whether a policy's options settle a choice reads its resolution row
    (#1310), so a case admitted before the first row of its resolved policy
    was stored derived its facts without it. Call this inside the transaction
    that stores that first row; the facts' own triggers refresh attention.
    """
    connection.execute(
        "DELETE FROM review_case_field_facts WHERE review_case_id IN ("
        + _POLICY_CASES_SQL
        + ")",
        (resolved_policy_id,),
    )
    connection.execute(
        "INSERT INTO review_case_field_facts("
        + _REVIEW_CASE_FIELD_FACT_COLUMNS
        + ") SELECT rc.review_case_id,"
        + _review_case_field_fact_values_sql("rc.document", offered=True)
        + " FROM review_cases rc JOIN proposal_set_browse_facts policy "
        "ON policy.proposal_set_id=rc.proposal_set_id,"
        "json_each(rc.document,'$.results') result "
        "WHERE policy.resolved_policy_id=?",
        (resolved_policy_id,),
    )


def refresh_offered_field_facts(
    connection: sqlite3.Connection, review_case_id: str
) -> None:
    """Re-derive one case's field facts from its current offer (#1355).

    Call this inside the transaction that reconciles the case to another
    Book matching level; the facts' own triggers refresh attention.
    """
    connection.execute(
        "DELETE FROM review_case_field_facts WHERE review_case_id=?",
        (review_case_id,),
    )
    connection.execute(
        "INSERT INTO review_case_field_facts("
        + _REVIEW_CASE_FIELD_FACT_COLUMNS
        + ") SELECT rc.review_case_id,"
        + _review_case_field_fact_values_sql("rc.document", offered=True)
        + " FROM review_cases rc,json_each(rc.document,'$.results') result "
        "WHERE rc.review_case_id=?",
        (review_case_id,),
    )


_REVIEW_CASE_FIELD_FACTS_INSERT_SQL = (
    "CREATE TRIGGER review_cases_project_field_facts AFTER INSERT ON review_cases "
    "BEGIN INSERT INTO review_case_field_facts("
    + _REVIEW_CASE_FIELD_FACT_COLUMNS
    + ") SELECT NEW.review_case_id,"
    + _REVIEW_CASE_FIELD_FACT_VALUES_SQL
    + " "
    "FROM json_each(NEW.document,'$.results') result; END"
)
_REVIEW_POINTERS_SQL = (
    "CREATE TABLE current_review_case_lineages ("
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, "
    "proposal_set_id TEXT NOT NULL REFERENCES proposal_sets(proposal_set_id), report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), review_case_id TEXT REFERENCES review_cases(review_case_id), "
    "transition_id TEXT NOT NULL REFERENCES review_case_transitions(transition_id), checkpoint INTEGER NOT NULL CHECK(checkpoint > 0), outcome TEXT NOT NULL CHECK(outcome IN ('admitted','superseded','no_case','retired','tombstoned')), "
    "CHECK ((outcome IN ('admitted','superseded') AND review_case_id IS NOT NULL) OR (outcome IN ('no_case','retired','tombstoned') AND review_case_id IS NULL)), "
    "PRIMARY KEY (connection_name,library_name,item_id))"
)
# #1351: a work's place in Library's order of arrival, never given out twice,
# so a work that leaves and returns lies past every earlier visit's mark.
_CURRENT_REVIEW_PACKAGES_SQL = (
    "CREATE TABLE current_review_packages ("
    "package_position INTEGER PRIMARY KEY AUTOINCREMENT, "
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, "
    "proposal_set_id TEXT REFERENCES proposal_sets(proposal_set_id), "
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "review_case_id TEXT REFERENCES review_cases(review_case_id), "
    "checkpoint INTEGER CHECK(checkpoint IS NULL OR checkpoint>=1), "
    "outcome TEXT NOT NULL CHECK(outcome IN ('report_only','evidence_only','admitted','superseded','no_case','retired')), "
    "CHECK ((outcome IN ('report_only','evidence_only') AND proposal_set_id IS NULL AND review_case_id IS NULL AND checkpoint IS NULL) "
    "OR (outcome IN ('admitted','superseded') AND proposal_set_id IS NOT NULL AND review_case_id IS NOT NULL AND checkpoint IS NOT NULL) "
    "OR (outcome IN ('no_case','retired') AND proposal_set_id IS NOT NULL AND review_case_id IS NULL AND checkpoint IS NOT NULL)), "
    "UNIQUE(connection_name,library_name,item_id))"
)
# SQLite's own record of the highest package position given out, which the
# package table's AUTOINCREMENT creates.
_PACKAGE_POSITION_OBJECTS: tuple[tuple[str, str, str | None], ...] = (
    ("table", "sqlite_sequence", "CREATE TABLE sqlite_sequence(name,seq)"),
)
# Library, Attention and detail reach a case's current lineage and package by
# its case id. Without these each visible row walked every lineage and package;
# newer SQLite skipped the walk only while field_effect_suspensions was empty
# (#1211).
_CURRENT_REVIEW_CASE_LINEAGES_CASE_INDEX_SQL = (
    "CREATE INDEX current_review_case_lineages_case "
    "ON current_review_case_lineages(review_case_id)"
)
_CURRENT_REVIEW_PACKAGES_CASE_INDEX_SQL = (
    "CREATE INDEX current_review_packages_case "
    "ON current_review_packages(review_case_id)"
)
_PROVIDER_RECOVERY_OUTBOX_SQL = (
    "CREATE TABLE provider_recovery_outbox ("
    "outbox_id TEXT PRIMARY KEY NOT NULL CHECK(outbox_id GLOB 'recovery_outbox_[0-9a-f]*' AND length(outbox_id)=80), "
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, "
    "proposal_set_id TEXT REFERENCES proposal_sets(proposal_set_id), "
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "review_case_id TEXT REFERENCES review_cases(review_case_id), "
    "checkpoint INTEGER CHECK(checkpoint IS NULL OR checkpoint>=1), "
    "outcome TEXT NOT NULL CHECK(outcome IN ('report_only','admitted','superseded','no_case','retired')), "
    "created_at INTEGER NOT NULL CHECK(created_at>=0), "
    "delivered_at INTEGER CHECK(delivered_at IS NULL OR delivered_at>=created_at), "
    "CHECK ((outcome='report_only' AND proposal_set_id IS NULL AND review_case_id IS NULL AND checkpoint IS NULL) "
    "OR (outcome IN ('admitted','superseded') AND proposal_set_id IS NOT NULL AND review_case_id IS NOT NULL AND checkpoint IS NOT NULL) "
    "OR (outcome IN ('no_case','retired') AND proposal_set_id IS NOT NULL AND review_case_id IS NULL AND checkpoint IS NOT NULL)))"
)
_REVIEW_TRANSITIONS_SQL = (
    "CREATE TABLE review_case_transitions ("
    "transition_id TEXT PRIMARY KEY NOT NULL CHECK(transition_id GLOB 'review_transition_[0-9a-f]*' AND length(transition_id)=82), "
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, checkpoint INTEGER NOT NULL CHECK(checkpoint > 0), actor TEXT NOT NULL CHECK(actor IN ('review-admission-v1','review-preparation-v1','policy-activation-v1')), "
    "from_review_case_id TEXT REFERENCES review_cases(review_case_id), to_review_case_id TEXT REFERENCES review_cases(review_case_id), proposal_set_id TEXT NOT NULL REFERENCES proposal_sets(proposal_set_id), report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), kind TEXT NOT NULL CHECK(kind IN ('admitted','superseded','no_case','retired','tombstoned')), reason TEXT NOT NULL CHECK(reason IN ('actionable','recent_write','nonactionable','absent','ineligible','unidentified','policy_changed')), "
    "CHECK ((kind IN ('admitted','superseded') AND actor='review-admission-v1' AND reason IN ('actionable','recent_write') AND to_review_case_id IS NOT NULL) OR (kind IN ('no_case','retired') AND actor='review-admission-v1' AND reason='nonactionable' AND to_review_case_id IS NULL) OR (kind='tombstoned' AND actor='review-preparation-v1' AND reason='absent' AND from_review_case_id IS NOT NULL AND to_review_case_id IS NULL) OR (kind='retired' AND actor='review-preparation-v1' AND reason IN ('ineligible','unidentified') AND from_review_case_id IS NOT NULL AND to_review_case_id IS NULL) OR (kind='retired' AND actor='policy-activation-v1' AND reason='policy_changed' AND from_review_case_id IS NOT NULL AND to_review_case_id IS NULL)), "
    "CHECK ((kind IN ('admitted','no_case') AND from_review_case_id IS NULL) OR (kind IN ('superseded','retired','tombstoned') AND from_review_case_id IS NOT NULL)), "
    "UNIQUE(connection_name,library_name,item_id,checkpoint) )"
)
_REVIEW_SCANS_SQL = (
    "CREATE TABLE review_preparation_scans ("
    "scan_id TEXT PRIMARY KEY NOT NULL CHECK(scan_id GLOB 'review_scan_[0-9a-f]*' AND length(scan_id)=76), "
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, library_id TEXT NOT NULL, "
    "producer_fingerprint TEXT NOT NULL CHECK(length(producer_fingerprint)=64 AND producer_fingerprint NOT GLOB '*[^0-9a-f]*'), "
    "state TEXT NOT NULL CHECK(state IN ('queued','discovering','processing','completed','completed_with_failures')), "
    "requested_at INTEGER NOT NULL CHECK(requested_at>=0), updated_at INTEGER NOT NULL CHECK(updated_at>=requested_at), "
    "catalogue_generation INTEGER CHECK(catalogue_generation IS NULL OR catalogue_generation>0), catalogue_fingerprint TEXT CHECK(catalogue_fingerprint IS NULL OR (length(catalogue_fingerprint)=64 AND catalogue_fingerprint NOT GLOB '*[^0-9a-f]*')), qualification_epoch INTEGER CHECK(qualification_epoch IS NULL OR qualification_epoch>=0), "
    "total INTEGER NOT NULL DEFAULT 0 CHECK(total>=0), refresh_count INTEGER NOT NULL DEFAULT 0 CHECK(refresh_count BETWEEN 0 AND 3), rescan_requested INTEGER NOT NULL DEFAULT 0 CHECK(rescan_requested IN (0,1)), "
    # #2013: why a whole library's discovery stopped, kept only while the scan
    # stands failed; every writer that moves it on clears it.
    "discovery_failure TEXT CHECK(discovery_failure IS NULL OR (state='completed_with_failures' AND discovery_failure IN ('library_unavailable','library_too_large','response_too_large','response_unreadable','catalogue_unavailable','persistence','unknown'))), "
    # #1495: a save gave the library a source while no scan of it was open.
    # Only the request that answers it clears it, so a scan reopened or run
    # during a pause cannot use it up.
    "source_added INTEGER NOT NULL DEFAULT 0 CHECK(source_added IN (0,1)))"
)
# Preparation's scheduling: the claim order, the provider circuit and when
# either last moved. Derived; the owner's controls are their own row.
_REVIEW_CONTROL_SQL = (
    "CREATE TABLE review_preparation_control ("
    "singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1), "
    "claim_sequence INTEGER NOT NULL CHECK(claim_sequence>=0), "
    "last_library TEXT CHECK(last_library IS NULL OR (typeof(last_library)='text' AND length(CAST(last_library AS BLOB)) BETWEEN 1 AND 64 AND last_library NOT GLOB '*[^a-z0-9_-]*' AND substr(last_library,1,1) GLOB '[a-z]')), circuit_failures INTEGER NOT NULL CHECK(circuit_failures BETWEEN 0 AND 3), "
    "circuit_open_until INTEGER NOT NULL CHECK(circuit_open_until>=0), updated_at INTEGER NOT NULL CHECK(updated_at>=0))"
)
# The owner's preparation controls (ADR-0108, ledger): the pause, the
# acknowledged setup handover and the Book matching level every case is
# reconciled to (#1355, S10). The gates read the level, so a case reconciled
# at another level waits for its check.
_REVIEW_OWNER_CONTROL_SQL = (
    "CREATE TABLE review_preparation_owner_control ("
    "singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1), "
    "paused INTEGER NOT NULL CHECK(paused IN (0,1)), "
    "first_boot_acknowledged INTEGER NOT NULL CHECK(first_boot_acknowledged IN (0,1)), "
    "work_identity_level TEXT NOT NULL DEFAULT 'identifier' CHECK(work_identity_level IN "
    "('identifier','title_and_creator_exact','title_and_creator')))"
)
_REVIEW_PREPARATION_PRESENTATION_WORK_SHAPE_SQL = "(row_kind='work' AND row_id='work:'||work_id AND scan_id IS NOT NULL AND connection_name IS NULL AND library_name IS NULL AND cycle_id IS NOT NULL AND pending_cycle_id IS NULL AND cycle_state IS NULL AND work_id IS NOT NULL AND ordinal IS NOT NULL AND trigger_ordinal IS NULL AND enrollment_ordinal IS NOT NULL AND display_name IS NOT NULL AND work_stage IS NOT NULL AND current_work_state IS NOT NULL AND ((work_outcome IS NULL AND completion_sequence IS NULL) OR (work_outcome IS NOT NULL AND completion_sequence IS NOT NULL)) AND ((recovery_high_water_stage IS NULL AND recovery_high_water_outcome IS NULL) OR recovery_high_water_stage IS NOT NULL) AND completion_count IS NULL AND trigger IS NULL AND accepted_count IS NULL AND accepted_at IS NULL AND settings_revision IS NULL AND first_accepted_at IS NULL AND last_accepted_at IS NULL AND state IS NULL AND started_at IS NULL AND completed_at IS NULL AND total IS NULL AND active_count IS NULL AND read IS NULL AND searches_finished IS NULL AND compared IS NULL AND checked IS NULL AND ready IS NULL AND failed IS NULL)"
_REVIEW_PREPARATION_PRESENTATION_SQL = (
    "CREATE TABLE review_preparation_presentation ("
    "row_id TEXT PRIMARY KEY NOT NULL, row_kind TEXT NOT NULL CHECK(row_kind IN ('run','trigger','enrollment','deferred_enrollment','work')), "
    "run_id TEXT NOT NULL CHECK(run_id GLOB 'preparation_run_[0-9a-f]*' AND length(run_id)=80), "
    "state TEXT CHECK(state IS NULL OR state IN ('starting','running','blocked','completed_clean','completed_with_failures','dismissed')), "
    "trigger TEXT CHECK(trigger IS NULL OR trigger IN ('initial_setup','manual_scan','library_added','title_recovery','automatic_confirmed','matching_changed','book_linked','reviewer_changed','source_added')), "
    "scan_id TEXT, connection_name TEXT, library_name TEXT, cycle_id TEXT CHECK(cycle_id IS NULL OR (substr(cycle_id,1,18)='preparation_cycle_' AND length(cycle_id)=82 AND substr(cycle_id,19) NOT GLOB '*[^0-9a-f]*')), pending_cycle_id TEXT CHECK(pending_cycle_id IS NULL OR (substr(pending_cycle_id,1,18)='preparation_cycle_' AND length(pending_cycle_id)=82 AND substr(pending_cycle_id,19) NOT GLOB '*[^0-9a-f]*')), cycle_state TEXT CHECK(cycle_state IS NULL OR cycle_state IN ('queued','discovering','processing','completed','completed_with_failures')), work_id TEXT, ordinal INTEGER CHECK(ordinal IS NULL OR ordinal>=0), trigger_ordinal INTEGER CHECK(trigger_ordinal IS NULL OR trigger_ordinal BETWEEN 0 AND 8), enrollment_ordinal INTEGER CHECK(enrollment_ordinal IS NULL OR enrollment_ordinal>=0), "
    "display_name TEXT CHECK(display_name IS NULL OR (typeof(display_name)='text' AND length(CAST(display_name AS BLOB)) BETWEEN 1 AND 2048)), "
    "work_stage TEXT CHECK(work_stage IS NULL OR work_stage IN ('extraction','provider','proposal','admission','projection')), "
    "current_work_state TEXT CHECK(current_work_state IS NULL OR current_work_state IN ('queued','delayed','running','complete','failed','stale')), work_outcome TEXT CHECK(work_outcome IS NULL OR work_outcome IN ('ready','failed')), recovery_high_water_stage TEXT CHECK(recovery_high_water_stage IS NULL OR recovery_high_water_stage IN ('extraction','provider','proposal','admission','projection')), recovery_high_water_outcome TEXT CHECK(recovery_high_water_outcome IS NULL OR recovery_high_water_outcome IN ('ready','failed')), completion_sequence INTEGER CHECK(completion_sequence IS NULL OR completion_sequence>0), completion_count INTEGER CHECK(completion_count IS NULL OR completion_count>=0), "
    "accepted_count INTEGER CHECK(accepted_count IS NULL OR accepted_count>0), accepted_at INTEGER CHECK(accepted_at IS NULL OR accepted_at>=0), settings_revision INTEGER CHECK(settings_revision IS NULL OR settings_revision>0), first_accepted_at INTEGER CHECK(first_accepted_at IS NULL OR first_accepted_at>=0), last_accepted_at INTEGER CHECK(last_accepted_at IS NULL OR last_accepted_at>=0), "
    "started_at INTEGER CHECK(started_at IS NULL OR started_at>=0), updated_at INTEGER NOT NULL CHECK(updated_at>=0), completed_at INTEGER CHECK(completed_at IS NULL OR completed_at>=0), "
    "total INTEGER CHECK(total IS NULL OR total>=0), active_count INTEGER CHECK(active_count IS NULL OR active_count>=0), read INTEGER CHECK(read IS NULL OR read>=0), searches_finished INTEGER CHECK(searches_finished IS NULL OR searches_finished>=0), compared INTEGER CHECK(compared IS NULL OR compared>=0), checked INTEGER CHECK(checked IS NULL OR checked>=0), ready INTEGER CHECK(ready IS NULL OR ready>=0), failed INTEGER CHECK(failed IS NULL OR failed>=0), "
    "CHECK(" + _REVIEW_PREPARATION_PRESENTATION_WORK_SHAPE_SQL + " OR "
    "(row_kind='run' AND row_id='run' AND state IS NOT NULL AND started_at IS NOT NULL AND updated_at>=started_at AND ((state IN ('completed_clean','completed_with_failures','dismissed') AND completed_at IS NOT NULL AND completed_at>=started_at) OR (state NOT IN ('completed_clean','completed_with_failures','dismissed') AND completed_at IS NULL)) AND total IS NOT NULL AND active_count IS NOT NULL AND read IS NOT NULL AND searches_finished IS NOT NULL AND compared IS NOT NULL AND checked IS NOT NULL AND ready IS NOT NULL AND failed IS NOT NULL AND completion_count IS NOT NULL AND trigger IS NULL AND scan_id IS NULL AND connection_name IS NULL AND library_name IS NULL AND cycle_id IS NULL AND pending_cycle_id IS NULL AND cycle_state IS NULL AND work_id IS NULL AND ordinal IS NULL AND trigger_ordinal IS NULL AND enrollment_ordinal IS NULL AND display_name IS NULL AND work_stage IS NULL AND current_work_state IS NULL AND work_outcome IS NULL AND recovery_high_water_stage IS NULL AND recovery_high_water_outcome IS NULL AND completion_sequence IS NULL AND accepted_count IS NULL AND accepted_at IS NULL AND settings_revision IS NULL AND first_accepted_at IS NULL AND last_accepted_at IS NULL) OR "
    "(row_kind='trigger' AND row_id='trigger:'||trigger AND trigger IS NOT NULL AND trigger_ordinal IS NOT NULL AND accepted_count IS NOT NULL AND first_accepted_at IS NOT NULL AND last_accepted_at IS NOT NULL AND last_accepted_at>=first_accepted_at AND state IS NULL AND scan_id IS NULL AND connection_name IS NULL AND library_name IS NULL AND cycle_id IS NULL AND pending_cycle_id IS NULL AND cycle_state IS NULL AND work_id IS NULL AND ordinal IS NULL AND enrollment_ordinal IS NULL AND display_name IS NULL AND work_stage IS NULL AND current_work_state IS NULL AND work_outcome IS NULL AND recovery_high_water_stage IS NULL AND recovery_high_water_outcome IS NULL AND completion_sequence IS NULL AND completion_count IS NULL AND accepted_at IS NULL AND settings_revision IS NULL AND started_at IS NULL AND completed_at IS NULL AND total IS NULL AND active_count IS NULL AND read IS NULL AND searches_finished IS NULL AND compared IS NULL AND checked IS NULL AND ready IS NULL AND failed IS NULL) OR "
    "(row_kind='enrollment' AND trigger IS NULL AND scan_id IS NOT NULL AND connection_name IS NOT NULL AND library_name IS NOT NULL AND (cycle_id IS NOT NULL OR pending_cycle_id IS NOT NULL) AND (cycle_id IS NULL OR pending_cycle_id IS NULL OR cycle_id<>pending_cycle_id) AND cycle_state IS NOT NULL AND (cycle_id IS NOT NULL OR cycle_state='queued') AND (cycle_state NOT IN ('completed','completed_with_failures') OR pending_cycle_id IS NULL) AND work_id IS NULL AND ordinal IS NOT NULL AND trigger_ordinal IS NULL AND enrollment_ordinal IS NULL AND display_name IS NULL AND work_stage IS NULL AND current_work_state IS NULL AND work_outcome IS NULL AND recovery_high_water_stage IS NULL AND recovery_high_water_outcome IS NULL AND completion_sequence IS NULL AND completion_count IS NULL AND accepted_count IS NULL AND accepted_at IS NULL AND settings_revision IS NULL AND first_accepted_at IS NULL AND last_accepted_at IS NULL AND state IS NULL AND started_at IS NULL AND completed_at IS NULL AND total IS NULL AND active_count IS NULL AND read IS NULL AND searches_finished IS NULL AND compared IS NULL AND checked IS NULL AND ready IS NULL AND failed IS NULL) OR "
    "(row_kind='deferred_enrollment' AND trigger IS NULL AND scan_id IS NULL AND connection_name IS NOT NULL AND library_name IS NOT NULL AND cycle_id IS NULL AND pending_cycle_id IS NULL AND cycle_state IS NULL AND work_id IS NULL AND ordinal IS NOT NULL AND trigger_ordinal IS NULL AND enrollment_ordinal IS NULL AND display_name IS NULL AND work_stage IS NULL AND current_work_state IS NULL AND work_outcome IS NULL AND recovery_high_water_stage IS NULL AND recovery_high_water_outcome IS NULL AND completion_sequence IS NULL AND completion_count IS NULL AND accepted_count IS NULL AND accepted_at IS NOT NULL AND settings_revision IS NOT NULL AND first_accepted_at IS NULL AND last_accepted_at IS NULL AND state IS NULL AND started_at IS NULL AND completed_at IS NULL AND total IS NULL AND active_count IS NULL AND read IS NULL AND searches_finished IS NULL AND compared IS NULL AND checked IS NULL AND ready IS NULL AND failed IS NULL)))"
)
_REVIEW_PREPARATION_PRESENTATION_RUN_INDEX_SQL = (
    "CREATE INDEX review_preparation_presentation_run "
    "ON review_preparation_presentation(run_id,row_kind,ordinal)"
)
_REVIEW_PREPARATION_PRESENTATION_ACTIVE_INDEX_SQL = (
    "CREATE INDEX review_preparation_presentation_active ON review_preparation_presentation("
    "run_id,current_work_state,enrollment_ordinal,ordinal,work_id) WHERE row_kind='work'"
)
_REVIEW_PREPARATION_PRESENTATION_RECENT_INDEX_SQL = (
    "CREATE UNIQUE INDEX review_preparation_presentation_recent ON review_preparation_presentation("
    "run_id,completion_sequence DESC) WHERE row_kind='work' AND work_outcome IS NOT NULL"
)
_REVIEW_PREPARATION_PRESENTATION_COMPLETION_INTEGRITY_INDEX_SQL = (
    "CREATE INDEX review_preparation_presentation_completion_integrity ON review_preparation_presentation("
    "run_id,completion_sequence) WHERE row_kind='work' AND completion_sequence IS NOT NULL"
)
_REVIEW_PREPARATION_PRESENTATION_THROUGHPUT_INDEX_SQL = (
    "CREATE INDEX review_preparation_presentation_throughput ON review_preparation_presentation("
    "run_id,updated_at) WHERE row_kind='work' AND work_outcome IS NOT NULL"
)
_REVIEW_CONNECTION_CONDITIONS_SQL = (
    "CREATE TABLE review_preparation_connection_conditions ("
    "connection_name TEXT PRIMARY KEY NOT NULL CHECK(typeof(connection_name)='text' AND length(CAST(connection_name AS BLOB)) BETWEEN 1 AND 64 AND connection_name NOT GLOB '*[^a-z0-9_-]*' AND substr(connection_name,1,1) GLOB '[a-z]'), "
    "code TEXT NOT NULL CHECK(code IN ('tls','authentication','authorization','unavailable')), "
    "state TEXT NOT NULL CHECK(state IN ('paused','checking','recovered')), "
    "epoch INTEGER NOT NULL CHECK(epoch>=1), affected INTEGER NOT NULL CHECK(affected>=0), "
    "updated_at INTEGER NOT NULL CHECK(updated_at>=0))"
)
_REVIEW_WORK_SQL = (
    "CREATE TABLE review_preparation_work ("
    "work_id TEXT PRIMARY KEY NOT NULL CHECK(work_id GLOB 'review_work_[0-9a-f]*' AND length(work_id)=76), "
    "scan_id TEXT NOT NULL REFERENCES review_preparation_scans(scan_id) ON DELETE CASCADE, ordinal INTEGER NOT NULL CHECK(ordinal>=0), "
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, library_id TEXT NOT NULL, item_id TEXT NOT NULL, "
    "file_identity TEXT NOT NULL CHECK(length(file_identity)=64 AND file_identity NOT GLOB '*[^0-9a-f]*'), source_revision INTEGER NOT NULL CHECK(source_revision>=0), source_fingerprint TEXT NOT NULL CHECK(length(source_fingerprint)=64 AND source_fingerprint NOT GLOB '*[^0-9a-f]*'), "
    "producer_fingerprint TEXT NOT NULL CHECK(length(producer_fingerprint)=64 AND producer_fingerprint NOT GLOB '*[^0-9a-f]*'), "
    "catalogue_generation INTEGER NOT NULL CHECK(catalogue_generation>0), catalogue_fingerprint TEXT NOT NULL CHECK(length(catalogue_fingerprint)=64 AND catalogue_fingerprint NOT GLOB '*[^0-9a-f]*'), "
    "stage TEXT NOT NULL CHECK(stage IN ('extraction','provider','proposal','admission','projection','complete')), "
    "state TEXT NOT NULL CHECK(state IN ('queued','delayed','running','complete','failed','stale')), attempt INTEGER NOT NULL DEFAULT 0 CHECK(attempt BETWEEN 0 AND 3), recovery_attempt INTEGER NOT NULL DEFAULT 0 CHECK(recovery_attempt BETWEEN 0 AND 3), retry_not_before INTEGER NOT NULL DEFAULT 0 CHECK(retry_not_before>=0), "
    "report_id TEXT REFERENCES metadata_reports(report_id), recovery_source_report_id TEXT REFERENCES metadata_reports(report_id), proposal_set_id TEXT REFERENCES proposal_sets(proposal_set_id), review_case_id TEXT REFERENCES review_cases(review_case_id), "
    "outcome TEXT CHECK(outcome IS NULL OR outcome IN ('case','no_case','evidence_only')), "
    "failure_code TEXT CHECK(failure_code IS NULL OR failure_code IN ('provider','configuration','authentication','stale','transient','projection','failed','currentness','persistence','unsupported_media','unreadable_media','parser_refused','multi_file_budget_exceeded','multi_file_time_exceeded','missing_required_input','malformed_retained_data','internal_failure','item_no_media','item_unreadable','item_oversized','unknown')), "
    "failure_root TEXT CHECK(failure_root IS NULL OR (typeof(failure_root)='text' AND length(CAST(failure_root AS BLOB)) BETWEEN 1 AND 64 AND ((failure_code='authentication' AND failure_root NOT GLOB '*[^a-z0-9_-]*' AND substr(failure_root,1,1) GLOB '[a-z]') OR (failure_code IN ('unsupported_media','unreadable_media','parser_refused','multi_file_budget_exceeded','multi_file_time_exceeded') AND (failure_root GLOB 'track_[1-9]' OR failure_root GLOB 'track_[1-9][0-9]' OR failure_root GLOB 'track_[1-9][0-9][0-9]')) OR (failure_code='multi_file_budget_exceeded' AND failure_root='file_count') OR (failure_code='unsupported_media' AND failure_root='encrypted')))), "
    "presentation_recovery_cycle_id TEXT CHECK(presentation_recovery_cycle_id IS NULL OR (presentation_recovery_cycle_id GLOB 'preparation_cycle_[0-9a-f]*' AND length(presentation_recovery_cycle_id)=82)), "
    "presentation_recovery_stage TEXT CHECK(presentation_recovery_stage IS NULL OR presentation_recovery_stage IN ('extraction','provider','proposal','admission','projection')), "
    "presentation_recovery_outcome TEXT CHECK(presentation_recovery_outcome IS NULL OR presentation_recovery_outcome IN ('ready','failed')), "
    # #1451, ADR-0102: when a finished work is searched again; NULL while
    # nothing has prepared it since its last fresh start.
    "research_not_before INTEGER CHECK(research_not_before IS NULL OR research_not_before>=0), "
    # #1363: a verified cover write asks for the next discovery to prepare the
    # work afresh. It outlives a run already under way, which observed the
    # cover before the write, and is cleared when an extraction is claimed.
    "refresh_requested INTEGER NOT NULL DEFAULT 0 CHECK(refresh_requested IN (0,1)), "
    # #2289: the owner's Scan now or Retry asked this work's projection to ask
    # its failed cover answer again whatever its pace; cleared by the case's
    # next comparison.
    "cover_reask INTEGER NOT NULL DEFAULT 0 CHECK(cover_reask IN (0,1)), "
    # #2198, ADR-0031: a failed work's backoff. failed_retry_at is when the
    # next discovery tries it again: 0 at once, NULL only on the owner's Scan
    # now or Retry or a changed input.
    "failure_count INTEGER NOT NULL DEFAULT 0 CHECK(failure_count BETWEEN 0 AND 5), "
    "failed_retry_at INTEGER DEFAULT 0 CHECK(failed_retry_at IS NULL OR failed_retry_at>=0), "
    # #2927: the Book matching level under which the work last ended with no
    # case, or was found to have nothing that level could fill.
    "no_case_level TEXT CHECK(no_case_level IS NULL OR no_case_level IN "
    "('identifier','title_and_creator_exact','title_and_creator')), "
    "updated_at INTEGER NOT NULL CHECK(updated_at>=0), "
    "CHECK((presentation_recovery_cycle_id IS NULL AND presentation_recovery_stage IS NULL AND presentation_recovery_outcome IS NULL) OR (presentation_recovery_cycle_id IS NOT NULL AND presentation_recovery_stage IS NOT NULL)), "
    "CHECK((state='complete')=(outcome IS NOT NULL)), "
    "CHECK(outcome IS NULL OR (outcome='case' AND review_case_id IS NOT NULL) OR (outcome='no_case' AND proposal_set_id IS NOT NULL AND review_case_id IS NULL) OR (outcome='evidence_only' AND report_id IS NOT NULL AND proposal_set_id IS NULL AND review_case_id IS NULL)), "
    "UNIQUE(scan_id,item_id))"
)
_REVIEW_ABSENCES_SQL = (
    "CREATE TABLE review_preparation_absences ("
    "scan_id TEXT NOT NULL REFERENCES review_preparation_scans(scan_id) ON DELETE CASCADE, "
    "item_id TEXT NOT NULL, proposal_set_id TEXT NOT NULL REFERENCES proposal_sets(proposal_set_id), "
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), review_case_id TEXT NOT NULL REFERENCES review_cases(review_case_id), "
    "checkpoint INTEGER NOT NULL CHECK(checkpoint>0), kind TEXT NOT NULL CHECK(kind IN ('tombstoned','retired')), "
    "reason TEXT NOT NULL CHECK((kind='tombstoned' AND reason='absent') OR (kind='retired' AND reason='ineligible')), "
    "PRIMARY KEY(scan_id,item_id))"
)
_REVIEW_WORK_AGED_CLAIM_INDEX_SQL = (
    "CREATE INDEX review_preparation_work_aged_claim "
    "ON review_preparation_work(state,library_name,ordinal)"
)
_REVIEW_WORK_DUE_PROMOTION_INDEX_SQL = (
    "CREATE INDEX review_preparation_work_due_promotion "
    "ON review_preparation_work(state,retry_not_before)"
)
_REVIEW_WORK_RECENT_CLAIM_INDEX_SQL = (
    "CREATE INDEX review_preparation_work_recent_claim "
    "ON review_preparation_work(state,library_name,updated_at DESC,ordinal)"
)
_REVIEW_WORK_LINEAGE_HISTORY_INDEX_SQL = (
    "CREATE INDEX review_preparation_work_lineage_history "
    "ON review_preparation_work(connection_name,library_name,item_id,updated_at DESC,work_id DESC)"
)
_HUMAN_DECISIONS_SQL = (
    "CREATE TABLE human_decisions ("
    "ordinal INTEGER PRIMARY KEY NOT NULL, "
    "decision_id TEXT NOT NULL UNIQUE CHECK(decision_id GLOB 'human_decision_[0-9a-f]*' AND length(decision_id)=79), "
    "review_case_id TEXT NOT NULL CHECK(review_case_id GLOB 'review_case_[0-9a-f]*' AND length(review_case_id)=76), "
    "proposal_id TEXT NOT NULL CHECK(proposal_id GLOB 'review_proposal_[0-9a-f]*' AND length(proposal_id)=80), "
    "target_fingerprint TEXT NOT NULL CHECK(length(target_fingerprint)=64 AND target_fingerprint NOT GLOB '*[^0-9a-f]*'), "
    "destination TEXT NOT NULL CHECK(length(destination) BETWEEN 1 AND 64), "
    "actor TEXT NOT NULL CHECK(actor='owner'), "
    "outcome TEXT NOT NULL CHECK(outcome IN ('accept','keep_current','reject','owner_entered','withdraw','pin','unpin')), "
    "selected_value_document TEXT NOT NULL CHECK(typeof(selected_value_document)='text' AND length(CAST(selected_value_document AS BLOB)) BETWEEN 4 AND 32768), "
    "idempotency_digest TEXT NOT NULL UNIQUE CHECK(length(idempotency_digest)=64 AND idempotency_digest NOT GLOB '*[^0-9a-f]*'), "
    "request_digest TEXT NOT NULL CHECK(length(request_digest)=64 AND request_digest NOT GLOB '*[^0-9a-f]*'), "
    "occurred_at INTEGER NOT NULL CHECK(occurred_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 65536), "
    # A ledger row keeps its work and what its readers show when the case is
    # gone (ADR-0108): the case's display title and authors, its target field
    # as read ('null' where it read none) and an accepted description's chosen
    # copy.
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, "
    "display_title TEXT CHECK(display_title IS NULL OR typeof(display_title)='text'), "
    "display_authors TEXT CHECK(display_authors IS NULL OR (typeof(display_authors)='text' AND json_valid(display_authors) AND json_type(display_authors)='array')), "
    "target_field_document TEXT NOT NULL CHECK(typeof(target_field_document)='text' AND json_valid(target_field_document) AND json_type(target_field_document) IN ('object','null')), "
    "selected_form TEXT CHECK(selected_form IS NULL OR (typeof(selected_form)='text' AND destination='description' AND outcome='accept')), "
    # C4' question check (#2040): a carried row names its root original, as
    # its document does, and every answer keeps the question halves it was
    # given against, both or neither; a carried row always has them
    # (ADR-0108).
    "carried_from TEXT CHECK(carried_from IS NULL OR (carried_from GLOB 'human_decision_[0-9a-f]*' "
    "AND length(carried_from)=79 AND carried_from<>decision_id)), "
    "offer_digest TEXT CHECK(offer_digest IS NULL OR (length(offer_digest)=64 AND offer_digest NOT GLOB '*[^0-9a-f]*')), "
    "seen_target_digest TEXT CHECK(seen_target_digest IS NULL OR (length(seen_target_digest)=64 AND seen_target_digest NOT GLOB '*[^0-9a-f]*')), "
    # The selected value is null or one closed kind; the owner's empty value
    # carries no value and only an owner-entered decision selects it (ADR-0105).
    "CHECK(selected_value_document='null' OR (json_valid(selected_value_document) "
    "AND json_type(selected_value_document)='object' "
    "AND json_extract(selected_value_document,'$.kind') IN ('text','list','series','boolean','cover','empty'))), "
    "CHECK(json_valid(selected_value_document)=0 OR json_type(selected_value_document)<>'object' "
    "OR json_extract(selected_value_document,'$.kind') IS NOT 'empty' "
    "OR (outcome='owner_entered' AND json_type(selected_value_document,'$.value')='null')), "
    # A decision names the write it follows, frozen when it is recorded
    # (ADR-0105).
    "CHECK(json_valid(document)=0 OR json_type(document,'$.follows') IN ('null','text')), "
    # C4' question check (#2040): see the carried_from column.
    "CHECK((offer_digest IS NULL)=(seen_target_digest IS NULL)), "
    "CHECK(carried_from IS NULL OR offer_digest IS NOT NULL), "
    "CHECK(json_valid(document)=0 OR json_extract(document,'$.carried_from') IS carried_from))"
)
# Browse, counts and detail ask for a case's decisions per destination, and the
# latest by ordinal (the rowid, so the index carries it); without this every
# candidate scanned the whole decision history (#1202).
_HUMAN_DECISIONS_CASE_DESTINATION_INDEX_SQL = (
    "CREATE INDEX human_decisions_case_destination "
    "ON human_decisions(review_case_id,destination)"
)
# A case admitted again after the work left it starts a new episode (#1358).
# Its owner decisions up to `decision_floor` and the writes that landed up to
# `event_floor`, the latest owner-answer ordinal on the case (an authored
# description's included) and field-effect event rowid when it was admitted
# again, are history. Only re-admission writes a row.
_REVIEW_CASE_EPISODES_SQL = (
    "CREATE TABLE review_case_episodes ("
    "review_case_id TEXT PRIMARY KEY NOT NULL REFERENCES review_cases(review_case_id), "
    "decision_floor INTEGER NOT NULL CHECK(typeof(decision_floor)='integer' AND decision_floor>=0), "
    "event_floor INTEGER NOT NULL CHECK(typeof(event_floor)='integer' AND event_floor>=0)) "
    "WITHOUT ROWID"
)
_HUMAN_DECISION_EVENTS_SQL = (
    "CREATE TABLE human_decision_events ("
    "event_id TEXT PRIMARY KEY NOT NULL CHECK(event_id GLOB 'human_decision_event_[0-9a-f]*' AND length(event_id)=85), "
    "decision_id TEXT NOT NULL UNIQUE REFERENCES human_decisions(decision_id), "
    "review_case_id TEXT NOT NULL CHECK(review_case_id GLOB 'review_case_[0-9a-f]*' AND length(review_case_id)=76), "
    "destination TEXT NOT NULL CHECK(length(destination) BETWEEN 1 AND 64), "
    "actor TEXT NOT NULL CHECK(actor='owner'), "
    # C4' question check (#2040): a carried answer has its own kind.
    "kind TEXT NOT NULL CHECK(kind IN ("
    + ",".join(f"'{kind}'" for kind in HUMAN_DECISION_EVENT_KINDS)
    + ")), "
    "occurred_at INTEGER NOT NULL CHECK(occurred_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 65536), "
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL)"
)
_COVER_CONSIDERATIONS_SQL = (
    "CREATE TABLE cover_considerations ("
    "consideration_id TEXT PRIMARY KEY NOT NULL CHECK(consideration_id GLOB 'cover_consideration_[0-9a-f]*' AND length(consideration_id)=84), "
    "review_case_id TEXT NOT NULL REFERENCES review_cases(review_case_id), "
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "replay_digest TEXT NOT NULL CHECK(length(replay_digest)=64 AND replay_digest NOT GLOB '*[^0-9a-f]*'), "
    "document_digest TEXT NOT NULL CHECK(length(document_digest)=64 AND document_digest NOT GLOB '*[^0-9a-f]*'), "
    "supersedes_id TEXT REFERENCES cover_considerations(consideration_id), "
    "occurred_at INTEGER NOT NULL CHECK(occurred_at>=0), "
    "currentness_document TEXT NOT NULL CHECK(typeof(currentness_document)='text' AND length(CAST(currentness_document AS BLOB)) BETWEEN 4 AND 4096), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 12582912 AND json_valid(document) AND json_type(document,'$.report_document') IS NULL AND json_type(document,'$.report_document_digest') IS 'text' AND length(json_extract(document,'$.report_document_digest'))=64 AND json_extract(document,'$.report_document_digest') NOT GLOB '*[^0-9a-f]*'))"
)
# A case's automatic decisions find its cover comparisons by case; without
# this every Library row scanned every comparison in the library (#2116).
_COVER_CONSIDERATIONS_CASE_INDEX_SQL = (
    "CREATE INDEX cover_considerations_case "
    "ON cover_considerations(review_case_id,consideration_id)"
)
# Attention's live cover check reads a comparison's currentness alone; the
# primary key's autoindex would read the wide comparison row for it (#2116).
# `review_sql` names it with INDEXED BY, because the planner keeps the
# autoindex otherwise.
_COVER_CONSIDERATIONS_CURRENTNESS_INDEX_SQL = (
    "CREATE INDEX cover_considerations_currentness "
    "ON cover_considerations(consideration_id,currentness_document)"
)
_CURRENT_COVER_CONSIDERATIONS_SQL = (
    "CREATE TABLE current_cover_considerations ("
    "review_case_id TEXT PRIMARY KEY NOT NULL REFERENCES review_cases(review_case_id), "
    "consideration_id TEXT NOT NULL UNIQUE REFERENCES cover_considerations(consideration_id))"
)
_COVER_SELECTION_KEY_SQL = (
    "selection_id TEXT PRIMARY KEY NOT NULL CHECK(typeof(selection_id)='text' AND selection_id GLOB 'cover_selection_[0-9a-f]*' AND length(selection_id)=80), "
    "connection_name TEXT NOT NULL CHECK(typeof(connection_name)='text' AND length(CAST(connection_name AS BLOB)) BETWEEN 1 AND 128), "
    "library_name TEXT NOT NULL CHECK(typeof(library_name)='text' AND length(CAST(library_name AS BLOB)) BETWEEN 1 AND 128), "
    "item_id TEXT NOT NULL CHECK(typeof(item_id)='text' AND length(CAST(item_id AS BLOB)) BETWEEN 1 AND 512), "
)
_COVER_SELECTION_DOCUMENT_SQL = (
    "occurred_at INTEGER NOT NULL CHECK(typeof(occurred_at)='integer' AND occurred_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 131072), "
)
# The owner's cover choices are ledger (ADR-0108): the decision they record
# is owner authority, so the comparison and the selection they replaced are
# kept by id only, and the facts the taste profile counts a choice by are
# copied from the comparison as it read them when the owner chose.
_OWNER_COVER_SELECTIONS_SQL = (
    "CREATE TABLE owner_cover_selections ("
    + _COVER_SELECTION_KEY_SQL
    + "decision_id TEXT NOT NULL UNIQUE REFERENCES human_decisions(decision_id) CHECK(typeof(decision_id)='text' AND decision_id GLOB 'human_decision_[0-9a-f]*' AND length(decision_id)=79), "
    "consideration_id TEXT NOT NULL CHECK(typeof(consideration_id)='text' AND consideration_id GLOB 'cover_consideration_[0-9a-f]*' AND length(consideration_id)=84), "
    "supersedes_selection_id TEXT CHECK(supersedes_selection_id IS NULL OR (typeof(supersedes_selection_id)='text' AND supersedes_selection_id GLOB 'cover_selection_[0-9a-f]*' AND length(supersedes_selection_id)=80)), "
    + _COVER_SELECTION_DOCUMENT_SQL
    + "transport_sha256 TEXT CHECK(transport_sha256 IS NULL OR typeof(transport_sha256)='text'), "
    "width INTEGER CHECK(width IS NULL OR typeof(width)='integer'), "
    "height INTEGER CHECK(height IS NULL OR typeof(height)='integer'), "
    "offered_arts INTEGER CHECK(offered_arts IS NULL OR typeof(offered_arts)='integer'), "
    "report_format TEXT CHECK(report_format IS NULL OR typeof(report_format)='text'), "
    # Whether the answer took the cover over from Automatic: an automatic
    # cover decision on its case, or a record answer that already had
    # (ADR-0108, S9).
    "cover_took_over INTEGER NOT NULL CHECK(cover_took_over IN (0,1)), "
    f"CHECK((CASE WHEN json_valid(document) THEN json_extract(document,'$.schema_version')='{COVER_SELECTION_AUTHORITY_SCHEMA}' ELSE 0 END) IS 1), "
    "CHECK(supersedes_selection_id IS NULL OR supersedes_selection_id<>selection_id))"
)
_AUTOMATIC_COVER_SELECTIONS_SQL = (
    "CREATE TABLE automatic_cover_selections ("
    + _COVER_SELECTION_KEY_SQL
    + "decision_id TEXT NOT NULL UNIQUE CHECK(typeof(decision_id)='text' AND decision_id GLOB 'automatic_decision_[0-9a-f]*' AND length(decision_id)=83), "
    "consideration_id TEXT NOT NULL REFERENCES cover_considerations(consideration_id), "
    "supersedes_selection_id TEXT REFERENCES automatic_cover_selections(selection_id), "
    + _COVER_SELECTION_DOCUMENT_SQL
    + "CHECK((CASE WHEN json_valid(document) "
    "AND json_type(document,'$.decision_document')='text' "
    "THEN CASE WHEN json_valid(json_extract(document,'$.decision_document')) "
    f"THEN json_extract(json_extract(document,'$.decision_document'),'$.schema_version')='{COVER_AUTOMATIC_DECISION_SCHEMA}' "
    "ELSE 0 END ELSE 0 END) IS 1), "
    "CHECK(supersedes_selection_id IS NULL OR supersedes_selection_id<>selection_id))"
)
# A case's automatic decisions join its comparisons to their automatic
# selections; without this each one scanned every selection (#2116).
_AUTOMATIC_COVER_SELECTIONS_CONSIDERATION_INDEX_SQL = (
    "CREATE INDEX automatic_cover_selections_consideration "
    "ON automatic_cover_selections(consideration_id)"
)


def _cover_pointers_sql(kind: str) -> str:
    return (
        f"CREATE TABLE {kind}_cover_pointers ("
        "connection_name TEXT NOT NULL CHECK(typeof(connection_name)='text' AND length(CAST(connection_name AS BLOB)) BETWEEN 1 AND 128), "
        "library_name TEXT NOT NULL CHECK(typeof(library_name)='text' AND length(CAST(library_name AS BLOB)) BETWEEN 1 AND 128), "
        "item_id TEXT NOT NULL CHECK(typeof(item_id)='text' AND length(CAST(item_id AS BLOB)) BETWEEN 1 AND 512), "
        f"selection_id TEXT NOT NULL UNIQUE REFERENCES {kind}_cover_selections(selection_id), "
        "PRIMARY KEY(connection_name,library_name,item_id))"
    )


_COVER_POINTERS_SQL = {
    kind: _cover_pointers_sql(kind) for kind in ("owner", "automatic")
}
_COVER_SELECTION_TRIGGERS = (
    {
        f"{kind}_cover_selections_no_{operation}": (
            f"CREATE TRIGGER {kind}_cover_selections_no_{operation} BEFORE "
            f"{operation.upper()} ON {kind}_cover_selections BEGIN SELECT "
            "RAISE(ABORT, 'cover selection authorities are append-only'); END"
        )
        for kind in ("owner", "automatic")
        for operation in ("update", "delete")
    }
    | {
        f"{kind}_cover_pointers_validate_{operation}": (
            f"CREATE TRIGGER {kind}_cover_pointers_validate_{operation} BEFORE "
            f"{operation.upper()} ON {kind}_cover_pointers WHEN NOT EXISTS (SELECT 1 "
            f"FROM {kind}_cover_selections selection WHERE "
            "selection.selection_id=NEW.selection_id AND "
            "selection.connection_name=NEW.connection_name AND "
            "selection.library_name=NEW.library_name AND "
            "selection.item_id=NEW.item_id) BEGIN SELECT "
            "RAISE(ABORT, 'cover selection authority target disagrees'); END"
        )
        for kind in ("owner", "automatic")
        for operation in ("insert", "update")
    }
    | {
        # An owner's choice holds its work: Automatic never points at a cover
        # the owner's pointer already names (ADR-0108).
        f"automatic_cover_pointers_owner_{operation}": (
            f"CREATE TRIGGER automatic_cover_pointers_owner_{operation} BEFORE "
            f"{operation.upper()} ON automatic_cover_pointers WHEN EXISTS (SELECT 1 "
            "FROM owner_cover_pointers owner WHERE "
            "owner.connection_name=NEW.connection_name AND "
            "owner.library_name=NEW.library_name AND owner.item_id=NEW.item_id) "
            "BEGIN SELECT RAISE(ABORT, 'cover selection is the owner''s'); END"
        )
        for operation in ("insert", "update")
    }
)
_COVER_CONSIDERATION_EVENTS_SQL = (
    "CREATE TABLE cover_consideration_events ("
    "event_id TEXT PRIMARY KEY NOT NULL CHECK(event_id GLOB 'cover_consideration_event_[0-9a-f]*' AND length(event_id)=90), "
    "consideration_id TEXT NOT NULL REFERENCES cover_considerations(consideration_id), "
    "review_case_id TEXT NOT NULL REFERENCES review_cases(review_case_id), "
    "kind TEXT NOT NULL CHECK(kind IN ('automatic_prepared','owner_retry_prepared','superseded','selected','kept_incumbent','no_action','stale')), "
    "decision_id TEXT, occurred_at INTEGER NOT NULL CHECK(occurred_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 4096))"
)
# Whether a comparison is still current, and whether it already has an event
# of a kind, ask by comparison and kind; without this each scanned every
# cover event in the library (#2116).
_COVER_CONSIDERATION_EVENTS_CONSIDERATION_KIND_INDEX_SQL = (
    "CREATE INDEX cover_consideration_events_consideration_kind "
    "ON cover_consideration_events(consideration_id,kind)"
)
_COVER_CONSIDERATION_NO_UPDATE_SQL = "CREATE TRIGGER cover_considerations_no_update BEFORE UPDATE ON cover_considerations BEGIN SELECT RAISE(ABORT, 'cover considerations are append-only'); END"
_COVER_CONSIDERATION_NO_DELETE_SQL = "CREATE TRIGGER cover_considerations_no_delete BEFORE DELETE ON cover_considerations BEGIN SELECT RAISE(ABORT, 'cover considerations are append-only'); END"
_COVER_CONSIDERATION_EVENT_NO_UPDATE_SQL = "CREATE TRIGGER cover_consideration_events_no_update BEFORE UPDATE ON cover_consideration_events BEGIN SELECT RAISE(ABORT, 'cover consideration events are append-only'); END"
_COVER_CONSIDERATION_EVENT_NO_DELETE_SQL = "CREATE TRIGGER cover_consideration_events_no_delete BEFORE DELETE ON cover_consideration_events BEGIN SELECT RAISE(ABORT, 'cover consideration events are append-only'); END"
# An automatic decision decides its field only in the policy generation it was
# recorded under (ADR-0036). A case keeps its earlier generations' decisions as
# history, so a case, field and generation has at most one (#1573).
_AUTOMATIC_DECISIONS_SQL = (
    "CREATE TABLE automatic_decisions ("
    "decision_id TEXT PRIMARY KEY NOT NULL CHECK(decision_id GLOB 'automatic_decision_[0-9a-f]*' AND length(decision_id)=83), "
    "review_case_id TEXT NOT NULL REFERENCES review_cases(review_case_id), "
    "destination TEXT NOT NULL CHECK(length(destination) BETWEEN 1 AND 64), "
    "idempotency_digest TEXT NOT NULL UNIQUE CHECK(length(idempotency_digest)=64 AND idempotency_digest NOT GLOB '*[^0-9a-f]*'), "
    "occurred_at INTEGER NOT NULL CHECK(occurred_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 65536), "
    "policy_generation INTEGER NOT NULL CHECK(typeof(policy_generation)='integer' AND policy_generation>=1), "
    "CHECK((CASE WHEN json_valid(document) THEN json_extract(document,'$.policy_generation') IS policy_generation ELSE 0 END) IS 1), "
    "UNIQUE(review_case_id,destination,policy_generation))"
)
_AUTOMATIC_SAFETY_SQL = (
    "CREATE TABLE automatic_safety_state ("
    "singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1), "
    "paused INTEGER NOT NULL CHECK(paused IN (0,1)), "
    "global_suspension TEXT, category_suspensions_document TEXT NOT NULL, "
    "updated_at INTEGER NOT NULL CHECK(updated_at>=0))"
)
_FIELD_EFFECT_CONTROL_SQL = (
    "CREATE TABLE field_effect_control (singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1), "
    "paused INTEGER NOT NULL CHECK(paused IN (0,1)), updated_at INTEGER NOT NULL CHECK(updated_at>=0))"
)
# #1477, ADR-0104: the owner's book links. Append-only: each row is its own
# audit record, and the item's current link is its highest-sequence row
# unless that row withdrew it. The CHECKs are written per action and per
# source, so a later source widens them in its own clean rebuild.
_OWNER_LINK_IDENTITY_SQL = (
    "(scope='edition' AND medium='ebook' AND provider IN ('hardcover','open_library','google_books','inventaire') "
    "AND length(record_identity)=13 AND record_identity NOT GLOB '*[^0-9]*') "
    "OR (scope='recording' AND medium='audiobook' AND provider='audible_catalog' "
    "AND length(record_identity)=10 AND record_identity NOT GLOB '*[^0-9A-Z]*') "
    "OR (scope='work' AND provider='hardcover' AND length(record_identity) BETWEEN 1 AND 10 "
    "AND record_identity NOT GLOB '*[^0-9]*' AND record_identity NOT GLOB '0*') "
    "OR (scope='work' AND provider='open_library' AND length(record_identity) BETWEEN 11 AND 22 "
    "AND (record_identity GLOB '/works/OL[1-9]*W' OR record_identity GLOB '/books/OL[1-9]*M') "
    "AND substr(record_identity,10,length(record_identity)-10) NOT GLOB '*[^0-9]*') "
    "OR (scope='work' AND medium='ebook' AND provider='inventaire' AND ((record_identity GLOB 'wd:Q[1-9]*' "
    "AND length(record_identity)<=16 AND substr(record_identity,5) NOT GLOB '*[^0-9]*') "
    "OR (record_identity GLOB 'inv:*' AND length(record_identity)=36 AND substr(record_identity,5) NOT GLOB '*[^0-9a-f]*'))) "
    "OR (scope='work' AND medium='ebook' AND provider='google_books' AND length(record_identity)=13 "
    "AND record_identity NOT GLOB '*[^0-9]*') "
    "OR (scope='work' AND medium='audiobook' AND provider='audible_catalog' AND length(record_identity)=10 "
    "AND record_identity NOT GLOB '*[^0-9A-Z]*') "
    # #1478: a file link names an edition's ISBN-13 or a recording's ASIN and no source.
    "OR (provider IS NULL AND scope='edition' AND medium='ebook' AND length(record_identity)=13 "
    "AND record_identity NOT GLOB '*[^0-9]*') "
    "OR (provider IS NULL AND scope='recording' AND medium='audiobook' AND length(record_identity)=10 "
    "AND record_identity NOT GLOB '*[^0-9A-Z]*')"
)
_IMPORT_ID_CHECK = (
    "typeof(import_id)='text' AND length(import_id)=82 AND import_id GLOB 'identifier_import_*' "
    "AND substr(import_id,19) NOT GLOB '*[^0-9a-f]*'"
)
_IMPORT_COUNT = (
    "INTEGER NOT NULL CHECK(typeof({0})='integer' AND {0} BETWEEN 0 AND 5000)"
)
_IMPORT_COUNTS = (
    "already_linked",
    "no_item",
    "ambiguous",
    "invalid_identifier",
    "wrong_medium",
    "repeated",
    "conflicting",
    "unreadable",
)
# #1478: one identifiers file import, recorded with the links it made in one
# transaction. Its counts add up to the file's rows; nothing of the file
# itself is kept. Append-only: withdrawal is a `withdrawn` event.
_IDENTIFIER_IMPORTS_SQL = (
    "CREATE TABLE identifier_imports ("
    "import_id TEXT PRIMARY KEY NOT NULL CHECK(" + _IMPORT_ID_CHECK + "), "
    "connection_name TEXT NOT NULL CHECK(typeof(connection_name)='text' AND length(CAST(connection_name AS BLOB)) BETWEEN 1 AND 128), "
    "library_name TEXT NOT NULL CHECK(typeof(library_name)='text' AND length(CAST(library_name AS BLOB)) BETWEEN 1 AND 128), "
    "row_count INTEGER NOT NULL CHECK(typeof(row_count)='integer' AND row_count BETWEEN 1 AND 5000), "
    "will_link INTEGER NOT NULL CHECK(typeof(will_link)='integer' AND will_link BETWEEN 1 AND 5000), "
    + "".join(f"{name} {_IMPORT_COUNT.format(name)}, " for name in _IMPORT_COUNTS)
    + "actor TEXT NOT NULL CHECK(typeof(actor)='text' AND length(CAST(actor AS BLOB)) BETWEEN 1 AND 128), "
    "created_at INTEGER NOT NULL CHECK(typeof(created_at)='integer' AND created_at>=0), "
    "request_id TEXT NOT NULL UNIQUE CHECK(typeof(request_id)='text' AND length(CAST(request_id AS BLOB)) BETWEEN 16 AND 128), "
    "request_sha256 TEXT NOT NULL CHECK(typeof(request_sha256)='text' AND length(request_sha256)=64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'), "
    "preview_digest TEXT NOT NULL UNIQUE CHECK(typeof(preview_digest)='text' AND length(preview_digest)=64 AND preview_digest NOT GLOB '*[^0-9a-f]*'), "
    "CHECK(will_link+" + "+".join(_IMPORT_COUNTS) + "=row_count))"
)
_IDENTIFIER_IMPORT_EVENTS_SQL = (
    "CREATE TABLE identifier_import_events ("
    "event_id TEXT PRIMARY KEY NOT NULL CHECK(typeof(event_id)='text' AND length(event_id)=88 AND event_id GLOB 'identifier_import_event_*' AND substr(event_id,25) NOT GLOB '*[^0-9a-f]*'), "
    "import_id TEXT NOT NULL REFERENCES identifier_imports(import_id) CHECK("
    + _IMPORT_ID_CHECK
    + "), "
    "kind TEXT NOT NULL CHECK(kind IN ('imported','withdrawn')), "
    "occurred_at INTEGER NOT NULL CHECK(typeof(occurred_at)='integer' AND occurred_at>=0), "
    "actor TEXT NOT NULL CHECK(typeof(actor)='text' AND length(CAST(actor AS BLOB)) BETWEEN 1 AND 128), "
    "affected INTEGER NOT NULL CHECK(typeof(affected)='integer' AND affected BETWEEN 1 AND 5000), "
    "request_id TEXT NOT NULL UNIQUE CHECK(typeof(request_id)='text' AND length(CAST(request_id AS BLOB)) BETWEEN 16 AND 128), "
    "request_sha256 TEXT NOT NULL CHECK(typeof(request_sha256)='text' AND length(request_sha256)=64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'), "
    "UNIQUE(import_id,kind))"
)
_IDENTIFIER_IMPORT_NO_UPDATE_SQL = "CREATE TRIGGER identifier_imports_no_update BEFORE UPDATE ON identifier_imports BEGIN SELECT RAISE(ABORT, 'identifier imports are append-only'); END"
_IDENTIFIER_IMPORT_NO_DELETE_SQL = "CREATE TRIGGER identifier_imports_no_delete BEFORE DELETE ON identifier_imports BEGIN SELECT RAISE(ABORT, 'identifier imports are append-only'); END"
_IDENTIFIER_IMPORT_EVENT_NO_UPDATE_SQL = "CREATE TRIGGER identifier_import_events_no_update BEFORE UPDATE ON identifier_import_events BEGIN SELECT RAISE(ABORT, 'identifier import events are append-only'); END"
_IDENTIFIER_IMPORT_EVENT_NO_DELETE_SQL = "CREATE TRIGGER identifier_import_events_no_delete BEFORE DELETE ON identifier_import_events BEGIN SELECT RAISE(ABORT, 'identifier import events are append-only'); END"
_OWNER_LINKS_SQL = (
    "CREATE TABLE owner_links ("
    "link_row_id TEXT PRIMARY KEY NOT NULL CHECK(typeof(link_row_id)='text' AND link_row_id GLOB 'owner_link_[0-9a-f]*' AND length(link_row_id)=75 AND substr(link_row_id,12) NOT GLOB '*[^0-9a-f]*'), "
    "connection_name TEXT NOT NULL CHECK(typeof(connection_name)='text' AND length(CAST(connection_name AS BLOB)) BETWEEN 1 AND 128), "
    "library_name TEXT NOT NULL CHECK(typeof(library_name)='text' AND length(CAST(library_name AS BLOB)) BETWEEN 1 AND 128), "
    "item_id TEXT NOT NULL CHECK(typeof(item_id)='text' AND length(CAST(item_id AS BLOB)) BETWEEN 1 AND 512), "
    "sequence INTEGER NOT NULL CHECK(typeof(sequence)='integer' AND sequence>=1), "
    "action TEXT NOT NULL CHECK(action IN ('link','replace','withdraw')), "
    "source TEXT NOT NULL CHECK(source IN ('search','file')), "
    "medium TEXT NOT NULL CHECK(medium IN ('ebook','audiobook')), "
    "scope TEXT CHECK(scope IS NULL OR scope IN ('work','edition','recording')), "
    "provider TEXT CHECK(provider IS NULL OR provider IN ('hardcover','open_library','google_books','inventaire','audible_catalog')), "
    "record_identity TEXT CHECK(record_identity IS NULL OR typeof(record_identity)='text'), "
    "display_title TEXT CHECK(display_title IS NULL OR (typeof(display_title)='text' AND length(display_title) BETWEEN 1 AND 512)), "
    "display_creators TEXT CHECK(display_creators IS NULL OR (typeof(display_creators)='text' AND length(CAST(display_creators AS BLOB))<=65536 AND json_valid(display_creators) AND json_type(display_creators)='array' AND json_array_length(display_creators)<=10)), "
    "actor TEXT NOT NULL CHECK(typeof(actor)='text' AND length(CAST(actor AS BLOB)) BETWEEN 1 AND 128), "
    "occurred_at INTEGER NOT NULL CHECK(typeof(occurred_at)='integer' AND occurred_at>=0), "
    "request_id TEXT NOT NULL UNIQUE CHECK(typeof(request_id)='text' AND length(CAST(request_id AS BLOB)) BETWEEN 16 AND 128), "
    "request_sha256 TEXT NOT NULL CHECK(typeof(request_sha256)='text' AND length(request_sha256)=64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'), "
    "link_digest TEXT CHECK(link_digest IS NULL OR (typeof(link_digest)='text' AND length(link_digest)=64 AND link_digest NOT GLOB '*[^0-9a-f]*')), "
    "import_id TEXT REFERENCES identifier_imports(import_id) CHECK(import_id IS NULL OR ("
    + _IMPORT_ID_CHECK
    + ")), "
    "CHECK(action<>'withdraw' OR (scope IS NULL AND provider IS NULL AND record_identity IS NULL AND display_title IS NULL AND display_creators IS NULL AND link_digest IS NULL)), "
    "CHECK(action='withdraw' OR source<>'search' OR (scope IS NOT NULL AND provider IS NOT NULL AND record_identity IS NOT NULL AND display_title IS NOT NULL AND display_creators IS NOT NULL AND link_digest IS NOT NULL)), "
    "CHECK((source='file')=(import_id IS NOT NULL)), "
    "CHECK(source<>'file' OR action IN ('link','withdraw')), "
    "CHECK(action='withdraw' OR source<>'file' OR (scope IN ('edition','recording') AND provider IS NULL AND display_title IS NULL AND display_creators IS NULL AND record_identity IS NOT NULL AND link_digest IS NOT NULL)), "
    "CHECK(record_identity IS NULL OR " + _OWNER_LINK_IDENTITY_SQL + "), "
    "UNIQUE(connection_name,library_name,item_id,sequence))"
)
_OWNER_LINK_LATEST_ACTION_SQL = (
    "(SELECT latest.action FROM owner_links latest WHERE latest.connection_name=NEW.connection_name "
    "AND latest.library_name=NEW.library_name AND latest.item_id=NEW.item_id "
    "ORDER BY latest.sequence DESC LIMIT 1)"
)
_OWNER_LINK_SEQUENCE_SQL = (
    "CREATE TRIGGER owner_links_validate_insert BEFORE INSERT ON owner_links "
    "WHEN NEW.sequence IS NOT (SELECT COALESCE(MAX(prior.sequence),0)+1 FROM owner_links prior "
    "WHERE prior.connection_name=NEW.connection_name AND prior.library_name=NEW.library_name "
    "AND prior.item_id=NEW.item_id) "
    "OR (NEW.action='link' AND COALESCE("
    + _OWNER_LINK_LATEST_ACTION_SQL
    + ",'withdraw')<>'withdraw') "
    "OR (NEW.action<>'link' AND COALESCE("
    + _OWNER_LINK_LATEST_ACTION_SQL
    + ",'withdraw')='withdraw') "
    "BEGIN SELECT RAISE(ABORT, 'owner link does not follow the current link'); END"
)
_OWNER_LINK_NO_UPDATE_SQL = "CREATE TRIGGER owner_links_no_update BEFORE UPDATE ON owner_links BEGIN SELECT RAISE(ABORT, 'owner links are append-only'); END"
_OWNER_LINK_NO_DELETE_SQL = "CREATE TRIGGER owner_links_no_delete BEFORE DELETE ON owner_links BEGIN SELECT RAISE(ABORT, 'owner links are append-only'); END"
_OWNER_LINKS_IMPORT_INDEX_SQL = "CREATE INDEX owner_links_import ON owner_links(import_id) WHERE import_id IS NOT NULL"
_CURRENT_OWNER_LINKS_SQL = (
    "CREATE VIEW current_owner_links AS SELECT link.* FROM owner_links link "
    "WHERE link.action<>'withdraw' AND link.sequence=(SELECT MAX(other.sequence) "
    "FROM owner_links other WHERE other.connection_name=link.connection_name "
    "AND other.library_name=link.library_name AND other.item_id=link.item_id)"
)
# #1351, ADR-0103: the owner's one Library visit. `seen_*` is the boundary a
# work must lie past to be new, `shown_*` the furthest listing a device opened
# in the New lens, and `active_at` the server's clock at the last recorded use.
# One row, overwritten in place, created by the first use once a preparation
# has finished: no row means nothing is new.
_LIBRARY_VISIT_SQL = (
    "CREATE TABLE library_visit (singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1), "
    "seen_packages INTEGER NOT NULL CHECK(seen_packages>=0), "
    "seen_works INTEGER NOT NULL CHECK(seen_works>=0), "
    "seen_reports INTEGER NOT NULL CHECK(seen_reports>=0), "
    "shown_packages INTEGER NOT NULL CHECK(shown_packages>=seen_packages), "
    "shown_works INTEGER NOT NULL CHECK(shown_works>=seen_works), "
    "shown_reports INTEGER NOT NULL CHECK(shown_reports>=seen_reports), "
    "active_at INTEGER NOT NULL CHECK(active_at>=0))"
)
_FIELD_EFFECT_SUSPENSIONS_SQL = (
    "CREATE TABLE field_effect_suspensions ("
    "scope TEXT NOT NULL CHECK(scope IN ('connection','destination')), "
    "connection_name TEXT NOT NULL CHECK(length(connection_name) BETWEEN 1 AND 128), "
    "destination TEXT NOT NULL CHECK(length(destination)<=64 AND "
    "((scope='connection' AND destination='') OR (scope='destination' AND length(destination)>=1))), "
    "reason TEXT NOT NULL CHECK(reason IN ('connection_unavailable','insufficient_permission',"
    "'field_unavailable','unexpected_effect_behavior')), "
    "updated_at INTEGER NOT NULL CHECK(updated_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND "
    "length(CAST(document AS BLOB)) BETWEEN 2 AND 4096), "
    "PRIMARY KEY(scope,connection_name,destination))"
)
# How far along its holds each field Audiobookshelf answered unexpectedly is
# (#2188): the step sets how long the next hold lasts, survives the hold's
# lift, and goes when a write to the field is verified. Ledger.
FIELD_EFFECT_HOLD_STEPS_SQL = (
    "CREATE TABLE field_effect_hold_steps ("
    "connection_name TEXT NOT NULL CHECK(length(connection_name) BETWEEN 1 AND 128), "
    "destination TEXT NOT NULL CHECK(length(destination) BETWEEN 1 AND 64), "
    "step INTEGER NOT NULL CHECK(typeof(step)='integer' AND step BETWEEN 1 AND 6), "
    "written INTEGER NOT NULL CHECK(written IN (0,1)), "
    "updated_at INTEGER NOT NULL CHECK(typeof(updated_at)='integer' AND updated_at>=0), "
    "PRIMARY KEY(connection_name,destination)) WITHOUT ROWID"
)
_FIELD_EFFECT_AUTHORITIES_SQL = (
    "CREATE TABLE field_effect_authorities ("
    "decision_id TEXT PRIMARY KEY NOT NULL, current INTEGER NOT NULL CHECK(current IN (0,1)), "
    "updated_at INTEGER NOT NULL CHECK(updated_at>=0), document TEXT NOT NULL "
    "CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 4096))"
)
_FIELD_EFFECT_CONSENTS_SQL = (
    "CREATE TABLE field_effect_consents ("
    "consent_id TEXT PRIMARY KEY NOT NULL CHECK(consent_id GLOB 'effect_consent_[0-9a-f]*' AND length(consent_id)=79), "
    "current INTEGER NOT NULL CHECK(current IN (0,1)), updated_at INTEGER NOT NULL CHECK(updated_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 4096))"
)
# The Audiobookshelf library each library's write permission was given for
# (ADR-0039, #2418): set when the owner grants it, or at the first start
# (or write) after an upgrade from a build that kept none. Permission reads as lapsed
# while Settings names another library id. Ledger.
FIELD_EFFECT_CONSENT_LIBRARIES_SQL = (
    "CREATE TABLE field_effect_consent_libraries ("
    "connection_name TEXT NOT NULL CHECK(length(connection_name) BETWEEN 1 AND 128), "
    "library_name TEXT NOT NULL CHECK(length(library_name) BETWEEN 1 AND 128), "
    "library_id TEXT CHECK(library_id IS NULL OR (typeof(library_id)='text' AND length(library_id) BETWEEN 1 AND 128)), "
    "bound_at INTEGER NOT NULL CHECK(typeof(bound_at)='integer' AND bound_at>=0), "
    "PRIMARY KEY(connection_name,library_name)) WITHOUT ROWID"
)
_FIELD_EFFECTS_SQL = (
    "CREATE TABLE field_effects ("
    "plan_id TEXT PRIMARY KEY NOT NULL CHECK(plan_id GLOB 'effect_plan_[0-9a-f]*' AND length(plan_id)=76), "
    "decision_id TEXT NOT NULL, connection_name TEXT NOT NULL, library_name TEXT NOT NULL, "
    "work_id TEXT NOT NULL, destination TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN "
    "('planned','claimed','applying','reconciling','retryable','verified','stale','superseded','abandoned')), "
    "attempt INTEGER NOT NULL CHECK(attempt BETWEEN 0 AND 3), updated_at INTEGER NOT NULL CHECK(updated_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 131072), "
    "display_title TEXT CHECK(display_title IS NULL OR typeof(display_title)='text'), "
    # An owner plan's authors, for its author label; Automatic's keep none.
    "display_authors TEXT CHECK(display_authors IS NULL OR (typeof(display_authors)='text' AND json_valid(display_authors) AND json_type(display_authors)='array')))"
)
# Pending, revocation, replacement, history and override reads ask which effects
# name a decision as their own authority or as their subtitle companion's;
# without these each such read scanned every effect (#1204). The companion arm
# compares this CAST, which a statement must use exactly for the planner to
# choose the index. Against a TEXT-affinity column it is the conversion a bare
# json_extract already received; against a bound parameter (revocation,
# replacement) it differs only for the text of a number a companion holds (a
# boolean extracts as 1 or 0), which no decision id can be. Every authority id
# carries the human_decision_ or automatic_decision_ prefix: the human,
# automatic and description decision domain types derive and validate it, and
# the human_decisions, automatic_decisions and both cover selection tables'
# GLOB checks enforce it.
_FIELD_EFFECT_COMPANION_DECISION_SQL = "CAST(json_extract(document,'$.plan.subtitle_companion.authority.decision_id') AS TEXT)"
_FIELD_EFFECTS_DECISION_INDEX_SQL = (
    "CREATE INDEX field_effects_decision ON field_effects(decision_id)"
)
_FIELD_EFFECTS_COMPANION_DECISION_INDEX_SQL = (
    "CREATE INDEX field_effects_companion_decision ON field_effects("
    + _FIELD_EFFECT_COMPANION_DECISION_SQL
    + ") WHERE "
    + _FIELD_EFFECT_COMPANION_DECISION_SQL
    + " IS NOT NULL"
)
# Automatic authority decides and writes only in the Automatic posture. An
# automatic decision recorded there stays on its case when the owner leaves
# Automatic, and leaving Automatic with the policy unchanged admits that same
# case again (#1568), so its field, cover or description decision waits until
# the owner confirms Automatic again. Owner decisions are never gated on
# posture.
_AUTOMATIC_POSTURE_SQL = (
    "EXISTS (SELECT 1 FROM metadata_policy_state "
    "WHERE singleton=1 AND posture='" + AUTOMATIC_POSTURE + "')"
)


def _resume_offer_sql(case: str, destination: str) -> str:
    """Whether the field of the current case offers Resume automatic handling
    (C0 `resume_offer`, S11 as D4 amends it): the record holds an unpinned
    answer for the field of the case's book, Automatic is on, and the field
    is Automatic: the case's policy sets it to Automatic, or, for the
    description, the owner's Automatic description advice setting is on and
    the active policy sets Description to Automatic, which is what admits
    Automatic's description (C2b-13; the #2354 amendment of ADR-0115). A pause, a
    suspension or a stale qualification does not hide it: the request waits
    for a scan that succeeds, and every write still checks them. A cover
    offers Resume by its own `cover_automatic_held` mark instead (ADR-0108).
    The posture term is read when this is called, so the site check can
    bypass it."""
    return (
        "(EXISTS ("
        + case_record_sql(case, destination)
        + " AND record.pin_fingerprint IS NULL) AND "
        + _AUTOMATIC_POSTURE_SQL
        + f" AND CASE WHEN {destination}='description' THEN "
        + _DESCRIPTION_AUTOMATIC_APPLICATION_SQL
        + " AND "
        + _description_field_automatic_sql(case)
        + " ELSE EXISTS (SELECT 1 FROM shadow_outcome_field_facts offered "
        f"WHERE offered.review_case_id={case} AND offered.destination={destination} "
        "AND offered.automatic_destination=1) END)"
    )


# Whether the owner's Automatic description advice setting is on, as
# `SQLiteDescriptionAdviceRepository.current_settings` reads it: the saved
# owner settings, or before any are saved the settings the store was bound
# with, which it registers as `ml_description_automatic_application`.
_DESCRIPTION_AUTOMATIC_APPLICATION_SQL = (
    "COALESCE((SELECT COALESCE(json_extract(settings.document,"
    "'$.description_advice.automatic_application'),0) FROM owner_settings settings "
    "WHERE settings.singleton=1),ml_description_automatic_application())=1"
)


def _same_policy_retirement_sql(connection: str, library: str, item: str) -> str:
    """Whether the active generation reactivated the unchanged policy over a work.

    Reactivating the unchanged policy, as leaving Automatic does, retires each
    current case only for the same case to return (#1568). It adds a cohort item
    only for work that had a current case, so this holds for a work retired by
    the active generation, and not for one still retired by an earlier change of
    policy. The arguments are SQL expressions naming the work.
    """
    return (
        "EXISTS (SELECT 1 FROM metadata_policy_state policy_state "
        "JOIN metadata_policy_transitions reactivation "
        "ON reactivation.generation=policy_state.generation "
        "AND reactivation.from_policy_id=reactivation.to_policy_id "
        "JOIN metadata_policy_transition_items cohort "
        "ON cohort.transition_id=reactivation.transition_id "
        f"AND cohort.connection_name={connection} "
        f"AND cohort.library_name={library} AND cohort.item_id={item} "
        "WHERE policy_state.singleton=1)"
    )


# A ready effect whose authority is withdrawn only for now waits: it is not
# selected, and applying it defers without consuming it. An automatic effect
# waits outside the Automatic posture, and an owner effect waits while the
# reactivation of an unchanged policy has retired its case and preparation has
# not admitted it again. Once the posture or case returns, the ordinary guards
# decide it, so an effect of an earlier generation still goes stale (#1568).
# A malformed or origin-less document is never deferred, so the readers that
# validate it refuse it as before. CASE guards json_extract, which SQLite's AND
# may evaluate on a malformed document, and COALESCE keeps it two-valued.
# A ready effect also waits while another effect on the same field may still
# be reaching the service: a decision of a later generation never writes over
# an earlier generation's unreconciled request (#1573).
_FIELD_EFFECT_TARGET_BUSY_SQL = (
    "EXISTS (SELECT 1 FROM field_effects busy "
    "WHERE busy.connection_name=effect.connection_name "
    "AND busy.library_name=effect.library_name AND busy.work_id=effect.work_id "
    "AND busy.destination=effect.destination AND busy.plan_id<>effect.plan_id "
    "AND busy.state IN ('claimed','applying','reconciling'))"
)


# An owner's field choice on a case still reconciled at another Book matching
# level waits for the check, which may ask the field again (#1355, S10). So does
# an automatic description, genre list or series, which the level may have filled
# (#2899). Covers and every other automatic effect never wait on it.
_LEVEL_CHECKED_DESTINATIONS_SQL = (
    "('title','subtitle','authors','description','genres','tags','series')"
)
_LEVEL_FILLED_DESTINATIONS_SQL = "('description','genres','series')"
_UNRECONCILED_EFFECT_SQL = (
    "(CASE json_extract(effect.document,'$.plan.authority.origin') "
    "WHEN 'human' THEN effect.destination IN "
    + _LEVEL_CHECKED_DESTINATIONS_SQL
    + " WHEN 'automatic_policy' THEN effect.destination IN "
    + _LEVEL_FILLED_DESTINATIONS_SQL
    + " ELSE 0 END AND "
    + _unchecked_effect_case_sql(
        "json_extract(effect.document,'$.plan.authority.review_case_id')"
    )
    + ")"
)


def _link_unread_case_sql(case: str) -> str:
    """Whether case `case` is its work's current case and its report has not
    read the item's current book link (#2246): `owner_link_bound`'s rule, over
    the item's latest link row, whose digest is NULL once withdrawn. An item
    never linked has no row, so its report is not read. A case its work has
    left never waits, so the ordinary guards end its effects."""
    return (
        "EXISTS (SELECT 1 FROM current_review_case_lineages unread "
        "CROSS JOIN owner_links link ON link.connection_name=unread.connection_name "
        "AND link.library_name=unread.library_name AND link.item_id=unread.item_id "
        "AND link.sequence=(SELECT MAX(latest.sequence) FROM owner_links latest "
        "WHERE latest.connection_name=unread.connection_name "
        "AND latest.library_name=unread.library_name "
        "AND latest.item_id=unread.item_id) "
        "CROSS JOIN review_cases unread_case "
        "ON unread_case.review_case_id=unread.review_case_id "
        "CROSS JOIN metadata_reports report ON report.report_id=unread_case.report_id "
        f"WHERE unread.review_case_id={case} AND ("
        "json_extract(report.document,'$.owner_link.digest') IS NOT link.link_digest "
        "OR COALESCE(json_extract(report.document,"
        "'$.owner_link.runtime_confirmed'),0)<>"
        "(link.scope IS 'recording' AND link.provider IS NOT NULL)))"
    )


# An effect waits while its case has not read the work's current book link
# (#2246). An owner's choice waits too: without 'human' below, only what
# Automatic decided would.
_LINK_UNREAD_EFFECT_SQL = (
    "(json_extract(effect.document,'$.plan.authority.origin') "
    "IN ('automatic_policy','human') AND "
    + _link_unread_case_sql(
        "json_extract(effect.document,'$.plan.authority.review_case_id')"
    )
    + ")"
)


def _reading_replaced_case_sql(case: str) -> str:
    """Whether case `case` is its work's current case and no longer stands on
    the work's current report (#2325): the work was read again, and
    preparation has not yet admitted the new report. Admission ends it: the
    work leaves the case, and the ordinary guards end its effects. So does
    the earlier report becoming current again."""
    return (
        "EXISTS (SELECT 1 FROM current_review_case_lineages replaced "
        "CROSS JOIN current_metadata_report_lineages reading "
        "ON reading.connection_name=replaced.connection_name "
        "AND reading.library_name=replaced.library_name "
        "AND reading.item_id=replaced.item_id "
        f"WHERE replaced.review_case_id={case} "
        "AND reading.report_id<>replaced.report_id)"
    )


# A change Automatic decided waits while its case no longer stands on the
# work's current report (#2325): it was decided from evidence a newer reading
# has replaced. An owner's choice is not gated on it.
_READING_REPLACED_EFFECT_SQL = (
    "(json_extract(effect.document,'$.plan.authority.origin')='automatic_policy' "
    "AND "
    + _reading_replaced_case_sql(
        "json_extract(effect.document,'$.plan.authority.review_case_id')"
    )
    + ")"
)
# A stopped write also waits, without a round, while its work has not been
# read with the current book link: its claim would wait the same way, and the
# next reading replaces its case (#2245, #2246). Revival, a restored
# permission and the retrying count read this, and Activity's note says so.
_STOPPED_WRITE_WAITING_SQL = (
    "(" + _STOPPED_WRITE_BLOCKED_SQL + " OR " + _LINK_UNREAD_EFFECT_SQL + ")"
)
# A ready effect also waits while its field, or its paired subtitle, is held
# after an unexpected answer: the hold lifts once its step's time has passed,
# so the effect is decided then rather than going stale now (#2188).
_FIELD_EFFECT_HELD_SQL = (
    "EXISTS (SELECT 1 FROM field_effect_suspensions held "
    "WHERE held.connection_name=effect.connection_name "
    "AND held.reason='unexpected_effect_behavior' "
    "AND (held.destination=effect.destination OR (held.destination='subtitle' "
    "AND json_extract(effect.document,'$.plan.subtitle_companion') IS NOT NULL)))"
)
_EFFECT_ORIGIN_SQL = "json_extract(effect.document,'$.plan.authority.origin')"
_EFFECT_CASE_SQL = "json_extract(effect.document,'$.plan.authority.review_case_id')"


def _case_retired_sql(case: str) -> str:
    """Whether owner case `case` was retired by the reactivation of an
    unchanged policy and preparation has not admitted its work again."""
    return (
        "EXISTS (SELECT 1 FROM current_review_case_lineages awaiting "
        "JOIN review_case_transitions retirement "
        "ON retirement.transition_id=awaiting.transition_id "
        "AND retirement.actor='policy-activation-v1' "
        f"AND retirement.from_review_case_id={case} "
        "WHERE awaiting.connection_name=effect.connection_name "
        "AND awaiting.library_name=effect.library_name "
        "AND awaiting.item_id=effect.work_id AND awaiting.review_case_id IS NULL "
        "AND "
        + _same_policy_retirement_sql(
            "awaiting.connection_name", "awaiting.library_name", "awaiting.item_id"
        )
        + ")"
    )


_AUTOMATIC_EFFECT_WAITS_SQL = (
    "(NOT " + _AUTOMATIC_POSTURE_SQL + " OR " + _AUTOMATIC_EFFECT_HELD_SQL + ")"
)
# Each wait as it reads on its own, origin included.
_FIELD_EFFECT_AUTHORITY_WAITS_SQL = (
    "("
    + _EFFECT_ORIGIN_SQL
    + "='automatic_policy' AND "
    + _AUTOMATIC_EFFECT_WAITS_SQL
    + ") OR ("
    + _EFFECT_ORIGIN_SQL
    + "='human' AND "
    + _case_retired_sql(_EFFECT_CASE_SQL)
    + ") OR "
    + _UNRECONCILED_EFFECT_SQL
    + " OR "
    + _LINK_UNREAD_EFFECT_SQL
    + " OR "
    + _READING_REPLACED_EFFECT_SQL
)
# An automatic plan waits, unclaimed, while Automatic is off, or is paused
# or suspended for its decision, as the claim would refuse it: selection
# passes it by, so the next ready plan, the owner's own included, goes out
# (#2338).
#
# The waits above read the origin once (#2709). Each of them starts by reading
# it, and each read parses the whole document again, which SQLite before 3.45
# does every time. For either origin its branch holds the waits that origin's
# guards admit, in the same order; any other origin, or none, takes them all as
# written. Every wait is true or false there, so the value is the same for
# every row. SQLite before 3.46 evaluated both sides of AND and OR, so the old
# form also ran the other origin's subqueries, as newer SQLite does not; that
# changes an answer only on a store whose safety row's category suspensions
# are not JSON, which no write makes, and which newer SQLite already answered.
_FIELD_EFFECT_DEFERRED_SQL = (
    "(CASE WHEN json_valid(effect.document) THEN COALESCE((CASE "
    + _EFFECT_ORIGIN_SQL
    + " WHEN 'automatic_policy' THEN ("
    + _AUTOMATIC_EFFECT_WAITS_SQL
    + " OR (effect.destination IN "
    + _LEVEL_FILLED_DESTINATIONS_SQL
    + " AND "
    + _unchecked_effect_case_sql(_EFFECT_CASE_SQL)
    + ") OR "
    + _link_unread_case_sql(_EFFECT_CASE_SQL)
    + " OR "
    + _reading_replaced_case_sql(_EFFECT_CASE_SQL)
    + ") WHEN 'human' THEN ("
    + _case_retired_sql(_EFFECT_CASE_SQL)
    + " OR (effect.destination IN "
    + _LEVEL_CHECKED_DESTINATIONS_SQL
    + " AND "
    + _unchecked_effect_case_sql(_EFFECT_CASE_SQL)
    + ") OR "
    + _link_unread_case_sql(_EFFECT_CASE_SQL)
    + ") ELSE ("
    + _FIELD_EFFECT_AUTHORITY_WAITS_SQL
    + ") END OR "
    + _FIELD_EFFECT_HELD_SQL
    + "),0) ELSE 0 END OR "
    + _FIELD_EFFECT_TARGET_BUSY_SQL
    + ")"
)

# The scheduler's claim, the Activity page's waiting effect and description
# advice's target check read only live or one target's effects, but scanned
# every effect ever recorded. A partial index serves only a statement whose
# state list is written exactly as its WHERE clause's, so each statement uses
# the list below; a plain state index would not do, as without statistics the
# planner prefers it for the verified authority lookups and walks every
# verified effect (#1204).
_FIELD_EFFECT_READY_STATES_SQL = "('planned','retryable')"
_FIELD_EFFECT_WAITING_STATES_SQL = (
    "('planned','claimed','applying','reconciling','retryable')"
)
# The effects that are not waiting for their authority to return. Activity
# counts and names only these as ready or in progress: a deferred effect
# cannot write now, so it is never presented as about to (#1568).
_FIELD_EFFECT_NOT_DEFERRED_SQL = (
    "NOT (effect.state IN "
    + _FIELD_EFFECT_READY_STATES_SQL
    + " AND "
    + _FIELD_EFFECT_DEFERRED_SQL
    + ")"
)
# Whether an effect waits for its work to be prepared again, for its current
# book link or its newer reading, and for nothing of Automatic's (#2260).
_AWAITS_PREPARATION_SQL = (
    "(CASE WHEN json_valid(effect.document) THEN ("
    + _LINK_UNREAD_EFFECT_SQL
    + " OR "
    + _READING_REPLACED_EFFECT_SQL
    + ") AND NOT ("
    + _EFFECT_ORIGIN_SQL
    + "='automatic_policy' AND "
    + _AUTOMATIC_EFFECT_WAITS_SQL
    + ") ELSE 0 END)"
)
_FIELD_EFFECTS_READY_INDEX_SQL = (
    "CREATE INDEX field_effects_ready ON field_effects(updated_at,plan_id) "
    "WHERE state IN " + _FIELD_EFFECT_READY_STATES_SQL
)
_FIELD_EFFECTS_WAITING_INDEX_SQL = (
    "CREATE INDEX field_effects_waiting ON field_effects(updated_at,plan_id) "
    "WHERE state IN " + _FIELD_EFFECT_WAITING_STATES_SQL
)
_FIELD_EFFECTS_TARGET_INDEX_SQL = (
    "CREATE INDEX field_effects_target ON field_effects("
    "connection_name,library_name,work_id,destination)"
)
_FIELD_EFFECT_NO_CHANGES_SQL = (
    "CREATE TABLE field_effect_no_changes ("
    "decision_id TEXT PRIMARY KEY NOT NULL, "
    "review_case_id TEXT NOT NULL CHECK(review_case_id GLOB 'review_case_[0-9a-f]*' AND length(review_case_id)=76), report_id TEXT NOT NULL CHECK(report_id GLOB 'report_[0-9a-f]*' AND length(report_id)=71), "
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, work_id TEXT NOT NULL, destination TEXT NOT NULL, "
    "target_fingerprint TEXT NOT NULL, target_version TEXT NOT NULL, origin TEXT NOT NULL CHECK(origin IN ('human','automatic_policy')), "
    "occurred_at INTEGER NOT NULL CHECK(occurred_at>=0), event_id TEXT NOT NULL UNIQUE, "
    "display_title TEXT CHECK(display_title IS NULL OR typeof(display_title)='text'), "
    # The owner's row keeps its authors for its author label; Automatic's
    # keeps none.
    "display_authors TEXT CHECK(display_authors IS NULL OR (origin='human' AND typeof(display_authors)='text' AND json_valid(display_authors) AND json_type(display_authors)='array')), "
    # Automatic's row keeps the value it kept, as JSON; the owner's keeps
    # none, as its decision holds it.
    "kept_value_document TEXT CHECK(kept_value_document IS NULL OR (origin='automatic_policy' AND typeof(kept_value_document)='text' AND json_valid(kept_value_document)))) WITHOUT ROWID"
)
_FIELD_EFFECT_ACTIONS_SQL = (
    "CREATE TABLE field_effect_actions ("
    "action_id TEXT PRIMARY KEY NOT NULL CHECK(action_id GLOB 'effect_action_[0-9a-f]*' AND length(action_id)=78), "
    "plan_id TEXT NOT NULL REFERENCES field_effects(plan_id), "
    "kind TEXT NOT NULL CHECK(kind IN ('targeted_read','forward_reevaluation')), "
    "state TEXT NOT NULL CHECK(state IN ('pending','claimed','completed')), "
    "attempt INTEGER NOT NULL CHECK(attempt BETWEEN 0 AND 3), updated_at INTEGER NOT NULL CHECK(updated_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 8192), "
    "UNIQUE(plan_id,kind))"
)
_FIELD_EFFECT_CLEANUPS_SQL = (
    "CREATE TABLE field_effect_cleanups ("
    "plan_id TEXT PRIMARY KEY NOT NULL REFERENCES field_effects(plan_id), "
    "state TEXT NOT NULL CHECK(state IN ('pending','completed')), "
    "attempt INTEGER NOT NULL CHECK(attempt BETWEEN 0 AND 3), updated_at INTEGER NOT NULL CHECK(updated_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 4096))"
)
# An automatic cover write that replaces a populated cover binds the original
# it keeps for Put back to its plan before the write; the row never changes
# (#1363, ADR-0093). A plan that ends unverified owes the removal below.
_RETAINED_COVER_BINDINGS_SQL = (
    "CREATE TABLE retained_cover_bindings ("
    "plan_id TEXT PRIMARY KEY NOT NULL REFERENCES field_effects(plan_id), "
    "decision_id TEXT NOT NULL, connection_name TEXT NOT NULL, "
    "library_name TEXT NOT NULL, work_id TEXT NOT NULL, "
    "original_digest TEXT NOT NULL CHECK(length(original_digest)=64 "
    "AND original_digest NOT GLOB '*[^0-9a-f]*'), "
    "byte_count INTEGER NOT NULL CHECK(byte_count BETWEEN 1 AND 8388608), "
    "retained_at INTEGER NOT NULL CHECK(retained_at>=0)) WITHOUT ROWID"
)
_RETAINED_COVER_BINDINGS_TARGET_INDEX_SQL = (
    "CREATE INDEX retained_cover_bindings_target ON retained_cover_bindings("
    "connection_name,library_name,work_id)"
)
_RETAINED_COVER_BINDINGS_DIGEST_INDEX_SQL = (
    "CREATE INDEX retained_cover_bindings_digest "
    "ON retained_cover_bindings(original_digest)"
)
_RETAINED_COVER_BINDING_NO_UPDATE_SQL = "CREATE TRIGGER retained_cover_bindings_no_update BEFORE UPDATE ON retained_cover_bindings BEGIN SELECT RAISE(ABORT, 'retained cover bindings are append-only'); END"
_RETAINED_COVER_BINDING_NO_DELETE_SQL = "CREATE TRIGGER retained_cover_bindings_no_delete BEFORE DELETE ON retained_cover_bindings BEGIN SELECT RAISE(ABORT, 'retained cover bindings are append-only'); END"
_RETAINED_COVER_REMOVALS_SQL = (
    "CREATE TABLE retained_cover_removals ("
    "plan_id TEXT PRIMARY KEY NOT NULL REFERENCES retained_cover_bindings(plan_id), "
    "reason TEXT NOT NULL CHECK(reason IN ('unverified','released')), "
    "state TEXT NOT NULL CHECK(state IN ('pending','completed')), "
    "attempt INTEGER NOT NULL CHECK(attempt BETWEEN 0 AND 3), "
    "updated_at INTEGER NOT NULL CHECK(updated_at>=0)) WITHOUT ROWID"
)
# The order verified switches joined the bounded list: a clock tick cannot
# order switches verified in the same second, so each gets the next sequence.
_RETAINED_COVER_LISTINGS_SQL = (
    "CREATE TABLE retained_cover_listings ("
    "plan_id TEXT PRIMARY KEY NOT NULL REFERENCES retained_cover_bindings(plan_id), "
    "sequence INTEGER NOT NULL UNIQUE CHECK(sequence>=1)) WITHOUT ROWID"
)
_RETAINED_COVER_LISTING_NO_UPDATE_SQL = "CREATE TRIGGER retained_cover_listings_no_update BEFORE UPDATE ON retained_cover_listings BEGIN SELECT RAISE(ABORT, 'retained cover listings are append-only'); END"
_RETAINED_COVER_LISTING_NO_DELETE_SQL = "CREATE TRIGGER retained_cover_listings_no_delete BEFORE DELETE ON retained_cover_listings BEGIN SELECT RAISE(ABORT, 'retained cover listings are append-only'); END"
_FIELD_EFFECT_EVENTS_SQL = (
    "CREATE TABLE field_effect_events ("
    "event_id TEXT PRIMARY KEY NOT NULL CHECK(event_id GLOB 'effect_event_[0-9a-f]*' AND length(event_id)=77), "
    "plan_id TEXT NOT NULL REFERENCES field_effects(plan_id), sequence INTEGER NOT NULL CHECK(sequence>=1), "
    "kind TEXT NOT NULL CHECK(kind IN ('planned','claimed','applying','reconciling','retryable','verified','stale','superseded','abandoned')), "
    "occurred_at INTEGER NOT NULL CHECK(occurred_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 131072), "
    "UNIQUE(plan_id,sequence))"
)
_FIELD_EFFECT_EVENT_NO_UPDATE_SQL = "CREATE TRIGGER field_effect_events_no_update BEFORE UPDATE ON field_effect_events BEGIN SELECT RAISE(ABORT, 'field effect events are append-only'); END"
_FIELD_EFFECT_EVENT_NO_DELETE_SQL = "CREATE TRIGGER field_effect_events_no_delete BEFORE DELETE ON field_effect_events BEGIN SELECT RAISE(ABORT, 'field effect events are append-only'); END"
_FIELD_EFFECT_NO_CHANGE_NO_UPDATE_SQL = "CREATE TRIGGER field_effect_no_changes_no_update BEFORE UPDATE ON field_effect_no_changes BEGIN SELECT RAISE(ABORT, 'field effect no-change facts are append-only'); END"
_FIELD_EFFECT_NO_CHANGE_NO_DELETE_SQL = "CREATE TRIGGER field_effect_no_changes_no_delete BEFORE DELETE ON field_effect_no_changes BEGIN SELECT RAISE(ABORT, 'field effect no-change facts are append-only'); END"


_SHADOW_DECISION_OUTCOMES_SQL = (
    "CREATE TABLE shadow_decision_outcomes ("
    "outcome_set_id TEXT PRIMARY KEY NOT NULL CHECK(outcome_set_id GLOB 'shadow_outcome_set_[0-9a-f]*' AND length(outcome_set_id)=83), "
    "review_case_id TEXT NOT NULL REFERENCES review_cases(review_case_id), "
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    "proposal_set_id TEXT NOT NULL REFERENCES proposal_sets(proposal_set_id), "
    "resolved_policy_id TEXT NOT NULL CHECK(resolved_policy_id GLOB 'resolved_policy_[0-9a-f]*' AND length(resolved_policy_id)=80), "
    "source_decision_set_id TEXT NOT NULL, evaluated_at INTEGER NOT NULL CHECK(evaluated_at>=0), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 1048576 "
    f"AND json_extract(document,'$.schema_version')='{SHADOW_OUTCOME_SCHEMA}' "
    f"AND json_extract(document,'$.decision_policy_version') IS '{DECISION_POLICY_VERSION}' "
    f"AND json_extract(document,'$.decision_policy_sha256') IS '{DECISION_POLICY_SHA256}'))"
)
_SHADOW_OUTCOME_FIELD_FACTS_SQL = (
    "CREATE TABLE shadow_outcome_field_facts ("
    "outcome_set_id TEXT NOT NULL REFERENCES shadow_decision_outcomes(outcome_set_id), "
    "review_case_id TEXT NOT NULL REFERENCES review_cases(review_case_id), "
    "destination TEXT NOT NULL, disposition TEXT NOT NULL, "
    "automatic_destination INTEGER NOT NULL "
    "CHECK(automatic_destination IN (0,1)), policy_category TEXT, "
    "PRIMARY KEY(outcome_set_id,destination)) WITHOUT ROWID"
)
_SHADOW_OUTCOME_FIELD_FACTS_CASE_INDEX_SQL = (
    "CREATE INDEX shadow_outcome_field_facts_case "
    "ON shadow_outcome_field_facts(review_case_id,destination,disposition)"
)
_SHADOW_OUTCOME_FIELD_FACT_VALUES_SQL = (
    "json_extract(outcome.value,'$.destination'),"
    "json_extract(outcome.value,'$.disposition'),"
    "CASE WHEN json_extract(outcome.value,'$.policy_destination')='automatic' "
    "THEN 1 ELSE 0 END,json_extract(outcome.value,'$.policy_category')"
)
_SHADOW_OUTCOME_FIELD_FACTS_INSERT_SQL = (
    "CREATE TRIGGER shadow_outcomes_project_field_facts AFTER INSERT ON shadow_decision_outcomes "
    "BEGIN INSERT INTO shadow_outcome_field_facts("
    "outcome_set_id,review_case_id,destination,disposition,"
    "automatic_destination,policy_category) SELECT NEW.outcome_set_id,NEW.review_case_id,"
    + _SHADOW_OUTCOME_FIELD_FACT_VALUES_SQL
    + " "
    "FROM json_each(NEW.document,'$.outcomes') outcome; END"
)
_SHADOW_DECISION_OUTCOMES_CASE_HISTORY_INDEX_SQL = (
    "CREATE INDEX shadow_decision_outcomes_case_history "
    "ON shadow_decision_outcomes(review_case_id,evaluated_at DESC,outcome_set_id DESC)"
)
_NO_UPDATE_SQL = (
    "CREATE TRIGGER metadata_reports_no_update BEFORE UPDATE ON metadata_reports "
    "BEGIN SELECT RAISE(ABORT, 'metadata reports are append-only'); END"
)
_NO_DELETE_SQL = (
    "CREATE TRIGGER metadata_reports_no_delete BEFORE DELETE ON metadata_reports "
    "BEGIN SELECT RAISE(ABORT, 'metadata reports are append-only'); END"
)
_COVER_NO_UPDATE_SQL = (
    "CREATE TRIGGER metadata_report_cover_references_no_update BEFORE UPDATE ON metadata_report_cover_references "
    "BEGIN SELECT RAISE(ABORT, 'metadata report cover references are append-only'); END"
)
_COVER_NO_DELETE_SQL = (
    "CREATE TRIGGER metadata_report_cover_references_no_delete BEFORE DELETE ON metadata_report_cover_references "
    "BEGIN SELECT RAISE(ABORT, 'metadata report cover references are append-only'); END"
)
# S10's level storage (#1355): the level set beside its live set, the
# would-admit notes its decision set leaves for live manual decisions, a case's
# level offer and the level its offers were last reconciled at. None of them
# is read by automatic decisions, consent, planning or the executors.
_WIDER_LEVELS_SQL = "('title_and_creator_exact','title_and_creator')"
_LEVEL_PROPOSAL_SETS_SQL = (
    "CREATE TABLE level_proposal_sets ("
    "level_proposal_set_id TEXT PRIMARY KEY NOT NULL CHECK(level_proposal_set_id GLOB 'level_proposal_set_[0-9a-f]*' AND length(level_proposal_set_id)=83), "
    "proposal_set_id TEXT NOT NULL REFERENCES proposal_sets(proposal_set_id), "
    "report_id TEXT NOT NULL REFERENCES metadata_reports(report_id), "
    f"work_identity_level TEXT NOT NULL CHECK(work_identity_level IN {_WIDER_LEVELS_SQL}), "
    "policy_version TEXT NOT NULL CHECK(policy_version='" + POLICY_VERSION + "'), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 2097152))"
)
_LEVEL_DECISION_NOTES_SQL = (
    "CREATE TABLE level_decision_notes ("
    "decision_set_id TEXT NOT NULL CHECK(decision_set_id GLOB 'shadow_decision_set_[0-9a-f]*' AND length(decision_set_id)=84), "
    "level_proposal_set_id TEXT NOT NULL REFERENCES level_proposal_sets(level_proposal_set_id), "
    "field TEXT NOT NULL CHECK(field IN ('title','subtitle','authors','description','genres','tags','series')), "
    f"work_identity_level TEXT NOT NULL CHECK(work_identity_level IN {_WIDER_LEVELS_SQL}), "
    "rule TEXT NOT NULL CHECK(rule='work_identity:'||work_identity_level), "
    "alternative_reference TEXT NOT NULL CHECK(alternative_reference GLOB 'alternative_[0-9a-f]*' AND length(alternative_reference)=76), "
    f"decision_policy_version TEXT NOT NULL CHECK(decision_policy_version='{DECISION_POLICY_VERSION}'), "
    f"decision_policy_sha256 TEXT NOT NULL CHECK(decision_policy_sha256='{DECISION_POLICY_SHA256}'), "
    "proposal_policy_version TEXT NOT NULL CHECK(proposal_policy_version='"
    + POLICY_VERSION
    + "'), "
    "UNIQUE(decision_set_id,level_proposal_set_id,field))"
)
_REVIEW_CASE_LEVEL_OFFERS_SQL = (
    "CREATE TABLE review_case_level_offers ("
    "review_case_id TEXT NOT NULL REFERENCES review_cases(review_case_id), "
    f"work_identity_level TEXT NOT NULL CHECK(work_identity_level IN {_WIDER_LEVELS_SQL}), "
    "level_proposal_set_id TEXT NOT NULL REFERENCES level_proposal_sets(level_proposal_set_id), "
    "reconciled_level TEXT NOT NULL CHECK(reconciled_level=work_identity_level), "
    "document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 2097152 "
    "AND json_extract(document,'$.schema_version')='" + LEVEL_OFFER_SCHEMA + "'), "
    "UNIQUE(review_case_id,work_identity_level))"
)
_REVIEW_CASE_LEVEL_RECONCILIATION_SQL = (
    "CREATE TABLE review_case_level_reconciliation ("
    "review_case_id TEXT PRIMARY KEY NOT NULL REFERENCES review_cases(review_case_id), "
    "reconciled_level TEXT NOT NULL CHECK(reconciled_level IN ('identifier','title_and_creator_exact','title_and_creator'))) "
    "WITHOUT ROWID"
)
_LEVEL_PROPOSAL_SET_NO_UPDATE_SQL = "CREATE TRIGGER level_proposal_sets_no_update BEFORE UPDATE ON level_proposal_sets BEGIN SELECT RAISE(ABORT, 'level proposal sets are append-only'); END"
_LEVEL_PROPOSAL_SET_NO_DELETE_SQL = "CREATE TRIGGER level_proposal_sets_no_delete BEFORE DELETE ON level_proposal_sets BEGIN SELECT RAISE(ABORT, 'level proposal sets are append-only'); END"
_LEVEL_DECISION_NOTE_NO_UPDATE_SQL = "CREATE TRIGGER level_decision_notes_no_update BEFORE UPDATE ON level_decision_notes BEGIN SELECT RAISE(ABORT, 'level decision notes are append-only'); END"
_LEVEL_DECISION_NOTE_NO_DELETE_SQL = "CREATE TRIGGER level_decision_notes_no_delete BEFORE DELETE ON level_decision_notes BEGIN SELECT RAISE(ABORT, 'level decision notes are append-only'); END"
_REVIEW_CASE_LEVEL_OFFER_NO_UPDATE_SQL = "CREATE TRIGGER review_case_level_offers_no_update BEFORE UPDATE ON review_case_level_offers BEGIN SELECT RAISE(ABORT, 'review case level offers are append-only'); END"
_REVIEW_CASE_LEVEL_OFFER_NO_DELETE_SQL = "CREATE TRIGGER review_case_level_offers_no_delete BEFORE DELETE ON review_case_level_offers BEGIN SELECT RAISE(ABORT, 'review case level offers are append-only'); END"
_PROPOSAL_NO_UPDATE_SQL = (
    "CREATE TRIGGER proposal_sets_no_update BEFORE UPDATE ON proposal_sets "
    "BEGIN SELECT RAISE(ABORT, 'proposal sets are append-only'); END"
)
_PROPOSAL_NO_DELETE_SQL = (
    "CREATE TRIGGER proposal_sets_no_delete BEFORE DELETE ON proposal_sets "
    "BEGIN SELECT RAISE(ABORT, 'proposal sets are append-only'); END"
)
_REVIEW_NO_UPDATE_SQL = "CREATE TRIGGER review_cases_no_update BEFORE UPDATE ON review_cases BEGIN SELECT RAISE(ABORT, 'review cases are append-only'); END"
_REVIEW_NO_DELETE_SQL = "CREATE TRIGGER review_cases_no_delete BEFORE DELETE ON review_cases BEGIN SELECT RAISE(ABORT, 'review cases are append-only'); END"
_REVIEW_TRANSITION_NO_UPDATE_SQL = "CREATE TRIGGER review_case_transitions_no_update BEFORE UPDATE ON review_case_transitions BEGIN SELECT RAISE(ABORT, 'review transitions are append-only'); END"
_REVIEW_TRANSITION_NO_DELETE_SQL = "CREATE TRIGGER review_case_transitions_no_delete BEFORE DELETE ON review_case_transitions BEGIN SELECT RAISE(ABORT, 'review transitions are append-only'); END"
_HUMAN_DECISION_NO_UPDATE_SQL = "CREATE TRIGGER human_decisions_no_update BEFORE UPDATE ON human_decisions BEGIN SELECT RAISE(ABORT, 'human decisions are append-only'); END"
_HUMAN_DECISION_NO_DELETE_SQL = "CREATE TRIGGER human_decisions_no_delete BEFORE DELETE ON human_decisions BEGIN SELECT RAISE(ABORT, 'human decisions are append-only'); END"
_HUMAN_DECISION_EVENT_NO_UPDATE_SQL = "CREATE TRIGGER human_decision_events_no_update BEFORE UPDATE ON human_decision_events BEGIN SELECT RAISE(ABORT, 'human decision events are append-only'); END"
_HUMAN_DECISION_EVENT_NO_DELETE_SQL = "CREATE TRIGGER human_decision_events_no_delete BEFORE DELETE ON human_decision_events BEGIN SELECT RAISE(ABORT, 'human decision events are append-only'); END"
_AUTOMATIC_DECISION_NO_UPDATE_SQL = "CREATE TRIGGER automatic_decisions_no_update BEFORE UPDATE ON automatic_decisions BEGIN SELECT RAISE(ABORT, 'automatic decisions are append-only'); END"
_AUTOMATIC_DECISION_NO_DELETE_SQL = "CREATE TRIGGER automatic_decisions_no_delete BEFORE DELETE ON automatic_decisions BEGIN SELECT RAISE(ABORT, 'automatic decisions are append-only'); END"
_SHADOW_DECISION_OUTCOME_NO_UPDATE_SQL = "CREATE TRIGGER shadow_decision_outcomes_no_update BEFORE UPDATE ON shadow_decision_outcomes BEGIN SELECT RAISE(ABORT, 'shadow decision outcomes are append-only'); END"
_SHADOW_DECISION_OUTCOME_NO_DELETE_SQL = "CREATE TRIGGER shadow_decision_outcomes_no_delete BEFORE DELETE ON shadow_decision_outcomes BEGIN SELECT RAISE(ABORT, 'shadow decision outcomes are append-only'); END"
_OWNER_SETTINGS_SQL = "CREATE TABLE owner_settings (singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1),revision INTEGER NOT NULL CHECK(revision>=1),document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 262144))"
_OWNER_SETTING_SECRETS_SQL = "CREATE TABLE owner_setting_secrets (field_id TEXT PRIMARY KEY NOT NULL CHECK(length(field_id) BETWEEN 1 AND 128),value TEXT NOT NULL CHECK(typeof(value)='text' AND length(CAST(value AS BLOB)) BETWEEN 1 AND 2048))"
_REVIEWER_ACCESS_SQL = f"CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1),revision INTEGER NOT NULL CHECK(revision>=1),document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 262144 AND json_extract(document,'$.schema_version')='{REVIEWER_ACCESS_SCHEMA}'))"
_REVIEWER_ACCESS_SECRETS_SQL = "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY NOT NULL CHECK(field_id IN ('anthropic.api_key','openai.api_key','openrouter.api_key')),value TEXT NOT NULL CHECK(typeof(value)='text' AND length(CAST(value AS BLOB)) BETWEEN 1 AND 2048))"
# A reviewer service paused for every task after it refused for credit or a
# spending limit (#2279), or, while a monthly limit is set, left three
# different questions in a row unconfirmed, from `held_at` (ADR-0120
# decision 10). Derived: it binds the access revision it was refused at, so
# any reviewer save ends it, and a regeneration loses only a pause.
_REVIEWER_SERVICE_HOLDS_SQL = "CREATE TABLE reviewer_service_holds (engine TEXT PRIMARY KEY NOT NULL CHECK(engine IN ('anthropic','openai','openrouter')),reason TEXT NOT NULL CHECK(reason IN ('quota_exhausted','spend_limit_reached','unconfirmed_charges')),access_revision INTEGER NOT NULL CHECK(typeof(access_revision)='integer' AND access_revision>=1),refusals INTEGER NOT NULL CHECK(typeof(refusals)='integer' AND refusals>=1),next_check_at INTEGER NOT NULL CHECK(typeof(next_check_at)='integer' AND next_check_at BETWEEN 0 AND 8640000000000),held_at INTEGER CHECK(held_at IS NULL OR (typeof(held_at)='integer' AND held_at>=0)),CHECK((reason='unconfirmed_charges')=(held_at IS NOT NULL)))"


def _setup_policy_rows(
    policy: MetadataPolicyProfile,
) -> tuple[tuple[object, ...], tuple[object, ...], tuple[object, ...]]:
    """The draft, state and transition rows a new store starts its policy with."""
    identity = policy.policy_id
    return (
        (identity, policy.canonical_json),
        (1, identity, 1, 0, "automatic"),
        (
            "policy_transition_"
            + hashlib.sha256(
                ("automatic-bootstrap-v1:" + identity).encode("utf-8")
            ).hexdigest(),
            identity,
            identity,
            1,
            "completed",
            0,
            0,
            0,
            0,
        ),
    )


_SETUP_POLICY_DRAFT_ROW, _SETUP_POLICY_STATE_ROW, _SETUP_POLICY_TRANSITION_ROW = (
    _setup_policy_rows(MetadataPolicyProfile.builtin())
)
# A store created before ASIN was Automatic keeps the policy it started with.
_SETUP_POLICY_ROWS = (
    _setup_policy_rows(MetadataPolicyProfile.builtin()),
    _setup_policy_rows(MetadataPolicyProfile.asked_asin_builtin()),
)
_SETUP_REVIEW_CONTROL_ROW = (1, 0, None, 0, 0, 0)
_SETUP_REVIEW_OWNER_CONTROL_ROW = (1, 0, 0)
_SETUP_AUTOMATIC_SAFETY_ROW = (1, 0, None, "[]", 0)
_SETUP_FIELD_EFFECT_CONTROL_ROW = (1, 0, 0)
_SETUP_BROWSE_FACT_IDENTITY_ROW = (
    1,
    unicodedata.unidata_version,
    VALUE_FLAG_RULES_VERSION,
)


_DESCRIPTION_ADVICE_TABLES = {
    "description_advice_attempts": "CREATE TABLE description_advice_attempts (attempt_id TEXT PRIMARY KEY NOT NULL, request_identity TEXT NOT NULL CHECK(length(request_identity)=64), binding_document TEXT NOT NULL CHECK(length(CAST(binding_document AS BLOB)) BETWEEN 2 AND 4096), engine TEXT NOT NULL CHECK(engine IN ('anthropic','openai','openrouter')), model TEXT NOT NULL CHECK(length(model) BETWEEN 1 AND 256), state TEXT NOT NULL CHECK(state IN ('requested','running','succeeded','failed','interrupted')), failure TEXT CHECK(failure IN ('unavailable','invalid_output','daily_limit','spending_limit','spending_held','unconfirmed_charges','interrupted')), created_at INTEGER NOT NULL CHECK(created_at>=0), updated_at INTEGER NOT NULL CHECK(updated_at>=created_at))",
    "description_advice_candidates": "CREATE TABLE description_advice_candidates (candidate_id TEXT PRIMARY KEY NOT NULL, attempt_id TEXT NOT NULL REFERENCES description_advice_attempts(attempt_id), request_identity TEXT NOT NULL CHECK(length(request_identity)=64), document TEXT NOT NULL CHECK(length(CAST(document AS BLOB)) BETWEEN 2 AND 131072))",
    "current_description_advice": "CREATE TABLE current_description_advice (review_case_id TEXT PRIMARY KEY NOT NULL REFERENCES review_cases(review_case_id), attempt_id TEXT NOT NULL REFERENCES description_advice_attempts(attempt_id), candidate_id TEXT REFERENCES description_advice_candidates(candidate_id), binding_document TEXT NOT NULL CHECK(length(CAST(binding_document AS BLOB)) BETWEEN 2 AND 4096))",
    # The owner's choices of advised text are ledger (ADR-0108): they keep
    # the case and candidate ids as plain provenance, their work, and the
    # chosen candidate verbatim. Automatic's are derived.
    "owner_authored_descriptions": "CREATE TABLE owner_authored_descriptions (decision_id TEXT PRIMARY KEY NOT NULL CHECK(decision_id GLOB 'human_decision_[0-9a-f]*' AND length(decision_id)=79), review_case_id TEXT NOT NULL CHECK(review_case_id GLOB 'review_case_[0-9a-f]*' AND length(review_case_id)=76), candidate_id TEXT NOT NULL CHECK(candidate_id GLOB 'description_candidate_[0-9a-f]*' AND length(candidate_id)=86), idempotency_digest TEXT NOT NULL UNIQUE CHECK(length(idempotency_digest)=64), document TEXT NOT NULL CHECK(length(CAST(document AS BLOB)) BETWEEN 2 AND 16384), connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, candidate_document TEXT NOT NULL CHECK(length(CAST(candidate_document AS BLOB)) BETWEEN 2 AND 131072), ordinal INTEGER NOT NULL UNIQUE CHECK(typeof(ordinal)='integer' AND ordinal>0), episode INTEGER NOT NULL CHECK(typeof(episode)='integer' AND episode>=0 AND episode<ordinal), display_title TEXT CHECK(display_title IS NULL OR typeof(display_title)='text'), display_authors TEXT CHECK(display_authors IS NULL OR (typeof(display_authors)='text' AND json_valid(display_authors) AND json_type(display_authors)='array')))",
    # The question an owner's chosen description was given against, and
    # the root a carried row was carried from (ADR-0108, step 5); a choice
    # recorded before ledger format 3 has none.
    "owner_authored_description_questions": "CREATE TABLE owner_authored_description_questions (decision_id TEXT PRIMARY KEY NOT NULL REFERENCES owner_authored_descriptions(decision_id), offer_digest TEXT NOT NULL CHECK(length(offer_digest)=64 AND offer_digest NOT GLOB '*[^0-9a-f]*'), seen_target_digest TEXT NOT NULL CHECK(length(seen_target_digest)=64 AND seen_target_digest NOT GLOB '*[^0-9a-f]*'), carried_from TEXT REFERENCES owner_authored_descriptions(decision_id) CHECK(carried_from IS NULL OR carried_from<>decision_id))",
    "automatic_description_decisions": "CREATE TABLE automatic_description_decisions (decision_id TEXT PRIMARY KEY NOT NULL CHECK(decision_id GLOB 'automatic_decision_[0-9a-f]*' AND length(decision_id)=83), review_case_id TEXT NOT NULL REFERENCES review_cases(review_case_id), candidate_id TEXT NOT NULL REFERENCES description_advice_candidates(candidate_id), idempotency_digest TEXT NOT NULL UNIQUE CHECK(length(idempotency_digest)=64), document TEXT NOT NULL CHECK(length(CAST(document AS BLOB)) BETWEEN 2 AND 16384))",
    # The case's chosen advice, from either half; a trigger below requires
    # the decision in exactly one.
    "current_description_decisions": "CREATE TABLE current_description_decisions (review_case_id TEXT PRIMARY KEY NOT NULL REFERENCES review_cases(review_case_id), decision_id TEXT NOT NULL)",
    "description_preparation_pending": "CREATE TABLE description_preparation_pending (review_case_id TEXT PRIMARY KEY NOT NULL REFERENCES review_cases(review_case_id), retry INTEGER NOT NULL CHECK(retry IN (0,1,2)), requested_at INTEGER NOT NULL CHECK(requested_at>=0))",
}
# A case's description advice reads its attempt's candidates; without this
# each read scanned every candidate in the library (#2116).
_DESCRIPTION_ADVICE_CANDIDATES_ATTEMPT_INDEX_SQL = (
    "CREATE INDEX description_advice_candidates_attempt "
    "ON description_advice_candidates(attempt_id)"
)
_DESCRIPTION_ADVICE_TRIGGERS = {
    **{
        f"{table}_no_{operation}": f"CREATE TRIGGER {table}_no_{operation} BEFORE {operation.upper()} ON {table} BEGIN SELECT RAISE(ABORT, 'description history is immutable'); END"
        for table in (
            "description_advice_candidates",
            "owner_authored_descriptions",
            "owner_authored_description_questions",
            "automatic_description_decisions",
        )
        for operation in ("update", "delete")
    },
    **{
        f"current_description_decisions_validate_{operation}": f"CREATE TRIGGER current_description_decisions_validate_{operation} BEFORE {operation.upper()} ON current_description_decisions "
        "WHEN (SELECT count(*) FROM owner_authored_descriptions WHERE decision_id=NEW.decision_id)"
        "+(SELECT count(*) FROM automatic_description_decisions WHERE decision_id=NEW.decision_id)<>1 "
        "BEGIN SELECT RAISE(ABORT, 'current description decision disagrees'); END"
        for operation in ("insert", "update")
    },
}
# #1372: the taste profile's builds, its append-only versions and the durable
# per-task, per-UTC-day request count every reviewer ceiling reads. A cover
# comparison's or description rewrite's day records when a question was first
# refused at its limit and when the descriptions refused then were asked
# again (#2773).
_COVER_TASTE_FAILURES = "'unavailable','invalid_output','ceiling','unknown_charge','interrupted','unconfigured'"
_COVER_TASTE_TABLES = {
    "reviewer_task_requests": "CREATE TABLE reviewer_task_requests (task TEXT NOT NULL CHECK(task IN ('cover_taste_build','cover_taste_judge','cover_observation','description_rewrite')), day INTEGER NOT NULL CHECK(typeof(day)='integer' AND day>=0), requests INTEGER NOT NULL CHECK(typeof(requests)='integer' AND requests>=0), stopped TEXT CHECK(stopped IS NULL OR stopped='unknown_charge'), reached_at INTEGER CHECK(reached_at IS NULL OR (typeof(reached_at)='integer' AND reached_at>=0 AND task IN ('cover_observation','description_rewrite'))), resumed_at INTEGER CHECK(resumed_at IS NULL OR (typeof(resumed_at)='integer' AND reached_at IS NOT NULL AND resumed_at>=reached_at)), PRIMARY KEY(task,day))",
    "cover_taste_builds": "CREATE TABLE cover_taste_builds (build_id TEXT PRIMARY KEY NOT NULL CHECK(typeof(build_id)='text' AND build_id GLOB 'taste_build_[0-9a-f]*' AND length(build_id)=44), trigger TEXT NOT NULL CHECK(trigger IN ('cadence','retry')), retry_of TEXT UNIQUE REFERENCES cover_taste_builds(build_id), state TEXT NOT NULL CHECK(state IN ('requested','running','succeeded','failed')), "
    f"failure TEXT CHECK(failure IN ({_COVER_TASTE_FAILURES})), "
    "model TEXT CHECK(model IS NULL OR length(model) BETWEEN 1 AND 256), day INTEGER NOT NULL CHECK(typeof(day)='integer' AND day>=0), selection_watermark INTEGER NOT NULL CHECK(typeof(selection_watermark)='integer' AND selection_watermark>=0), requested_at INTEGER NOT NULL CHECK(typeof(requested_at)='integer' AND requested_at>=0), updated_at INTEGER NOT NULL CHECK(typeof(updated_at)='integer' AND updated_at>=requested_at), CHECK((state='failed')=(failure IS NOT NULL)), CHECK(trigger='retry' OR retry_of IS NULL))",
    # An edit version has no build of its own (#1372 PR 2 S5).
    "cover_taste_profile_versions": "CREATE TABLE cover_taste_profile_versions (version INTEGER PRIMARY KEY CHECK(typeof(version)='integer' AND version>=1), build_id TEXT UNIQUE REFERENCES cover_taste_builds(build_id), created_at INTEGER NOT NULL CHECK(typeof(created_at)='integer' AND created_at>=0), "
    f"document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 262144 AND json_valid(document) AND json_extract(document,'$.schema_version')='{COVER_TASTE_PROFILE_SCHEMA}'), "
    "CHECK((build_id IS NULL) = (json_extract(document,'$.source') IS 'edit')))",
    # #1372 PR 4: one row per judge attempt, and its admitted verdict.
    "cover_taste_judgements": "CREATE TABLE cover_taste_judgements (judgement_id TEXT PRIMARY KEY NOT NULL CHECK(typeof(judgement_id)='text' AND judgement_id GLOB 'taste_judgement_[0-9a-f]*' AND length(judgement_id)=48), consideration_id TEXT NOT NULL REFERENCES cover_considerations(consideration_id), version INTEGER NOT NULL REFERENCES cover_taste_profile_versions(version), trigger TEXT NOT NULL CHECK(trigger IN ('cadence','retry')), retry_of TEXT UNIQUE REFERENCES cover_taste_judgements(judgement_id), state TEXT NOT NULL CHECK(state IN ('requested','running','succeeded','failed','skipped')), "
    "failure TEXT CHECK(failure IN ('unavailable','invalid_output','unknown_charge','interrupted')), "
    "model TEXT CHECK(model IS NULL OR length(model) BETWEEN 1 AND 256), day INTEGER NOT NULL CHECK(typeof(day)='integer' AND day>=0), requested_at INTEGER NOT NULL CHECK(typeof(requested_at)='integer' AND requested_at>=0), updated_at INTEGER NOT NULL CHECK(typeof(updated_at)='integer' AND updated_at>=requested_at), CHECK((state='failed')=(failure IS NOT NULL)), CHECK(trigger='retry' OR retry_of IS NULL))",
    "cover_taste_verdicts": "CREATE TABLE cover_taste_verdicts (verdict_id TEXT PRIMARY KEY NOT NULL CHECK(typeof(verdict_id)='text' AND verdict_id GLOB 'taste_verdict_[0-9a-f]*' AND length(verdict_id)=46), judgement_id TEXT NOT NULL UNIQUE REFERENCES cover_taste_judgements(judgement_id), consideration_id TEXT NOT NULL REFERENCES cover_considerations(consideration_id), version INTEGER NOT NULL REFERENCES cover_taste_profile_versions(version), "
    f"document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 4096 AND json_valid(document) AND json_extract(document,'$.schema_version')='{COVER_TASTE_VERDICT_SCHEMA}'), "
    "created_at INTEGER NOT NULL CHECK(typeof(created_at)='integer' AND created_at>=0))",
    # #1372 PR 5 K9: a case whose current comparison Automatic would switch
    # but for the owner's choice; derived, so Resume can show for it.
    "cover_automatic_held": "CREATE TABLE cover_automatic_held (review_case_id TEXT PRIMARY KEY NOT NULL REFERENCES review_cases(review_case_id), consideration_id TEXT NOT NULL REFERENCES cover_considerations(consideration_id), occurred_at INTEGER NOT NULL CHECK(typeof(occurred_at)='integer' AND occurred_at>=0))",
}
# One cadence attempt per (consideration, version) and one per explicit retry;
# a NULL `retry_of` is folded so the cadence pair is unique too (J5).
_COVER_TASTE_INDEXES = {
    "cover_taste_judgements_pair": "CREATE UNIQUE INDEX cover_taste_judgements_pair ON cover_taste_judgements(consideration_id,version,coalesce(retry_of,''))",
    "cover_taste_judgements_consideration": "CREATE INDEX cover_taste_judgements_consideration ON cover_taste_judgements(consideration_id)",
    "cover_taste_verdicts_consideration": "CREATE INDEX cover_taste_verdicts_consideration ON cover_taste_verdicts(consideration_id,created_at)",
    # The preview walks one version's verdicts in order (#1372 PR 5, K7).
    "cover_taste_verdicts_version": "CREATE INDEX cover_taste_verdicts_version ON cover_taste_verdicts(version,created_at)",
}
_COVER_TASTE_TRIGGERS = {
    f"{table}_no_{operation}": f"CREATE TRIGGER {table}_no_{operation} BEFORE {operation.upper()} ON {table} BEGIN SELECT RAISE(ABORT, '{label} are append-only'); END"
    for table, label in (
        ("cover_taste_profile_versions", "taste profile versions"),
        ("cover_taste_verdicts", "taste verdicts"),
    )
    for operation in ("update", "delete")
}
# A corrective keep_current's predecessor and an authored description's both
# find a case's description decisions, in either half; without these the
# pending statements built an automatic index over field_effects per call
# (#1204).
_DESCRIPTION_DECISION_INDEXES = {
    f"{table}_case": f"CREATE INDEX {table}_case ON {table}(review_case_id)"
    for table in ("owner_authored_descriptions", "automatic_description_decisions")
}


# #1232: Library, search, the attention lens and Attention read which fields
# ask for the owner from these facts instead of re-evaluating the attention
# predicate over every field per request. `_ATTENTION_FACT_SOURCE_SQL` is the
# one definition; open compares the table with it. The untyped
# `cover_policy_reference` keeps the stored JSON value's own type, so the live
# comparison is the one `_CURRENT_COVER_ATTENTION_AUTHORITY_SQL` makes.
_ATTENTION_FACTS_SQL = (
    "CREATE TABLE review_attention_facts ("
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, "
    "report_id TEXT NOT NULL, destination TEXT NOT NULL, cover_consideration_id TEXT, "
    "cover_policy_reference, cover_refresh_admits INTEGER, "
    "PRIMARY KEY(connection_name,library_name,item_id,report_id,destination)) WITHOUT ROWID"
)
# Every maintenance trigger names the packages and fields a changed row can
# reach by inserting into this view; its one INSTEAD OF trigger recomputes
# exactly those facts from current state in the writer's own statement.
_ATTENTION_REFRESH_VIEW_SQL = (
    "CREATE VIEW review_attention_refresh(connection_name,library_name,item_id,destination) "
    "AS SELECT NULL,NULL,NULL,NULL WHERE 0"
)
_ATTENTION_REFRESH_SQL = (
    "CREATE TRIGGER review_attention_refresh_apply INSTEAD OF INSERT ON review_attention_refresh "
    "BEGIN DELETE FROM review_attention_facts WHERE connection_name=NEW.connection_name "
    "AND library_name=NEW.library_name AND item_id=NEW.item_id "
    "AND (NEW.destination IS NULL OR destination=NEW.destination); "
    "INSERT INTO review_attention_facts(connection_name,library_name,item_id,report_id,"
    "destination,cover_consideration_id,cover_policy_reference,cover_refresh_admits) "
    + _ATTENTION_FACT_SOURCE_SQL
    + " AND c.connection_name=NEW.connection_name AND c.library_name=NEW.library_name "
    "AND c.item_id=NEW.item_id AND (NEW.destination IS NULL OR result.destination=NEW.destination); END"
)
# Maintenance reaches a changed report or proposal through these.
_CURRENT_REVIEW_PACKAGES_REPORT_INDEX_SQL = (
    "CREATE INDEX current_review_packages_report ON current_review_packages(report_id)"
)
_REVIEW_CASES_REPORT_INDEX_SQL = (
    "CREATE INDEX review_cases_report ON review_cases(report_id)"
)
_REVIEW_CASES_PROPOSAL_INDEX_SQL = (
    "CREATE INDEX review_cases_proposal ON review_cases(proposal_set_id)"
)


def _packages_of_case(destination: str) -> str:
    return (
        "SELECT c.connection_name,c.library_name,c.item_id," + destination + " "
        "FROM current_review_packages c WHERE c.review_case_id={row}.review_case_id"
    )


# Each input of `_ATTENTION_FACT_SOURCE_SQL`, the operations that can change
# it, and the facts a changed row (`{row}`, NEW or OLD) can reach. An
# operation an append-only table refuses has no trigger, because it cannot
# happen. The source reaches its four append-only parents -- review cases,
# reports, cover considerations and selections -- only through a child row
# whose immediate foreign key names them, so inserting one reaches no fact and
# none of the four is listed; `test_review_attention_facts` holds this map to
# the source's tables and those keys.
_ATTENTION_INPUTS: dict[str, tuple[tuple[str, ...], str]] = {
    "current_review_packages": (
        ("insert", "update", "delete"),
        "SELECT {row}.connection_name,{row}.library_name,{row}.item_id,NULL",
    ),
    "review_case_field_facts": (
        ("insert", "update", "delete"),
        _packages_of_case("{row}.destination"),
    ),
    "metadata_report_browse_facts": (
        ("insert", "update", "delete"),
        "SELECT c.connection_name,c.library_name,c.item_id,NULL "
        "FROM current_review_packages c WHERE c.report_id={row}.report_id UNION "
        "SELECT c.connection_name,c.library_name,c.item_id,NULL FROM review_cases rc "
        "JOIN current_review_packages c ON c.review_case_id=rc.review_case_id "
        "WHERE rc.report_id={row}.report_id",
    ),
    "proposal_set_browse_facts": (
        ("insert", "update", "delete"),
        "SELECT c.connection_name,c.library_name,c.item_id,NULL FROM review_cases rc "
        "JOIN current_review_packages c ON c.review_case_id=rc.review_case_id "
        "WHERE rc.proposal_set_id={row}.proposal_set_id",
    ),
    "metadata_policy_resolutions": (
        ("insert", "update", "delete"),
        "SELECT c.connection_name,c.library_name,c.item_id,NULL "
        "FROM proposal_set_browse_facts policy JOIN review_cases rc "
        "ON rc.proposal_set_id=policy.proposal_set_id JOIN current_review_packages c "
        "ON c.review_case_id=rc.review_case_id "
        "WHERE policy.resolved_policy_id={row}.resolved_policy_id",
    ),
    "shadow_outcome_field_facts": (
        ("insert", "update", "delete"),
        _packages_of_case("{row}.destination"),
    ),
    "automatic_safety_state": (
        ("insert", "update", "delete"),
        "SELECT DISTINCT c.connection_name,c.library_name,c.item_id,outcome.destination "
        "FROM shadow_outcome_field_facts outcome JOIN current_review_packages c "
        "ON c.review_case_id=outcome.review_case_id WHERE outcome.automatic_destination=1",
    ),
    "human_decisions": (
        ("insert",),
        _packages_of_case("{row}.destination"),
    ),
    "review_case_episodes": (
        ("insert", "update", "delete"),
        _packages_of_case("NULL"),
    ),
    "automatic_decisions": (
        ("insert",),
        _packages_of_case("{row}.destination"),
    ),
    # Only the active generation's automatic decisions settle a field, so a
    # change of generation reaches every current package holding one (#1601).
    "metadata_policy_state": (
        ("insert", "update", "delete"),
        "SELECT DISTINCT c.connection_name,c.library_name,c.item_id,decision.destination "
        "FROM automatic_decisions decision JOIN current_review_packages c "
        "ON c.review_case_id=decision.review_case_id",
    ),
    "current_description_decisions": (
        ("insert", "update", "delete"),
        _packages_of_case("'description'"),
    ),
    "current_cover_considerations": (
        ("insert", "update", "delete"),
        _packages_of_case("'cover'"),
    ),
    **{
        f"{kind}_cover_pointers": (
            ("insert", "update", "delete"),
            "SELECT {row}.connection_name,{row}.library_name,{row}.item_id,'cover'",
        )
        for kind in ("owner", "automatic")
    },
    "field_effect_suspensions": (
        ("insert", "update", "delete"),
        "SELECT c.connection_name,c.library_name,c.item_id,"
        "CASE WHEN {row}.scope='destination' THEN {row}.destination END "
        "FROM current_review_packages c WHERE c.connection_name={row}.connection_name",
    ),
    # The record's answer for a field keeps Automatic's decision from
    # settling it, settles it on its own case and episode and asks it
    # elsewhere, unless it is only a pin taken back, and its pin settles or
    # asks it; Resume's events open, fail and complete what the answer holds
    # (ADR-0108, C2b-15, C2b-28).
    "owner_field_answers": (
        ("insert", "update", "delete"),
        "SELECT {row}.connection_name,{row}.library_name,{row}.item_id,"
        "{row}.destination",
    ),
    "owner_field_events": (
        ("insert",),
        "SELECT {row}.connection_name,{row}.library_name,{row}.item_id,"
        "{row}.destination",
    ),
    # A value changed in Audiobookshelf asks its field until an answer or a
    # Resume replaces it, which the record's and events' triggers refresh
    # (ADR-0085, Amendment 7).
    "owner_library_edits": (
        ("insert",),
        "SELECT {row}.connection_name,{row}.library_name,{row}.item_id,"
        "{row}.destination",
    ),
    # C4' question check (#2040): its outcome asks a field again or leaves it
    # waiting, settled meanwhile (ADR-0108, Attention).
    "carry_outcomes": (
        ("insert", "update"),
        "SELECT {row}.connection_name,{row}.library_name,{row}.item_id,"
        "{row}.destination",
    ),
}


# The columns of each updatable input that the source, or the facts a row
# reaches, read. An update refreshes only when one of them changes value, so a
# write of anything else -- a safety state's time, a suspension's reason, a
# package's checkpoint -- refreshes nothing. `test_review_attention_facts`
# derives these from the source statement through SQLite's authorizer.
_ATTENTION_UPDATED_COLUMNS: dict[str, tuple[str, ...]] = {
    "current_review_packages": (
        "connection_name",
        "library_name",
        "item_id",
        "report_id",
        "review_case_id",
    ),
    "review_case_field_facts": (
        "review_case_id",
        "destination",
        "unresolved_choice",
        "manual_bibliographic_attention",
        "has_owner_decision_actions",
        "offer_rule",
    ),
    "metadata_report_browse_facts": ("report_id", "format"),
    "proposal_set_browse_facts": ("proposal_set_id", "resolved_policy_id"),
    "metadata_policy_resolutions": ("resolved_policy_id", "library_name", "document"),
    "shadow_outcome_field_facts": (
        "review_case_id",
        "destination",
        "disposition",
        "policy_category",
        "automatic_destination",
        # The outcome set states why Automatic abstained, which an offer
        # rule answers or not (#2252).
        "outcome_set_id",
    ),
    "automatic_safety_state": (
        "paused",
        "global_suspension",
        "category_suspensions_document",
    ),
    "review_case_episodes": ("review_case_id", "decision_floor"),
    "metadata_policy_state": ("generation",),
    "current_description_decisions": ("review_case_id", "decision_id"),
    "current_cover_considerations": ("review_case_id", "consideration_id"),
    # Any owner's choice settles its work's cover, whichever it names.
    "owner_cover_pointers": ("connection_name", "library_name", "item_id"),
    "automatic_cover_pointers": (
        "connection_name",
        "library_name",
        "item_id",
        "selection_id",
    ),
    "field_effect_suspensions": ("scope", "connection_name", "destination"),
    "owner_field_answers": (
        "connection_name",
        "library_name",
        "item_id",
        "destination",
        "review_case_id",
        "episode",
        "answer_id",
        "open_resume_id",
        "pin_fingerprint",
        # C4' question check (#2040).
        "carry_eligible",
        # An owner's chosen description asks again on its own case (#2175).
        "source",
    ),
    # C4' question check (#2040).
    "carry_outcomes": (
        "answer_id",
        "review_case_id",
        "episode",
        "connection_name",
        "library_name",
        "item_id",
        "destination",
        "outcome",
    ),
}


def _attention_input_trigger_sql(table: str, operation: str, scope: str) -> str:
    rows = {"insert": ("NEW",), "update": ("OLD", "NEW"), "delete": ("OLD",)}
    target = f" ON {table}"
    if operation == "update":
        columns = _ATTENTION_UPDATED_COLUMNS[table]
        target = f" OF {','.join(columns)} ON {table} WHEN " + " OR ".join(
            f"OLD.{name} IS NOT NEW.{name} COLLATE BINARY" for name in columns
        )
    return (
        f"CREATE TRIGGER {table}_refresh_attention_{operation} AFTER "
        f"{operation.upper()}{target} BEGIN INSERT INTO review_attention_refresh"
        "(connection_name,library_name,item_id,destination) "
        + " UNION ".join(scope.format(row=row) for row in rows[operation])
        + "; END"
    )


_ATTENTION_INPUT_TRIGGERS = {
    f"{table}_refresh_attention_{operation}": _attention_input_trigger_sql(
        table, operation, scope
    )
    for table, (operations, scope) in _ATTENTION_INPUTS.items()
    for operation in operations
}
# The exact objects #1232 adds to its predecessor, in creation order.
_ATTENTION_FACT_OBJECTS: tuple[tuple[str, str, str], ...] = (
    ("table", "review_attention_facts", _ATTENTION_FACTS_SQL),
    ("view", "review_attention_refresh", _ATTENTION_REFRESH_VIEW_SQL),
    ("trigger", "review_attention_refresh_apply", _ATTENTION_REFRESH_SQL),
    (
        "index",
        "current_review_packages_report",
        _CURRENT_REVIEW_PACKAGES_REPORT_INDEX_SQL,
    ),
    ("index", "review_cases_report", _REVIEW_CASES_REPORT_INDEX_SQL),
    ("index", "review_cases_proposal", _REVIEW_CASES_PROPOSAL_INDEX_SQL),
    *(("trigger", name, sql) for name, sql in _ATTENTION_INPUT_TRIGGERS.items()),
)


# Activity's change numbers (ADR-0117, #2108): each row of a table the
# Activity facts store would otherwise read whole is stamped, on every insert
# and update, with the next number of this derived table, which is never
# deleted from, so a refresh reads only the rows stamped since its last read.
# Deletes and replacements fire no stamp; the store's count check finds them.
# A WITHOUT ROWID table is stamped by its primary key, and only on insert: its
# updates and deletes are refused.
CHANGE_NUMBERS_SQL = (
    "CREATE TABLE change_numbers (change_number INTEGER PRIMARY KEY NOT NULL, "
    "source TEXT NOT NULL, row NOT NULL, UNIQUE(source,row))"
)
CHANGE_NUMBERS_NO_DELETE_SQL = (
    "CREATE TRIGGER change_numbers_no_delete BEFORE DELETE ON change_numbers "
    "BEGIN SELECT RAISE(ABORT, 'change numbers are kept'); END"
)
CHANGE_NUMBERED: dict[str, tuple[str, tuple[str, ...]]] = {
    "field_effect_no_changes": ("decision_id", ("insert",)),
    "field_effects": ("rowid", ("insert", "update")),
    "description_advice_attempts": ("rowid", ("insert", "update")),
    "metadata_policy_transitions": ("rowid", ("insert", "update")),
    "metadata_policy_resolutions": ("rowid", ("insert", "update")),
    "current_cover_considerations": ("rowid", ("insert", "update")),
}


def _change_number_trigger_sql(table: str, operation: str, row: str) -> str:
    return (
        f"CREATE TRIGGER {table}_change_number_{operation} AFTER "
        f"{operation.upper()} ON {table} BEGIN INSERT INTO change_numbers"
        "(change_number,source,row) VALUES((SELECT coalesce(max(change_number),0)+1 "
        f"FROM change_numbers),'{table}',NEW.{row}) ON CONFLICT(source,row) "
        "DO UPDATE SET change_number=excluded.change_number; END"
    )


# Table -> trigger name -> statement.
CHANGE_NUMBER_TRIGGERS: dict[str, dict[str, str]] = {
    table: {
        f"{table}_change_number_{operation}": _change_number_trigger_sql(
            table, operation, row
        )
        for operation in operations
    }
    for table, (row, operations) in CHANGE_NUMBERED.items()
}
_CHANGE_NUMBER_OBJECTS: tuple[tuple[str, str, str | None], ...] = (
    ("table", "change_numbers", CHANGE_NUMBERS_SQL),
    ("index", "sqlite_autoindex_change_numbers_1", None),
    ("trigger", "change_numbers_no_delete", CHANGE_NUMBERS_NO_DELETE_SQL),
    *(
        ("trigger", name, sql)
        for triggers in CHANGE_NUMBER_TRIGGERS.values()
        for name, sql in triggers.items()
    ),
)


def _create_attention_facts(connection: sqlite3.Connection) -> None:
    """Create #1232's objects and derive every fact from the current rows.

    Deriving them reads a pin's fingerprint from the record (ADR-0108), so
    the creating connection registers the functions the facts are derived by.
    """
    for _kind, _name, statement in _ATTENTION_FACT_OBJECTS:
        connection.execute(statement)
    _register_casefold(connection)
    connection.execute(
        "INSERT INTO review_attention_refresh(connection_name,library_name,item_id,"
        "destination) SELECT connection_name,library_name,item_id,NULL "
        "FROM current_review_packages"
    )


# --- The ledger's own record (ADR-0108, #2040) -------------------------------
# `ledger_meta` names the ledger's format and the derived partition it sits
# beside; `derived_regenerations` audits each `regenerate-derived` run;
# `regeneration_set_aside` lists what each run set aside, in order, by key
# only (#2155); and `regeneration_notice_dismissals` holds the owner's one
# dismissal of each run's upgrade notice. All four are ledger.
LEDGER_FORMAT_VERSION = 16
DERIVED_VERSION = 95


def _whole(column: str, minimum: int) -> str:
    return f"{column} INTEGER NOT NULL CHECK(typeof({column})='integer' AND {column}>={minimum})"


def _hex_digest(column: str) -> str:
    return (
        f"{column} TEXT NOT NULL CHECK(typeof({column})='text' AND "
        f"length({column})=64 AND {column} NOT GLOB '*[^0-9a-f]*')"
    )


_LEDGER_META_SQL = (
    "CREATE TABLE ledger_meta ("
    "singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1), "
    f"{_whole('ledger_format_version', 1)}, "
    f"{_whole('derived_epoch', 0)}, "
    f"{_whole('derived_version', 1)}, "
    f"{_hex_digest('derived_schema_digest')})"
)
_DERIVED_REGENERATIONS_SQL = (
    "CREATE TABLE derived_regenerations ("
    "regeneration_id INTEGER PRIMARY KEY NOT NULL CHECK(regeneration_id>=1), "
    f"{_whole('derived_epoch_before', 0)}, "
    "derived_epoch_after INTEGER NOT NULL UNIQUE CHECK(typeof(derived_epoch_after)"
    "='integer' AND derived_epoch_after=derived_epoch_before+1), "
    f"{_whole('derived_version_before', 1)}, "
    f"{_whole('derived_version_after', 1)}, "
    f"{_hex_digest('derived_schema_digest_before')}, "
    f"{_hex_digest('derived_schema_digest_after')}, "
    f"{_whole('ledger_format_version_before', 1)}, "
    "ledger_format_version_after INTEGER NOT NULL CHECK(typeof("
    "ledger_format_version_after)='integer' AND "
    "ledger_format_version_after>=ledger_format_version_before), "
    "build_version TEXT NOT NULL CHECK(typeof(build_version)='text' AND "
    "length(build_version) BETWEEN 1 AND 128), "
    f"{_whole('started_at', 0)}, "
    "finished_at INTEGER NOT NULL CHECK(typeof(finished_at)='integer' AND "
    "finished_at>=started_at), "
    f"{_hex_digest('backup_sha256')}, "
    f"{_whole('decision_ordinal_hwm', 0)}, "
    "retire_pending INTEGER NOT NULL CHECK(retire_pending IN (0,1)), "
    "counts_document TEXT NOT NULL CHECK(typeof(counts_document)='text' AND "
    "length(CAST(counts_document AS BLOB)) BETWEEN 2 AND 65536 AND "
    "json_valid(counts_document) AND json_type(counts_document)='object'))"
)
# What one run set aside (#2155): each Resume request it closed and its
# field, a policy check it settled, and each description chosen before ledger
# format 3 and each Put back or larger cover copy not yet written, which the
# next reading asks again. Keys only; the notice reads each title from the
# record.
REGENERATION_SET_ASIDE_SQL = (
    "CREATE TABLE regeneration_set_aside ("
    "regeneration_id INTEGER NOT NULL "
    "REFERENCES derived_regenerations(regeneration_id), "
    f"{_whole('position', 1)}, "
    "kind TEXT NOT NULL CHECK(kind IN ('resume_closed','policy_settled',"
    "'description_asked','cover_asked')), "
    "connection_name TEXT, library_name TEXT, item_id TEXT, "
    "destination TEXT CHECK(length(destination) BETWEEN 1 AND 64), "
    "CHECK((kind='policy_settled')=(connection_name IS NULL) AND "
    "(connection_name IS NULL)=(library_name IS NULL) AND "
    "(connection_name IS NULL)=(item_id IS NULL) AND "
    "(connection_name IS NULL)=(destination IS NULL)), "
    "CHECK(kind<>'description_asked' OR destination='description'), "
    "CHECK(kind<>'cover_asked' OR destination='cover'), "
    "PRIMARY KEY(regeneration_id,position)) WITHOUT ROWID"
)
_REGENERATION_NOTICE_DISMISSALS_SQL = (
    "CREATE TABLE regeneration_notice_dismissals ("
    "regeneration_id INTEGER PRIMARY KEY NOT NULL "
    "REFERENCES derived_regenerations(regeneration_id), "
    f"{_whole('dismissed_at', 0)})"
)
_LEDGER_STATE_TRIGGERS = {
    f"{table}_no_{operation}": (
        f"CREATE TRIGGER {table}_no_{operation} BEFORE {operation.upper()} ON "
        f"{table} BEGIN SELECT RAISE(ABORT, '{noun} are append-only'); END"
    )
    for table, noun in (
        ("derived_regenerations", "derived regenerations"),
        ("regeneration_notice_dismissals", "regeneration notice dismissals"),
        ("regeneration_set_aside", "set-aside lists"),
    )
    for operation in ("update", "delete")
}
# A dismissal is of a regeneration that had finished.
_DISMISSAL_BEFORE_ITS_REGENERATION_SQL = (
    "SELECT 1 FROM regeneration_notice_dismissals dismissal "
    "JOIN derived_regenerations regeneration USING(regeneration_id) "
    "WHERE dismissal.dismissed_at<regeneration.finished_at LIMIT 1"
)


def _create_ledger_state(connection: sqlite3.Connection) -> None:
    """Create the ledger's record last and seed it for the schema just made.

    The seed names this build's derived partition by the digest of the
    objects this very connection now holds, which are the build's.
    """
    for statement in (
        _LEDGER_META_SQL,
        _DERIVED_REGENERATIONS_SQL,
        _REGENERATION_NOTICE_DISMISSALS_SQL,
        REGENERATION_SET_ASIDE_SQL,
        *_LEDGER_STATE_TRIGGERS.values(),
    ):
        connection.execute(statement)
    _, derived = _partition(_creation_order(connection))
    digest = _derived_digest(derived, _plain_names(connection, derived))
    connection.execute(
        "INSERT INTO ledger_meta(singleton,ledger_format_version,derived_epoch,"
        "derived_version,derived_schema_digest) VALUES(?,?,?,?,?)",
        (1, LEDGER_FORMAT_VERSION, 0, DERIVED_VERSION, digest),
    )


# --- end of the ledger's own record ------------------------------------------

# The reviewer requests preparation sent since the latest regeneration for a
# question with no kept answer, by task (#2155). Derived, so each
# regeneration starts it empty; a kept answer and a retry add nothing.
REVIEWER_REQUESTS_SQL = (
    "CREATE TABLE reviewer_requests ("
    "task TEXT PRIMARY KEY NOT NULL CHECK(task IN ('description_rewrite',"
    "'cover_observation','cover_taste_judge')), "
    f"{_whole('requests', 0)})"
)


# What each reviewer question costs (ADR-0120): a charge open from just
# before the question is sent until it is settled, and one total for each UTC
# month, task, service and model, in whole nanodollars. Both are ledger, so a
# regeneration keeps them; neither holds a title, question, reply or key.
_REVIEWER_TASK_SET = (
    "'cover_observation','description_rewrite','cover_taste_build','cover_taste_judge'"
)
_REVIEWER_CHARGE_KEY = (
    "month TEXT NOT NULL CHECK(typeof(month)='text' AND length(month)=7 AND "
    "month GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]'), "
    f"task TEXT NOT NULL CHECK(task IN ({_REVIEWER_TASK_SET})), "
    "engine TEXT NOT NULL CHECK(engine IN ('anthropic','openai','openrouter')), "
    "model TEXT NOT NULL CHECK(typeof(model)='text' AND "
    "length(model) BETWEEN 1 AND 256)"
)
_REVIEWER_OPEN_CHARGES_SQL = (
    "CREATE TABLE reviewer_open_charges ("
    "charge_id INTEGER PRIMARY KEY, "
    f"{_REVIEWER_CHARGE_KEY}, "
    "worst_case INTEGER CHECK(worst_case IS NULL OR "
    "(typeof(worst_case)='integer' AND worst_case>=0)), "
    f"{_whole('opened_at', 0)})"
)
_REVIEWER_SPENDING_SQL = (
    "CREATE TABLE reviewer_spending ("
    f"{_REVIEWER_CHARGE_KEY}, "
    f"{_whole('questions', 1)}, "
    f"{_whole('reported', 0)}, "
    f"{_whole('unconfirmed_questions', 0)}, "
    f"{_whole('unconfirmed', 0)}, "
    f"{_whole('unpriced_questions', 0)}, "
    "PRIMARY KEY(month,task,engine,model), "
    "CHECK(unconfirmed_questions+unpriced_questions<=questions))"
)
# The owner's monthly limit in whole US dollars and its revision, which moves
# on every set, change or removal, with the owner's latest answer to asking
# first and the month and revision it was given under (ADR-0120 decisions 1
# and 20). Ledger: no row is no limit. No title, question, reply or key.
_REVIEWER_SPENDING_LIMIT_SQL = (
    "CREATE TABLE reviewer_spending_limit ("
    "singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1), "
    "limit_dollars INTEGER CHECK(limit_dollars IS NULL OR "
    "(typeof(limit_dollars)='integer' AND limit_dollars BETWEEN 1 AND 10000)), "
    f"{_whole('revision', 1)}, "
    f"{_whole('changed_at', 0)}, "
    "answer TEXT CHECK(answer IS NULL OR answer IN ('ask','without')), "
    "answer_month TEXT CHECK(answer_month IS NULL OR "
    "(typeof(answer_month)='text' AND length(answer_month)=7 AND "
    "answer_month GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]')), "
    "answer_revision INTEGER CHECK(answer_revision IS NULL OR "
    "(typeof(answer_revision)='integer' AND answer_revision>=1)), "
    "answered_at INTEGER CHECK(answered_at IS NULL OR "
    "(typeof(answered_at)='integer' AND answered_at>=0)), "
    "pressed INTEGER NOT NULL DEFAULT 0 CHECK(pressed IN (0,1)), "
    "CHECK((answer IS NULL)=(answer_month IS NULL) AND "
    "(answer IS NULL)=(answer_revision IS NULL) AND "
    "(answer IS NULL)=(answered_at IS NULL)), "
    "CHECK(answer IS NOT NULL OR pressed=0))"
)


def _month_or_null(column: str) -> str:
    return (
        f"{column} TEXT CHECK({column} IS NULL OR (typeof({column})='text' AND "
        f"length({column})=7 AND {column} GLOB '[0-9][0-9][0-9][0-9]-[01][0-9]'))"
    )


def _whole_or_null(column: str, minimum: int) -> str:
    return (
        f"{column} INTEGER CHECK({column} IS NULL OR "
        f"(typeof({column})='integer' AND {column}>={minimum}))"
    )


# Where the monthly limit stands (ADR-0120), derived: no row reads as every
# default, so a regeneration starts it empty. Whether preparation was busy at
# the last wake, and the questions and cost sent since its read began; the
# month, limit revision and limit the questions left out were last weighed
# under;
# the first refusal for not fitting, and the largest worst case refused as
# more than the whole limit, each in its month and revision; and the read
# window and its last release, for asking first.
_REVIEWER_SPENDING_STATE_SQL = (
    "CREATE TABLE reviewer_spending_state ("
    "singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1), "
    "asking INTEGER NOT NULL DEFAULT 0 CHECK(asking IN (0,1)), "
    f"{_whole_or_null('asking_since', 0)}, "
    "busy INTEGER NOT NULL DEFAULT 0 CHECK(busy IN (0,1)), "
    f"{_whole('read_questions', 0)} DEFAULT 0, "
    f"{_whole('read_cost', 0)} DEFAULT 0, "
    f"{_month_or_null('evaluated_month')}, "
    f"{_whole_or_null('evaluated_revision', 0)}, "
    "evaluated_limit INTEGER CHECK(evaluated_limit IS NULL OR "
    "(typeof(evaluated_limit)='integer' AND evaluated_limit BETWEEN 1 AND 10000)), "
    f"{_whole_or_null('reached_at', 0)}, "
    f"{_month_or_null('reached_month')}, "
    f"{_whole_or_null('reached_revision', 1)}, "
    f"{_whole_or_null('too_large', 0)}, "
    f"{_month_or_null('too_large_month')}, "
    f"{_whole_or_null('too_large_revision', 1)}, "
    f"{_whole_or_null('released_at', 0)}, "
    f"{_month_or_null('released_month')}, "
    f"{_whole_or_null('released_revision', 1)}, "
    "CHECK((evaluated_month IS NULL)=(evaluated_revision IS NULL)), "
    "CHECK(evaluated_month IS NOT NULL OR evaluated_limit IS NULL), "
    "CHECK((reached_at IS NULL)=(reached_month IS NULL) AND "
    "(reached_at IS NULL)=(reached_revision IS NULL)), "
    "CHECK((too_large IS NULL)=(too_large_month IS NULL) AND "
    "(too_large IS NULL)=(too_large_revision IS NULL)), "
    "CHECK((released_at IS NULL)=(released_month IS NULL) AND "
    "(released_at IS NULL)=(released_revision IS NULL)), "
    "CHECK(asking=0 OR asking_since IS NOT NULL))"
)
# The largest worst case opened for each task, service and model, raised as
# each question opens: the dearest question of an estimate (ADR-0120
# decision 11). NULL while the model's last lookup listed no usable price,
# the tasks the spending view names as unpriced. Derived.
_REVIEWER_QUESTION_BOUNDS_SQL = (
    "CREATE TABLE reviewer_question_bounds ("
    f"task TEXT NOT NULL CHECK(task IN ({_REVIEWER_TASK_SET})), "
    "engine TEXT NOT NULL CHECK(engine IN ('anthropic','openai','openrouter')), "
    "model TEXT NOT NULL CHECK(typeof(model)='text' AND "
    "length(model) BETWEEN 1 AND 256), "
    f"{_whole_or_null('worst_case', 0)}, "
    "PRIMARY KEY(task,engine,model))"
)
# The digests of up to two different questions in a row a service left
# unconfirmed while a limit was set; the third pauses it (decision 10).
# Derived, never kept with a charge, and gone with any confirmed answer.
_REVIEWER_UNCONFIRMED_RUNS_SQL = (
    "CREATE TABLE reviewer_unconfirmed_runs ("
    "engine TEXT PRIMARY KEY NOT NULL CHECK(engine IN "
    "('anthropic','openai','openrouter')), "
    "first TEXT NOT NULL CHECK(typeof(first)='text' AND length(first)=64 AND "
    "first NOT GLOB '*[^0-9a-f]*'), "
    "second TEXT CHECK(second IS NULL OR (typeof(second)='text' AND "
    "length(second)=64 AND second NOT GLOB '*[^0-9a-f]*' AND second<>first)))"
)


def _create_schema(connection: sqlite3.Connection) -> None:
    for statement in (
        *_DESCRIPTION_ADVICE_TABLES.values(),
        _DESCRIPTION_ADVICE_CANDIDATES_ATTEMPT_INDEX_SQL,
        *_DESCRIPTION_ADVICE_TRIGGERS.values(),
        *_COVER_TASTE_TABLES.values(),
        *_COVER_TASTE_INDEXES.values(),
        *_COVER_TASTE_TRIGGERS.values(),
    ):
        connection.execute(statement)
    """Build the exact schema and seed its singleton rows.

    The statement order below is load-bearing. `sqlite_master` row order
    follows creation order and `rootpage` follows allocation order, and
    `_validate_schema` sorts before comparing, so it will not catch a
    reordering -- only a whole-file digest will. Do not reorder or reflow.
    """
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(_REPORTS_SQL)
    connection.execute(_REPORT_BROWSE_FACTS_SQL)
    connection.execute(_REPORT_BROWSE_AUTHORS_SQL)
    connection.execute(_REPORT_VALUE_FLAGS_SQL)
    connection.execute(_REPORT_NAME_FORMS_SQL)
    connection.execute(_REPORT_MEDIA_HEALTH_SQL)
    connection.execute(REPORT_GENRE_NAMES_SQL)
    connection.execute(REPORT_GENRE_NAMES_DIGEST_INDEX_SQL)
    connection.execute(_REPORT_BROWSE_FACTS_INSERT_SQL)
    connection.execute(_CURRENT_SQL)
    connection.execute(_CURRENT_LINEAGE_SQL)
    connection.execute(_COVER_REFERENCES_SQL)
    connection.execute(_COVER_ARTIFACT_INDEX_SQL)
    connection.execute(_COVER_PREVIEW_INDEX_SQL)
    connection.execute(_PROPOSAL_SETS_SQL)
    connection.execute(_PROPOSAL_BROWSE_FACTS_SQL)
    connection.execute(_PROPOSAL_BROWSE_FACTS_INSERT_SQL)
    connection.execute(PROPOSAL_SET_GENRE_LISTS_SQL)
    connection.execute(_BROWSE_FACT_IDENTITY_SQL)
    connection.execute(
        "INSERT INTO browse_fact_identity(singleton,unicode_version,"
        "value_flag_rules) VALUES(?,?,?)",
        _SETUP_BROWSE_FACT_IDENTITY_ROW,
    )
    connection.execute(_METADATA_POLICY_DRAFTS_SQL)
    connection.execute(
        "INSERT INTO metadata_policy_drafts(policy_id,document) VALUES(?,?)",
        _SETUP_POLICY_DRAFT_ROW,
    )
    connection.execute(_METADATA_POLICY_STATE_SQL)
    connection.execute(
        "INSERT INTO metadata_policy_state(singleton,active_policy_id,generation,activated_at,posture) VALUES(?,?,?,?,?)",
        _SETUP_POLICY_STATE_ROW,
    )
    connection.execute(_METADATA_POLICY_RESOLUTIONS_SQL)
    connection.execute(_METADATA_POLICY_RESOLUTIONS_RESOLVED_INDEX_SQL)
    connection.execute(_METADATA_POLICY_TRANSITIONS_SQL)
    connection.execute(
        "INSERT INTO metadata_policy_transitions(transition_id,from_policy_id,to_policy_id,generation,state,total,acknowledged,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
        _SETUP_POLICY_TRANSITION_ROW,
    )
    connection.execute(_REVIEW_CASES_SQL)
    connection.execute(_REVIEW_CASES_LISTING_INDEX_SQL)
    connection.execute(_REVIEW_CASE_FIELD_FACTS_SQL)
    connection.execute(_REVIEW_CASE_FIELD_FACTS_INSERT_SQL)
    connection.execute(_REVIEW_POINTERS_SQL)
    connection.execute(_CURRENT_REVIEW_CASE_LINEAGES_CASE_INDEX_SQL)
    connection.execute(_CURRENT_REVIEW_PACKAGES_SQL)
    connection.execute(_CURRENT_REVIEW_PACKAGES_CASE_INDEX_SQL)
    connection.execute(_PROVIDER_RECOVERY_OUTBOX_SQL)
    connection.execute(_REVIEW_TRANSITIONS_SQL)
    connection.execute(_REVIEW_SCANS_SQL)
    connection.execute(_REVIEW_CONTROL_SQL)
    connection.execute(
        "INSERT INTO review_preparation_control(singleton,claim_sequence,last_library,circuit_failures,circuit_open_until,updated_at) VALUES(?,?,?,?,?,?)",
        _SETUP_REVIEW_CONTROL_ROW,
    )
    connection.execute(_REVIEW_OWNER_CONTROL_SQL)
    connection.execute(
        "INSERT INTO review_preparation_owner_control(singleton,paused,first_boot_acknowledged) VALUES(?,?,?)",
        _SETUP_REVIEW_OWNER_CONTROL_ROW,
    )
    connection.execute(_REVIEW_PREPARATION_PRESENTATION_SQL)
    # A derived table's other indexes precede its plain ones, so an index
    # update, which recreates only the plain ones, keeps a fresh build's
    # per-table index order (#2149).
    connection.execute(_REVIEW_PREPARATION_PRESENTATION_RECENT_INDEX_SQL)
    connection.execute(_REVIEW_PREPARATION_PRESENTATION_ACTIVE_INDEX_SQL)
    connection.execute(_REVIEW_PREPARATION_PRESENTATION_COMPLETION_INTEGRITY_INDEX_SQL)
    connection.execute(_REVIEW_PREPARATION_PRESENTATION_RUN_INDEX_SQL)
    connection.execute(_REVIEW_PREPARATION_PRESENTATION_THROUGHPUT_INDEX_SQL)
    connection.execute(_REVIEW_CONNECTION_CONDITIONS_SQL)
    connection.execute(_REVIEW_WORK_SQL)
    connection.execute(_METADATA_POLICY_TRANSITION_ITEMS_SQL)
    connection.execute(_REVIEW_ABSENCES_SQL)
    connection.execute(_REVIEW_WORK_AGED_CLAIM_INDEX_SQL)
    connection.execute(_REVIEW_WORK_DUE_PROMOTION_INDEX_SQL)
    connection.execute(_REVIEW_WORK_RECENT_CLAIM_INDEX_SQL)
    connection.execute(_REVIEW_WORK_LINEAGE_HISTORY_INDEX_SQL)
    connection.execute(_HUMAN_DECISIONS_SQL)
    connection.execute(_HUMAN_DECISIONS_CASE_DESTINATION_INDEX_SQL)
    connection.execute(_HUMAN_DECISION_EVENTS_SQL)
    connection.execute(_REVIEW_CASE_EPISODES_SQL)
    connection.execute(OWNER_ANSWER_ORDINAL_SQL)
    connection.execute(
        "INSERT INTO owner_answer_ordinal(singleton,ordinal) VALUES(?,?)",
        SETUP_OWNER_ANSWER_ORDINAL_ROW,
    )
    connection.execute(OWNER_FIELD_EVENTS_SQL)
    connection.execute(OWNER_FIELD_EVENTS_KEY_INDEX_SQL)
    connection.execute(OWNER_FIELD_EVENTS_REQUEST_INDEX_SQL)
    connection.execute(_COVER_CONSIDERATIONS_SQL)
    connection.execute(_COVER_CONSIDERATIONS_CASE_INDEX_SQL)
    connection.execute(_COVER_CONSIDERATIONS_CURRENTNESS_INDEX_SQL)
    connection.execute(_CURRENT_COVER_CONSIDERATIONS_SQL)
    connection.execute(_OWNER_COVER_SELECTIONS_SQL)
    connection.execute(_AUTOMATIC_COVER_SELECTIONS_SQL)
    connection.execute(_AUTOMATIC_COVER_SELECTIONS_CONSIDERATION_INDEX_SQL)
    for sql in _COVER_POINTERS_SQL.values():
        connection.execute(sql)
    connection.execute(OWNER_FIELD_ANSWERS_SQL)
    connection.execute(OWNER_LIBRARY_EDITS_SQL)
    connection.execute(OWNER_LIBRARY_EDITS_KEY_INDEX_SQL)
    for statement in OWNER_LIBRARY_EDIT_TRIGGERS.values():
        connection.execute(statement)
    connection.execute(GENRE_LIST_CHANGES_SQL)
    for statement in GENRE_LIST_CHANGE_TRIGGERS.values():
        connection.execute(statement)
    connection.execute(GENRE_ANSWER_APPLICATIONS_SQL)
    connection.execute(GENRE_ANSWER_APPLICATION_WORKS_SQL)
    connection.execute(GENRE_ANSWER_APPLICATION_WORKS_ITEM_INDEX_SQL)
    for statement in GENRE_ANSWER_TRIGGERS.values():
        connection.execute(statement)
    connection.execute(_COVER_CONSIDERATION_EVENTS_SQL)
    connection.execute(_COVER_CONSIDERATION_EVENTS_CONSIDERATION_KIND_INDEX_SQL)
    connection.execute(_AUTOMATIC_DECISIONS_SQL)
    connection.execute(_AUTOMATIC_SAFETY_SQL)
    connection.execute(
        "INSERT INTO automatic_safety_state(singleton,paused,global_suspension,category_suspensions_document,updated_at) VALUES(?,?,?,?,?)",
        _SETUP_AUTOMATIC_SAFETY_ROW,
    )
    connection.execute(_FIELD_EFFECT_CONTROL_SQL)
    connection.execute(
        "INSERT INTO field_effect_control(singleton,paused,updated_at) VALUES(?,?,?)",
        _SETUP_FIELD_EFFECT_CONTROL_ROW,
    )
    connection.execute(_FIELD_EFFECT_SUSPENSIONS_SQL)
    connection.execute(FIELD_EFFECT_HOLD_STEPS_SQL)
    connection.execute(_FIELD_EFFECT_AUTHORITIES_SQL)
    connection.execute(_FIELD_EFFECT_CONSENTS_SQL)
    connection.execute(FIELD_EFFECT_CONSENT_LIBRARIES_SQL)
    connection.execute(_FIELD_EFFECTS_SQL)
    connection.execute(_FIELD_EFFECTS_DECISION_INDEX_SQL)
    connection.execute(_FIELD_EFFECTS_COMPANION_DECISION_INDEX_SQL)
    connection.execute(_FIELD_EFFECTS_READY_INDEX_SQL)
    connection.execute(_FIELD_EFFECTS_WAITING_INDEX_SQL)
    connection.execute(_FIELD_EFFECTS_TARGET_INDEX_SQL)
    for statement in _DESCRIPTION_DECISION_INDEXES.values():
        connection.execute(statement)
    connection.execute(_FIELD_EFFECT_EVENTS_SQL)
    connection.execute(_FIELD_EFFECT_NO_CHANGES_SQL)
    connection.execute(FIELD_EFFECT_NO_CHANGES_KEY_INDEX_SQL)
    connection.execute(_FIELD_EFFECT_ACTIONS_SQL)
    connection.execute(_FIELD_EFFECT_CLEANUPS_SQL)
    connection.execute(_RETAINED_COVER_BINDINGS_SQL)
    connection.execute(_RETAINED_COVER_BINDINGS_TARGET_INDEX_SQL)
    connection.execute(_RETAINED_COVER_BINDINGS_DIGEST_INDEX_SQL)
    connection.execute(_RETAINED_COVER_REMOVALS_SQL)
    connection.execute(_RETAINED_COVER_LISTINGS_SQL)
    connection.execute(_OWNER_SETTINGS_SQL)
    connection.execute(_OWNER_SETTING_SECRETS_SQL)
    connection.execute(_REVIEWER_ACCESS_SQL)
    connection.execute(_REVIEWER_ACCESS_SECRETS_SQL)
    connection.execute(_REVIEWER_SERVICE_HOLDS_SQL)
    connection.execute(_REVIEWER_OPEN_CHARGES_SQL)
    connection.execute(_REVIEWER_SPENDING_SQL)
    connection.execute(_REVIEWER_SPENDING_LIMIT_SQL)
    connection.execute(_REVIEWER_SPENDING_STATE_SQL)
    connection.execute(_REVIEWER_QUESTION_BOUNDS_SQL)
    connection.execute(_REVIEWER_UNCONFIRMED_RUNS_SQL)
    connection.execute(_SHADOW_DECISION_OUTCOMES_SQL)
    connection.execute(_SHADOW_DECISION_OUTCOMES_CASE_HISTORY_INDEX_SQL)
    connection.execute(_SHADOW_OUTCOME_FIELD_FACTS_SQL)
    connection.execute(_SHADOW_OUTCOME_FIELD_FACTS_CASE_INDEX_SQL)
    connection.execute(_SHADOW_OUTCOME_FIELD_FACTS_INSERT_SQL)
    connection.execute(_LEVEL_PROPOSAL_SETS_SQL)
    connection.execute(_LEVEL_DECISION_NOTES_SQL)
    connection.execute(_REVIEW_CASE_LEVEL_OFFERS_SQL)
    connection.execute(_REVIEW_CASE_LEVEL_RECONCILIATION_SQL)
    connection.execute(_NO_UPDATE_SQL)
    connection.execute(_COVER_NO_UPDATE_SQL)
    connection.execute(_COVER_NO_DELETE_SQL)
    connection.execute(_PROPOSAL_NO_UPDATE_SQL)
    connection.execute(_PROPOSAL_NO_DELETE_SQL)
    connection.execute(_METADATA_POLICY_DRAFT_NO_UPDATE_SQL)
    connection.execute(_METADATA_POLICY_DRAFT_NO_DELETE_SQL)
    connection.execute(_REVIEW_NO_UPDATE_SQL)
    connection.execute(_REVIEW_NO_DELETE_SQL)
    connection.execute(_REVIEW_TRANSITION_NO_UPDATE_SQL)
    connection.execute(_REVIEW_TRANSITION_NO_DELETE_SQL)
    connection.execute(_HUMAN_DECISION_NO_UPDATE_SQL)
    connection.execute(_HUMAN_DECISION_NO_DELETE_SQL)
    for sql in OWNER_FIELD_EVENT_TRIGGERS.values():
        connection.execute(sql)
    # C4' question check (#2040).
    connection.execute(CARRY_OUTCOMES_SQL)
    for sql in CARRY_OUTCOME_TRIGGERS.values():
        connection.execute(sql)
    connection.execute(_HUMAN_DECISION_EVENT_NO_UPDATE_SQL)
    connection.execute(_HUMAN_DECISION_EVENT_NO_DELETE_SQL)
    connection.execute(_COVER_CONSIDERATION_NO_UPDATE_SQL)
    connection.execute(_COVER_CONSIDERATION_NO_DELETE_SQL)
    for sql in _COVER_SELECTION_TRIGGERS.values():
        connection.execute(sql)
    connection.execute(_COVER_CONSIDERATION_EVENT_NO_UPDATE_SQL)
    connection.execute(_COVER_CONSIDERATION_EVENT_NO_DELETE_SQL)
    connection.execute(_RETAINED_COVER_BINDING_NO_UPDATE_SQL)
    connection.execute(_RETAINED_COVER_BINDING_NO_DELETE_SQL)
    connection.execute(_RETAINED_COVER_LISTING_NO_UPDATE_SQL)
    connection.execute(_RETAINED_COVER_LISTING_NO_DELETE_SQL)
    connection.execute(_AUTOMATIC_DECISION_NO_UPDATE_SQL)
    connection.execute(_AUTOMATIC_DECISION_NO_DELETE_SQL)
    connection.execute(_FIELD_EFFECT_EVENT_NO_UPDATE_SQL)
    connection.execute(_FIELD_EFFECT_EVENT_NO_DELETE_SQL)
    connection.execute(_FIELD_EFFECT_NO_CHANGE_NO_UPDATE_SQL)
    connection.execute(_FIELD_EFFECT_NO_CHANGE_NO_DELETE_SQL)
    connection.execute(_SHADOW_DECISION_OUTCOME_NO_UPDATE_SQL)
    connection.execute(_SHADOW_DECISION_OUTCOME_NO_DELETE_SQL)
    connection.execute(_LEVEL_PROPOSAL_SET_NO_UPDATE_SQL)
    connection.execute(_LEVEL_PROPOSAL_SET_NO_DELETE_SQL)
    connection.execute(_LEVEL_DECISION_NOTE_NO_UPDATE_SQL)
    connection.execute(_LEVEL_DECISION_NOTE_NO_DELETE_SQL)
    connection.execute(_REVIEW_CASE_LEVEL_OFFER_NO_UPDATE_SQL)
    connection.execute(_REVIEW_CASE_LEVEL_OFFER_NO_DELETE_SQL)
    connection.execute(_NO_DELETE_SQL)
    _create_attention_facts(connection)
    connection.execute(_LIBRARY_VISIT_SQL)
    connection.execute(_IDENTIFIER_IMPORTS_SQL)
    connection.execute(_IDENTIFIER_IMPORT_NO_UPDATE_SQL)
    connection.execute(_IDENTIFIER_IMPORT_NO_DELETE_SQL)
    connection.execute(_IDENTIFIER_IMPORT_EVENTS_SQL)
    connection.execute(_IDENTIFIER_IMPORT_EVENT_NO_UPDATE_SQL)
    connection.execute(_IDENTIFIER_IMPORT_EVENT_NO_DELETE_SQL)
    connection.execute(_OWNER_LINKS_SQL)
    connection.execute(_OWNER_LINK_SEQUENCE_SQL)
    connection.execute(_OWNER_LINK_NO_UPDATE_SQL)
    connection.execute(_OWNER_LINK_NO_DELETE_SQL)
    connection.execute(_OWNER_LINKS_IMPORT_INDEX_SQL)
    connection.execute(_CURRENT_OWNER_LINKS_SQL)
    connection.execute(REVIEWER_REQUESTS_SQL)
    # After every seed row, so a fresh schema stamps none (#2108).
    for _kind, _name, created in _CHANGE_NUMBER_OBJECTS:
        if created is not None:
            connection.execute(created)
    _create_ledger_state(connection)
    connection.commit()


def _validate_existing_read_only(
    path: Path, descriptor: int, documents: ActivityDocuments | None = None
) -> None:
    absolute = str(path.absolute())
    uri = f"file:{quote(absolute, safe='/')}?mode=ro"
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(uri, uri=True, isolation_level=None)
        _validate_connection_binding(connection, path, descriptor)
        _register_casefold(connection)
        # One read transaction for the whole validation. The cross-table checks
        # below compare rows a live sibling commits together, so reading them
        # statement by statement would compare a row from before a commit with
        # one from after it and reject a database that was never inconsistent.
        connection.execute("BEGIN")
        connection.execute("PRAGMA schema_version").fetchone()
        _validate_schema(connection, documents, read_only=True)
    finally:
        if connection is not None:
            try:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
            finally:
                connection.close()


def _named_objects(
    kind: str, statements: dict[str, str]
) -> Iterator[tuple[str, str, str | None]]:
    return ((kind, name, statement) for name, statement in statements.items())


def _cover_taste_objects() -> tuple[tuple[str, str, str | None], ...]:
    """The taste profile's tables, their key indexes and triggers (#1372)."""
    return (
        *_named_objects("table", _COVER_TASTE_TABLES),
        ("index", "sqlite_autoindex_reviewer_task_requests_1", None),
        ("index", "sqlite_autoindex_cover_taste_builds_1", None),
        ("index", "sqlite_autoindex_cover_taste_builds_2", None),
        ("index", "sqlite_autoindex_cover_taste_profile_versions_1", None),
        ("index", "sqlite_autoindex_cover_taste_judgements_1", None),
        ("index", "sqlite_autoindex_cover_taste_judgements_2", None),
        ("index", "sqlite_autoindex_cover_taste_verdicts_1", None),
        ("index", "sqlite_autoindex_cover_taste_verdicts_2", None),
        ("index", "sqlite_autoindex_cover_automatic_held_1", None),
        *_named_objects("index", _COVER_TASTE_INDEXES),
        *_named_objects("trigger", _COVER_TASTE_TRIGGERS),
    )


def _description_advice_objects() -> tuple[tuple[str, str, str | None], ...]:
    """Description advice tables, their indexes and triggers."""
    return (
        *(
            ("table", name, statement)
            for name, statement in _DESCRIPTION_ADVICE_TABLES.items()
        ),
        *(
            ("index", f"sqlite_autoindex_{name}_1", None)
            for name in _DESCRIPTION_ADVICE_TABLES
        ),
        ("index", "sqlite_autoindex_owner_authored_descriptions_2", None),
        ("index", "sqlite_autoindex_owner_authored_descriptions_3", None),
        ("index", "sqlite_autoindex_automatic_description_decisions_2", None),
        (
            "index",
            "description_advice_candidates_attempt",
            _DESCRIPTION_ADVICE_CANDIDATES_ATTEMPT_INDEX_SQL,
        ),
        *_named_objects("index", _DESCRIPTION_DECISION_INDEXES),
        *_named_objects("trigger", _DESCRIPTION_ADVICE_TRIGGERS),
    )


def _current_pointer_objects() -> tuple[tuple[str, str, str | None], ...]:
    """Current-report and current-review pointer tables and their indexes."""
    return (
        ("table", "current_metadata_reports", _CURRENT_SQL),
        ("table", "current_metadata_report_lineages", _CURRENT_LINEAGE_SQL),
        ("table", "current_review_case_lineages", _REVIEW_POINTERS_SQL),
        ("table", "current_review_packages", _CURRENT_REVIEW_PACKAGES_SQL),
        *_PACKAGE_POSITION_OBJECTS,
        ("table", "provider_recovery_outbox", _PROVIDER_RECOVERY_OUTBOX_SQL),
        ("index", "sqlite_autoindex_current_metadata_reports_1", None),
        ("index", "sqlite_autoindex_current_metadata_report_lineages_1", None),
        ("index", "sqlite_autoindex_current_review_case_lineages_1", None),
        ("index", "sqlite_autoindex_current_review_packages_1", None),
        (
            "index",
            "current_review_case_lineages_case",
            _CURRENT_REVIEW_CASE_LINEAGES_CASE_INDEX_SQL,
        ),
        (
            "index",
            "current_review_packages_case",
            _CURRENT_REVIEW_PACKAGES_CASE_INDEX_SQL,
        ),
        ("index", "sqlite_autoindex_provider_recovery_outbox_1", None),
    )


def _cover_objects() -> tuple[tuple[str, str, str | None], ...]:
    """Cover reference, consideration, authority and retained-cover objects."""
    return (
        ("table", "cover_considerations", _COVER_CONSIDERATIONS_SQL),
        (
            "table",
            "current_cover_considerations",
            _CURRENT_COVER_CONSIDERATIONS_SQL,
        ),
        ("table", "owner_cover_selections", _OWNER_COVER_SELECTIONS_SQL),
        ("table", "automatic_cover_selections", _AUTOMATIC_COVER_SELECTIONS_SQL),
        *(
            ("table", f"{kind}_cover_pointers", sql)
            for kind, sql in _COVER_POINTERS_SQL.items()
        ),
        ("table", "cover_consideration_events", _COVER_CONSIDERATION_EVENTS_SQL),
        ("table", "retained_cover_bindings", _RETAINED_COVER_BINDINGS_SQL),
        ("table", "retained_cover_removals", _RETAINED_COVER_REMOVALS_SQL),
        ("table", "retained_cover_listings", _RETAINED_COVER_LISTINGS_SQL),
        ("index", "sqlite_autoindex_retained_cover_listings_2", None),
        ("table", "metadata_report_cover_references", _COVER_REFERENCES_SQL),
        ("index", "sqlite_autoindex_metadata_report_cover_references_1", None),
        (
            "index",
            "metadata_report_cover_references_artifact_id",
            _COVER_ARTIFACT_INDEX_SQL,
        ),
        (
            "index",
            "metadata_report_cover_references_preview_digest",
            _COVER_PREVIEW_INDEX_SQL,
        ),
        ("index", "sqlite_autoindex_cover_considerations_1", None),
        ("index", "cover_considerations_case", _COVER_CONSIDERATIONS_CASE_INDEX_SQL),
        (
            "index",
            "cover_considerations_currentness",
            _COVER_CONSIDERATIONS_CURRENTNESS_INDEX_SQL,
        ),
        (
            "index",
            "automatic_cover_selections_consideration",
            _AUTOMATIC_COVER_SELECTIONS_CONSIDERATION_INDEX_SQL,
        ),
        (
            "index",
            "cover_consideration_events_consideration_kind",
            _COVER_CONSIDERATION_EVENTS_CONSIDERATION_KIND_INDEX_SQL,
        ),
        ("index", "sqlite_autoindex_current_cover_considerations_1", None),
        ("index", "sqlite_autoindex_current_cover_considerations_2", None),
        *(
            ("index", f"sqlite_autoindex_{kind}_cover_{table}_{number}", None)
            for kind in ("owner", "automatic")
            for table in ("selections", "pointers")
            for number in (1, 2)
        ),
        ("index", "sqlite_autoindex_cover_consideration_events_1", None),
        (
            "index",
            "retained_cover_bindings_target",
            _RETAINED_COVER_BINDINGS_TARGET_INDEX_SQL,
        ),
        (
            "index",
            "retained_cover_bindings_digest",
            _RETAINED_COVER_BINDINGS_DIGEST_INDEX_SQL,
        ),
        (
            "trigger",
            "metadata_report_cover_references_no_delete",
            _COVER_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "metadata_report_cover_references_no_update",
            _COVER_NO_UPDATE_SQL,
        ),
        (
            "trigger",
            "cover_considerations_no_delete",
            _COVER_CONSIDERATION_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "cover_considerations_no_update",
            _COVER_CONSIDERATION_NO_UPDATE_SQL,
        ),
        *_named_objects("trigger", _COVER_SELECTION_TRIGGERS),
        (
            "trigger",
            "cover_consideration_events_no_delete",
            _COVER_CONSIDERATION_EVENT_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "cover_consideration_events_no_update",
            _COVER_CONSIDERATION_EVENT_NO_UPDATE_SQL,
        ),
        (
            "trigger",
            "retained_cover_bindings_no_delete",
            _RETAINED_COVER_BINDING_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "retained_cover_bindings_no_update",
            _RETAINED_COVER_BINDING_NO_UPDATE_SQL,
        ),
        (
            "trigger",
            "retained_cover_listings_no_delete",
            _RETAINED_COVER_LISTING_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "retained_cover_listings_no_update",
            _RETAINED_COVER_LISTING_NO_UPDATE_SQL,
        ),
    )


def _decision_and_field_effect_objects() -> tuple[tuple[str, str, str | None], ...]:
    """Human and automatic decision tables and the field-effect tables."""
    return (
        ("table", "human_decision_events", _HUMAN_DECISION_EVENTS_SQL),
        ("table", "human_decisions", _HUMAN_DECISIONS_SQL),
        ("table", "review_case_episodes", _REVIEW_CASE_EPISODES_SQL),
        ("table", "owner_answer_ordinal", OWNER_ANSWER_ORDINAL_SQL),
        ("table", "owner_field_answers", OWNER_FIELD_ANSWERS_SQL),
        ("index", "sqlite_autoindex_owner_field_answers_1", None),
        ("index", "sqlite_autoindex_owner_field_answers_2", None),
        ("index", "sqlite_autoindex_owner_field_answers_3", None),
        ("table", "owner_field_events", OWNER_FIELD_EVENTS_SQL),
        ("index", "sqlite_autoindex_owner_field_events_1", None),
        ("index", "owner_field_events_key", OWNER_FIELD_EVENTS_KEY_INDEX_SQL),
        ("index", "owner_field_events_request", OWNER_FIELD_EVENTS_REQUEST_INDEX_SQL),
        *_named_objects("trigger", OWNER_FIELD_EVENT_TRIGGERS),
        ("table", "owner_library_edits", OWNER_LIBRARY_EDITS_SQL),
        ("index", "sqlite_autoindex_owner_library_edits_2", None),
        ("index", "owner_library_edits_key", OWNER_LIBRARY_EDITS_KEY_INDEX_SQL),
        (
            "index",
            "field_effect_no_changes_key",
            FIELD_EFFECT_NO_CHANGES_KEY_INDEX_SQL,
        ),
        *_named_objects("trigger", OWNER_LIBRARY_EDIT_TRIGGERS),
        ("table", "genre_list_changes", GENRE_LIST_CHANGES_SQL),
        ("index", "sqlite_autoindex_genre_list_changes_1", None),
        *_named_objects("trigger", GENRE_LIST_CHANGE_TRIGGERS),
        ("table", "genre_answer_applications", GENRE_ANSWER_APPLICATIONS_SQL),
        ("index", "sqlite_autoindex_genre_answer_applications_1", None),
        ("index", "sqlite_autoindex_genre_answer_applications_2", None),
        (
            "table",
            "genre_answer_application_works",
            GENRE_ANSWER_APPLICATION_WORKS_SQL,
        ),
        ("index", "sqlite_autoindex_genre_answer_application_works_1", None),
        ("index", "sqlite_autoindex_genre_answer_application_works_2", None),
        (
            "index",
            "genre_answer_application_works_item",
            GENRE_ANSWER_APPLICATION_WORKS_ITEM_INDEX_SQL,
        ),
        *_named_objects("trigger", GENRE_ANSWER_TRIGGERS),
        ("table", "automatic_decisions", _AUTOMATIC_DECISIONS_SQL),
        ("table", "automatic_safety_state", _AUTOMATIC_SAFETY_SQL),
        ("table", "field_effect_control", _FIELD_EFFECT_CONTROL_SQL),
        ("table", "library_visit", _LIBRARY_VISIT_SQL),
        ("table", "owner_links", _OWNER_LINKS_SQL),
        ("index", "sqlite_autoindex_owner_links_1", None),
        ("index", "sqlite_autoindex_owner_links_2", None),
        ("index", "sqlite_autoindex_owner_links_3", None),
        ("trigger", "owner_links_validate_insert", _OWNER_LINK_SEQUENCE_SQL),
        ("trigger", "owner_links_no_update", _OWNER_LINK_NO_UPDATE_SQL),
        ("trigger", "owner_links_no_delete", _OWNER_LINK_NO_DELETE_SQL),
        ("view", "current_owner_links", _CURRENT_OWNER_LINKS_SQL),
        ("index", "owner_links_import", _OWNER_LINKS_IMPORT_INDEX_SQL),
        ("table", "identifier_imports", _IDENTIFIER_IMPORTS_SQL),
        ("index", "sqlite_autoindex_identifier_imports_1", None),
        ("index", "sqlite_autoindex_identifier_imports_2", None),
        ("index", "sqlite_autoindex_identifier_imports_3", None),
        ("trigger", "identifier_imports_no_update", _IDENTIFIER_IMPORT_NO_UPDATE_SQL),
        ("trigger", "identifier_imports_no_delete", _IDENTIFIER_IMPORT_NO_DELETE_SQL),
        ("table", "identifier_import_events", _IDENTIFIER_IMPORT_EVENTS_SQL),
        ("index", "sqlite_autoindex_identifier_import_events_1", None),
        ("index", "sqlite_autoindex_identifier_import_events_2", None),
        ("index", "sqlite_autoindex_identifier_import_events_3", None),
        (
            "trigger",
            "identifier_import_events_no_update",
            _IDENTIFIER_IMPORT_EVENT_NO_UPDATE_SQL,
        ),
        (
            "trigger",
            "identifier_import_events_no_delete",
            _IDENTIFIER_IMPORT_EVENT_NO_DELETE_SQL,
        ),
        ("table", "field_effect_suspensions", _FIELD_EFFECT_SUSPENSIONS_SQL),
        ("table", "field_effect_hold_steps", FIELD_EFFECT_HOLD_STEPS_SQL),
        ("table", "field_effect_actions", _FIELD_EFFECT_ACTIONS_SQL),
        ("table", "field_effect_authorities", _FIELD_EFFECT_AUTHORITIES_SQL),
        ("table", "field_effect_cleanups", _FIELD_EFFECT_CLEANUPS_SQL),
        ("table", "field_effect_consents", _FIELD_EFFECT_CONSENTS_SQL),
        (
            "table",
            "field_effect_consent_libraries",
            FIELD_EFFECT_CONSENT_LIBRARIES_SQL,
        ),
        ("table", "field_effect_events", _FIELD_EFFECT_EVENTS_SQL),
        ("table", "field_effect_no_changes", _FIELD_EFFECT_NO_CHANGES_SQL),
        ("table", "field_effects", _FIELD_EFFECTS_SQL),
        ("index", "sqlite_autoindex_human_decision_events_1", None),
        ("index", "sqlite_autoindex_human_decision_events_2", None),
        ("index", "sqlite_autoindex_human_decisions_1", None),
        ("index", "sqlite_autoindex_human_decisions_2", None),
        (
            "index",
            "human_decisions_case_destination",
            _HUMAN_DECISIONS_CASE_DESTINATION_INDEX_SQL,
        ),
        ("index", "sqlite_autoindex_automatic_decisions_1", None),
        ("index", "sqlite_autoindex_automatic_decisions_2", None),
        ("index", "sqlite_autoindex_automatic_decisions_3", None),
        ("index", "sqlite_autoindex_field_effect_events_1", None),
        ("index", "sqlite_autoindex_field_effect_events_2", None),
        # WITHOUT ROWID is deliberate: only the explicit unique event identity
        # has an autoindex; the primary key does not.
        ("index", "sqlite_autoindex_field_effect_no_changes_2", None),
        ("index", "sqlite_autoindex_field_effect_suspensions_1", None),
        ("index", "sqlite_autoindex_field_effect_actions_1", None),
        ("index", "sqlite_autoindex_field_effect_actions_2", None),
        ("index", "sqlite_autoindex_field_effect_authorities_1", None),
        ("index", "sqlite_autoindex_field_effect_cleanups_1", None),
        ("index", "sqlite_autoindex_field_effect_consents_1", None),
        ("index", "sqlite_autoindex_field_effects_1", None),
        ("index", "field_effects_decision", _FIELD_EFFECTS_DECISION_INDEX_SQL),
        (
            "index",
            "field_effects_companion_decision",
            _FIELD_EFFECTS_COMPANION_DECISION_INDEX_SQL,
        ),
        ("index", "field_effects_ready", _FIELD_EFFECTS_READY_INDEX_SQL),
        ("index", "field_effects_waiting", _FIELD_EFFECTS_WAITING_INDEX_SQL),
        ("index", "field_effects_target", _FIELD_EFFECTS_TARGET_INDEX_SQL),
        (
            "trigger",
            "human_decision_events_no_delete",
            _HUMAN_DECISION_EVENT_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "human_decision_events_no_update",
            _HUMAN_DECISION_EVENT_NO_UPDATE_SQL,
        ),
        ("trigger", "human_decisions_no_delete", _HUMAN_DECISION_NO_DELETE_SQL),
        ("trigger", "human_decisions_no_update", _HUMAN_DECISION_NO_UPDATE_SQL),
        (
            "trigger",
            "automatic_decisions_no_delete",
            _AUTOMATIC_DECISION_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "automatic_decisions_no_update",
            _AUTOMATIC_DECISION_NO_UPDATE_SQL,
        ),
        (
            "trigger",
            "field_effect_events_no_delete",
            _FIELD_EFFECT_EVENT_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "field_effect_events_no_update",
            _FIELD_EFFECT_EVENT_NO_UPDATE_SQL,
        ),
        (
            "trigger",
            "field_effect_no_changes_no_delete",
            _FIELD_EFFECT_NO_CHANGE_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "field_effect_no_changes_no_update",
            _FIELD_EFFECT_NO_CHANGE_NO_UPDATE_SQL,
        ),
    )


def _report_and_setting_objects() -> tuple[tuple[str, str, str | None], ...]:
    """Metadata report, metadata policy, owner setting and reviewer access objects."""
    return (
        ("table", "metadata_reports", _REPORTS_SQL),
        ("table", "metadata_report_browse_facts", _REPORT_BROWSE_FACTS_SQL),
        ("table", "metadata_report_browse_authors", _REPORT_BROWSE_AUTHORS_SQL),
        ("table", "metadata_report_value_flags", _REPORT_VALUE_FLAGS_SQL),
        ("table", "metadata_report_name_forms", _REPORT_NAME_FORMS_SQL),
        ("table", "metadata_report_media_health", _REPORT_MEDIA_HEALTH_SQL),
        ("table", "metadata_report_genre_names", REPORT_GENRE_NAMES_SQL),
        (
            "index",
            "metadata_report_genre_names_digest",
            REPORT_GENRE_NAMES_DIGEST_INDEX_SQL,
        ),
        ("table", "metadata_policy_drafts", _METADATA_POLICY_DRAFTS_SQL),
        ("table", "metadata_policy_resolutions", _METADATA_POLICY_RESOLUTIONS_SQL),
        ("table", "metadata_policy_state", _METADATA_POLICY_STATE_SQL),
        ("table", "metadata_policy_transitions", _METADATA_POLICY_TRANSITIONS_SQL),
        (
            "table",
            "metadata_policy_transition_items",
            _METADATA_POLICY_TRANSITION_ITEMS_SQL,
        ),
        ("table", "owner_setting_secrets", _OWNER_SETTING_SECRETS_SQL),
        ("table", "owner_settings", _OWNER_SETTINGS_SQL),
        ("table", "reviewer_access", _REVIEWER_ACCESS_SQL),
        ("table", "reviewer_access_secrets", _REVIEWER_ACCESS_SECRETS_SQL),
        ("table", "reviewer_service_holds", _REVIEWER_SERVICE_HOLDS_SQL),
        ("table", "reviewer_open_charges", _REVIEWER_OPEN_CHARGES_SQL),
        ("table", "reviewer_spending", _REVIEWER_SPENDING_SQL),
        ("table", "reviewer_spending_limit", _REVIEWER_SPENDING_LIMIT_SQL),
        ("table", "reviewer_spending_state", _REVIEWER_SPENDING_STATE_SQL),
        ("table", "reviewer_question_bounds", _REVIEWER_QUESTION_BOUNDS_SQL),
        ("table", "reviewer_unconfirmed_runs", _REVIEWER_UNCONFIRMED_RUNS_SQL),
        ("index", "sqlite_autoindex_metadata_reports_1", None),
        ("index", "sqlite_autoindex_metadata_reports_2", None),
        ("index", "sqlite_autoindex_metadata_policy_drafts_1", None),
        ("index", "sqlite_autoindex_metadata_policy_resolutions_1", None),
        (
            "index",
            "metadata_policy_resolutions_resolved",
            _METADATA_POLICY_RESOLUTIONS_RESOLVED_INDEX_SQL,
        ),
        ("index", "sqlite_autoindex_metadata_policy_transitions_1", None),
        ("index", "sqlite_autoindex_metadata_policy_transitions_2", None),
        ("index", "sqlite_autoindex_metadata_policy_transition_items_1", None),
        ("index", "sqlite_autoindex_owner_setting_secrets_1", None),
        ("index", "sqlite_autoindex_reviewer_access_secrets_1", None),
        ("index", "sqlite_autoindex_reviewer_service_holds_1", None),
        ("index", "sqlite_autoindex_reviewer_spending_1", None),
        ("index", "sqlite_autoindex_reviewer_question_bounds_1", None),
        ("index", "sqlite_autoindex_reviewer_unconfirmed_runs_1", None),
        ("trigger", "metadata_reports_no_delete", _NO_DELETE_SQL),
        (
            "trigger",
            "metadata_reports_project_browse_facts",
            _REPORT_BROWSE_FACTS_INSERT_SQL,
        ),
        ("trigger", "metadata_reports_no_update", _NO_UPDATE_SQL),
        (
            "trigger",
            "metadata_policy_drafts_no_delete",
            _METADATA_POLICY_DRAFT_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "metadata_policy_drafts_no_update",
            _METADATA_POLICY_DRAFT_NO_UPDATE_SQL,
        ),
    )


def _review_objects() -> tuple[tuple[str, str, str | None], ...]:
    """Proposal, review case, review preparation, shadow outcome and level objects."""
    return (
        ("table", "proposal_sets", _PROPOSAL_SETS_SQL),
        ("table", "proposal_set_browse_facts", _PROPOSAL_BROWSE_FACTS_SQL),
        ("table", "proposal_set_genre_lists", PROPOSAL_SET_GENRE_LISTS_SQL),
        ("table", "browse_fact_identity", _BROWSE_FACT_IDENTITY_SQL),
        ("table", "review_case_transitions", _REVIEW_TRANSITIONS_SQL),
        ("table", "review_cases", _REVIEW_CASES_SQL),
        ("table", "review_case_field_facts", _REVIEW_CASE_FIELD_FACTS_SQL),
        ("table", "review_preparation_control", _REVIEW_CONTROL_SQL),
        ("table", "review_preparation_owner_control", _REVIEW_OWNER_CONTROL_SQL),
        (
            "table",
            "review_preparation_presentation",
            _REVIEW_PREPARATION_PRESENTATION_SQL,
        ),
        (
            "table",
            "review_preparation_connection_conditions",
            _REVIEW_CONNECTION_CONDITIONS_SQL,
        ),
        ("table", "review_preparation_scans", _REVIEW_SCANS_SQL),
        ("table", "review_preparation_absences", _REVIEW_ABSENCES_SQL),
        ("table", "review_preparation_work", _REVIEW_WORK_SQL),
        ("table", "shadow_decision_outcomes", _SHADOW_DECISION_OUTCOMES_SQL),
        (
            "table",
            "shadow_outcome_field_facts",
            _SHADOW_OUTCOME_FIELD_FACTS_SQL,
        ),
        ("table", "level_proposal_sets", _LEVEL_PROPOSAL_SETS_SQL),
        ("index", "sqlite_autoindex_level_proposal_sets_1", None),
        ("table", "level_decision_notes", _LEVEL_DECISION_NOTES_SQL),
        ("index", "sqlite_autoindex_level_decision_notes_1", None),
        ("table", "review_case_level_offers", _REVIEW_CASE_LEVEL_OFFERS_SQL),
        ("index", "sqlite_autoindex_review_case_level_offers_1", None),
        (
            "table",
            "review_case_level_reconciliation",
            _REVIEW_CASE_LEVEL_RECONCILIATION_SQL,
        ),
        ("index", "sqlite_autoindex_proposal_sets_1", None),
        ("index", "sqlite_autoindex_review_cases_1", None),
        ("index", "review_cases_listing", _REVIEW_CASES_LISTING_INDEX_SQL),
        ("index", "sqlite_autoindex_review_case_transitions_1", None),
        ("index", "sqlite_autoindex_review_case_transitions_2", None),
        ("index", "sqlite_autoindex_review_preparation_absences_1", None),
        (
            "index",
            "sqlite_autoindex_review_preparation_connection_conditions_1",
            None,
        ),
        ("index", "sqlite_autoindex_review_preparation_scans_1", None),
        ("index", "sqlite_autoindex_review_preparation_presentation_1", None),
        ("index", "sqlite_autoindex_review_preparation_work_1", None),
        ("index", "sqlite_autoindex_review_preparation_work_2", None),
        (
            "index",
            "review_preparation_presentation_active",
            _REVIEW_PREPARATION_PRESENTATION_ACTIVE_INDEX_SQL,
        ),
        (
            "index",
            "review_preparation_presentation_completion_integrity",
            _REVIEW_PREPARATION_PRESENTATION_COMPLETION_INTEGRITY_INDEX_SQL,
        ),
        (
            "index",
            "review_preparation_presentation_recent",
            _REVIEW_PREPARATION_PRESENTATION_RECENT_INDEX_SQL,
        ),
        (
            "index",
            "review_preparation_presentation_run",
            _REVIEW_PREPARATION_PRESENTATION_RUN_INDEX_SQL,
        ),
        (
            "index",
            "review_preparation_presentation_throughput",
            _REVIEW_PREPARATION_PRESENTATION_THROUGHPUT_INDEX_SQL,
        ),
        (
            "index",
            "review_preparation_work_aged_claim",
            _REVIEW_WORK_AGED_CLAIM_INDEX_SQL,
        ),
        (
            "index",
            "review_preparation_work_due_promotion",
            _REVIEW_WORK_DUE_PROMOTION_INDEX_SQL,
        ),
        (
            "index",
            "review_preparation_work_recent_claim",
            _REVIEW_WORK_RECENT_CLAIM_INDEX_SQL,
        ),
        (
            "index",
            "review_preparation_work_lineage_history",
            _REVIEW_WORK_LINEAGE_HISTORY_INDEX_SQL,
        ),
        ("index", "sqlite_autoindex_shadow_decision_outcomes_1", None),
        (
            "index",
            "shadow_decision_outcomes_case_history",
            _SHADOW_DECISION_OUTCOMES_CASE_HISTORY_INDEX_SQL,
        ),
        (
            "index",
            "shadow_outcome_field_facts_case",
            _SHADOW_OUTCOME_FIELD_FACTS_CASE_INDEX_SQL,
        ),
        (
            "trigger",
            "level_proposal_sets_no_update",
            _LEVEL_PROPOSAL_SET_NO_UPDATE_SQL,
        ),
        (
            "trigger",
            "level_proposal_sets_no_delete",
            _LEVEL_PROPOSAL_SET_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "level_decision_notes_no_update",
            _LEVEL_DECISION_NOTE_NO_UPDATE_SQL,
        ),
        (
            "trigger",
            "level_decision_notes_no_delete",
            _LEVEL_DECISION_NOTE_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "review_case_level_offers_no_update",
            _REVIEW_CASE_LEVEL_OFFER_NO_UPDATE_SQL,
        ),
        (
            "trigger",
            "review_case_level_offers_no_delete",
            _REVIEW_CASE_LEVEL_OFFER_NO_DELETE_SQL,
        ),
        ("trigger", "proposal_sets_no_delete", _PROPOSAL_NO_DELETE_SQL),
        (
            "trigger",
            "proposal_sets_project_browse_facts",
            _PROPOSAL_BROWSE_FACTS_INSERT_SQL,
        ),
        ("trigger", "proposal_sets_no_update", _PROPOSAL_NO_UPDATE_SQL),
        (
            "trigger",
            "review_case_transitions_no_delete",
            _REVIEW_TRANSITION_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "review_case_transitions_no_update",
            _REVIEW_TRANSITION_NO_UPDATE_SQL,
        ),
        ("trigger", "review_cases_no_delete", _REVIEW_NO_DELETE_SQL),
        ("trigger", "review_cases_no_update", _REVIEW_NO_UPDATE_SQL),
        (
            "trigger",
            "review_cases_project_field_facts",
            _REVIEW_CASE_FIELD_FACTS_INSERT_SQL,
        ),
        (
            "trigger",
            "shadow_decision_outcomes_no_delete",
            _SHADOW_DECISION_OUTCOME_NO_DELETE_SQL,
        ),
        (
            "trigger",
            "shadow_decision_outcomes_no_update",
            _SHADOW_DECISION_OUTCOME_NO_UPDATE_SQL,
        ),
        (
            "trigger",
            "shadow_outcomes_project_field_facts",
            _SHADOW_OUTCOME_FIELD_FACTS_INSERT_SQL,
        ),
    )


# The ledger partition (ADR-0108): owner authority and its audit, safety
# budgets and paid capped artefacts. Every other table and view is derived and
# recomputed from the library, its providers and the ledger. A ledger row never
# references a derived row; tests/unit/test_ledger_partition_schema.py pins the
# derived list and both directions.
LEDGER_TABLES = frozenset(
    {
        "automatic_safety_state",
        "cover_taste_builds",
        "cover_taste_profile_versions",
        "field_effect_actions",
        "field_effect_authorities",
        "field_effect_cleanups",
        "field_effect_consent_libraries",
        "field_effect_consents",
        "field_effect_control",
        "field_effect_events",
        "field_effect_no_changes",
        "field_effect_hold_steps",
        "field_effect_suspensions",
        "field_effects",
        "genre_answer_application_works",
        "genre_answer_applications",
        "genre_list_changes",
        "human_decision_events",
        "human_decisions",
        "identifier_import_events",
        "identifier_imports",
        "metadata_policy_drafts",
        "metadata_policy_resolutions",
        "metadata_policy_state",
        "metadata_policy_transitions",
        "owner_answer_ordinal",
        "owner_authored_description_questions",
        "owner_authored_descriptions",
        "owner_cover_pointers",
        "owner_cover_selections",
        "owner_field_answers",
        "owner_field_events",
        "owner_library_edits",
        "owner_links",
        "owner_setting_secrets",
        "owner_settings",
        "retained_cover_bindings",
        "retained_cover_listings",
        "retained_cover_removals",
        "review_preparation_owner_control",
        "reviewer_access",
        "reviewer_access_secrets",
        "reviewer_open_charges",
        "reviewer_spending",
        "reviewer_spending_limit",
        "reviewer_task_requests",
        # The ledger's own record (#2040).
        "derived_regenerations",
        "ledger_meta",
        "regeneration_notice_dismissals",
        "regeneration_set_aside",
        # C4' question check (#2040).
        "carry_outcomes",
    }
)
LEDGER_VIEWS = frozenset({"current_owner_links"})


# --- The build's partition and startup's ledger check (ADR-0108, #2040) ------
_Object = tuple[str, str, str, str | None]  # type, name, owning table, sql
_DERIVED_ON_LEDGER = frozenset(
    name
    for kind, name, _ in (*_ATTENTION_FACT_OBJECTS, *_CHANGE_NUMBER_OBJECTS)
    if kind == "trigger"
)


def _creation_order(connection: sqlite3.Connection) -> list[_Object]:
    """Every object the schema names, in the order it was created."""
    return connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE name NOT GLOB 'sqlite_*' ORDER BY rowid"
    ).fetchall()


def _partition(objects: list[_Object]) -> tuple[list[_Object], list[_Object]]:
    """Split objects into the ledger's and the derived partition's.

    An object is ledger when it belongs to a ledger table or view and is not a
    trigger that writes derived state; anything else is derived (ADR-0108).
    """
    ledger: list[_Object] = []
    derived: list[_Object] = []
    for value in objects:
        owned = value[2] in LEDGER_TABLES | LEDGER_VIEWS
        (ledger if owned and value[1] not in _DERIVED_ON_LEDGER else derived).append(
            value
        )
    return ledger, derived


def _derived_digest(derived: list[_Object], plain: frozenset[str] = frozenset()) -> str:
    """The digest of the derived objects, its plain indexes left out: a
    change to those alone is an index update, not a regeneration (#2149)."""
    return hashlib.sha256(
        json.dumps(
            sorted(
                (kind, name, sql) for kind, name, _, sql in derived if name not in plain
            ),
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode("ascii")
    ).hexdigest()


# --- Plain indexes (ADR-0108 "Index update", #2149) ----------------------------
# A plain index is made by its own `CREATE INDEX`, is not unique, is keyed only
# by stored columns in the binary collation, and has no `WHERE` clause or one
# that only compares stored columns with constants. SQLite's own description
# of the index decides it, never a hand-kept list. The tokenizer is strict: a
# double-quoted, bracket or backtick identifier, a dot, an operator or a
# function is a token no rule accepts, so the index is not plain.
_INDEX_TOKENS = re.compile(
    r"'(?:[^']|'')*'|-?[0-9]+|[A-Za-z_][A-Za-z0-9_]*|<>|!=|==|<=|>=|[=<>(),]|\S"
)
_COMPARISONS = frozenset({"=", "==", "<>", "!=", "<", "<=", ">", ">="})


def _constant(token: str) -> bool:
    return token.startswith("'") or re.fullmatch(r"-?[0-9]+", token) is not None


def _constant_terms(tokens: list[str], columns: frozenset[str]) -> bool:
    """`term AND term ...`, each a stored column compared with a constant:
    `column <comparison> constant`, `column IS [NOT] NULL` or
    `column [NOT] IN (constant, ...)`."""
    words = [token.upper() for token in tokens] + ["", ""]
    at = 0
    while True:
        if tokens[at : at + 1] == [] or tokens[at].casefold() not in columns:
            return False
        at += 1
        if words[at] in _COMPARISONS:
            if not _constant(tokens[at + 1] if at + 1 < len(tokens) else ""):
                return False
            at += 2
        elif words[at] == "IS":
            at += 2 if words[at + 1] == "NOT" else 1
            if words[at] != "NULL":
                return False
            at += 1
        else:
            at += 1 if words[at] == "NOT" else 0
            if words[at : at + 2] != ["IN", "("]:
                return False
            at += 2
            while at < len(tokens) and _constant(tokens[at]) and words[at + 1] == ",":
                at += 2
            if at >= len(tokens) or not _constant(tokens[at]) or words[at + 1] != ")":
                return False
            at += 2
        if at == len(tokens):
            return True
        if words[at] != "AND":
            return False
        at += 1


def _plain_index(connection: sqlite3.Connection, name: str) -> bool:
    """Whether the stored index `name` is plain, from `pragma_index_list`,
    `pragma_index_xinfo`, `pragma_table_xinfo` and its stored SQL."""
    row = connection.execute(
        "SELECT tbl_name,sql FROM sqlite_master WHERE type='index' AND name=?",
        (name,),
    ).fetchone()
    if row is None or type(row[1]) is not str:
        return False
    table, sql = row
    listed = connection.execute(
        'SELECT "unique",origin,partial FROM pragma_index_list(?) WHERE name=?',
        (table, name),
    ).fetchall()
    described = connection.execute(
        "SELECT cid,name,hidden FROM pragma_table_xinfo(?)", (table,)
    ).fetchall()
    hidden = {cid: flag for cid, _, flag in described}
    columns = frozenset(
        str(column).casefold() for _, column, flag in described if flag == 0
    )
    keys = connection.execute(
        "SELECT cid,coll FROM pragma_index_xinfo(?) WHERE key=1", (name,)
    ).fetchall()
    if (
        len(listed) != 1
        or listed[0][:2] != (0, "c")
        or not keys
        or any(
            cid < 0 or coll != "BINARY" or hidden.get(cid) != 0 for cid, coll in keys
        )
    ):
        return False
    tokens = [match.group() for match in _INDEX_TOKENS.finditer(sql)]
    words = [token.upper() for token in tokens]
    if (
        words[:2] != ["CREATE", "INDEX"]
        or tokens[2:3] != [name]
        or words[3:4] != ["ON"]
        or [token.casefold() for token in tokens[4:5]] != [str(table).casefold()]
        or words[5:6] != ["("]
    ):
        return False
    at = 6
    while True:
        if at >= len(tokens) or tokens[at].casefold() not in columns:
            return False
        at += 2 if words[at + 1 : at + 2] in (["ASC"], ["DESC"]) else 1
        if words[at : at + 1] == [")"]:
            break
        if words[at : at + 1] != [","]:
            return False
        at += 1
    rest = tokens[at + 1 :]
    if not rest:
        return bool(listed[0][2] == 0)
    return bool(
        listed[0][2] == 1
        and words[at + 1] == "WHERE"
        and _constant_terms(rest[1:], columns)
    )


def _plain_names(
    connection: sqlite3.Connection, derived: list[_Object]
) -> frozenset[str]:
    """The plain indexes among these derived objects, as stored."""
    return frozenset(
        name
        for kind, name, _, _ in derived
        if kind == "index" and _plain_index(connection, name)
    )


@dataclass(frozen=True, slots=True)
class BuildPartition:
    """What a fresh schema of this build holds, split by partition.

    The objects are in creation order; the seed rows are each derived table's
    rows in a fresh schema, in that order. `plain_indexes` names the derived
    partition's plain indexes, which the digest leaves out (#2149).
    """

    ledger_objects: tuple[_Object, ...]
    derived_objects: tuple[_Object, ...]
    derived_schema_digest: str
    derived_seed_rows: tuple[tuple[str, tuple[tuple[object, ...], ...]], ...]
    plain_indexes: frozenset[str] = frozenset()


def build_partition() -> BuildPartition:
    """Derive this build's partition from a fresh in-memory schema."""
    return _build_partition(tuple(_expected_schema_objects()))


@lru_cache(maxsize=4)
def _build_partition(
    _contract: tuple[tuple[str, str, str | None], ...],
) -> BuildPartition:
    """Build the partition once per object contract, so a schema a caller has
    changed in process never reads a partition made for another."""
    connection = sqlite3.connect(":memory:")
    try:
        _create_schema(connection)
        ledger, derived = _partition(_creation_order(connection))
        plain = _plain_names(connection, derived)
        return BuildPartition(
            tuple(ledger),
            tuple(derived),
            _derived_digest(derived, plain),
            tuple(
                (name, tuple(connection.execute(f'SELECT * FROM "{name}"')))
                for kind, name, _, _ in derived
                if kind == "table"
            ),
            plain,
        )
    finally:
        connection.close()


def _plain_index_difference(connection: sqlite3.Connection) -> frozenset[str]:
    """The derived tables whose plain indexes alone keep the stored objects
    from this build's: each extra object is a plain index on a derived table,
    and each missing one is a plain index of this build. Empty when the
    objects are the same or anything else differs (#2149)."""
    build = build_partition()
    stored = connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master"
    ).fetchall()
    expected = set(_expected_schema_objects())
    present = {(kind, name, sql) for kind, name, _, sql in stored}
    plain = {
        name: table
        for _, name, table, _ in build.derived_objects
        if name in build.plain_indexes
    }
    tables: set[str] = set()
    for kind, name, table, sql in stored:
        if (kind, name, sql) in expected:
            continue
        if (
            kind != "index"
            or name.lower().startswith("sqlite_")
            or table in LEDGER_TABLES
            or not _plain_index(connection, name)
        ):
            return frozenset()
        tables.add(table)
    for _, name, _ in expected - present:
        if name not in plain:
            return frozenset()
        tables.add(plain[name])
    return frozenset(tables)


def setup_ledger_meta_row() -> tuple[int, int, int, int, str]:
    """The ledger record a fresh schema of this build holds."""
    return (
        1,
        LEDGER_FORMAT_VERSION,
        0,
        DERIVED_VERSION,
        build_partition().derived_schema_digest,
    )


def _missing_ledger_object(
    connection: sqlite3.Connection, objects: tuple[_Object, ...]
) -> bool:
    """Whether any of these ledger objects is absent or stored otherwise.

    Text that is not UTF-8 is no build's: from SQLite 3.55 a read-only
    connection does not parse triggers, so damage to one surfaces here, as
    Python's own decoding error, which carries no SQLite code."""
    try:
        order = _creation_order(connection)
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", None) is None:
            return True
        raise
    stored = {(kind, name, sql) for kind, name, _, sql in order}
    return any((kind, name, sql) not in stored for kind, name, _, sql in objects)


def _validate_ledger_meta(connection: sqlite3.Connection) -> None:
    """Refuse another build's database before anything else is compared.

    The precedence is frozen (ADR-0108 "Startup"): no ledger record, or
    another ledger format, needs a clean rebuild; a later format, which a
    newer build upgraded, names going back (#2152); an earlier one this
    build's migrations reach needs a regeneration; all three before any
    object is compared; an altered or missing ledger object says the records
    do not match this build (#2379); another build's
    derived partition, or browse facts folded under another Unicode version
    or rule list, needs a regeneration; the full comparison that follows
    refuses a planted or altered derived object as today.
    """
    try:
        rows = connection.execute(
            "SELECT ledger_format_version,derived_version,derived_schema_digest "
            "FROM ledger_meta"
        ).fetchall()
    except (sqlite3.Error, UnicodeError) as error:
        # The first read parses the schema, so damage to it surfaces here.
        # Damage is not another build's database: it refuses as an altered
        # ledger object does (the owner's choice, 2026-12-25), never with the
        # clean-rebuild line. SQLite's complaint quotes the damaged text,
        # which need not be UTF-8.
        code = getattr(error, "sqlite_errorcode", None)
        if isinstance(error, UnicodeError) or (
            type(code) is int
            and code & 0xFF in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}
        ):
            raise LedgerAltered from error
        raise LedgerRebuildRequired from error
    if len(rows) != 1:
        raise LedgerRebuildRequired
    format_version, version, digest = rows[0]
    if type(format_version) is not int:
        raise LedgerRebuildRequired
    if format_version > LEDGER_FORMAT_VERSION:
        raise LedgerFromNewerBuild
    if format_version != LEDGER_FORMAT_VERSION:
        if steps_from(format_version, LEDGER_FORMAT_VERSION) is not None:
            raise LedgerMigrationRequired
        raise LedgerRebuildRequired
    build = build_partition()
    if _missing_ledger_object(connection, build.ledger_objects):
        raise LedgerAltered
    if (
        type(version) is not int
        or version != DERIVED_VERSION
        or digest != build.derived_schema_digest
        or browse_fact_identity_is_current(connection) is False
    ):
        raise DerivedRegenerationRequired


def browse_fact_identity_is_current(connection: sqlite3.Connection) -> bool | None:
    """Whether the browse facts were folded under this build's Unicode
    version and value-flag rule list: its one derived seed row that names the
    Python it ran under, so it can differ while the derived schema is the
    same. None when it cannot be read as one row; the full comparison refuses
    that as an altered derived object."""
    try:
        rows = connection.execute(
            "SELECT singleton,unicode_version,value_flag_rules "
            "FROM browse_fact_identity"
        ).fetchall()
    except sqlite3.Error:
        return None
    if len(rows) != 1:
        return None
    return bool(rows[0] == _SETUP_BROWSE_FACT_IDENTITY_ROW)


def _ledger_state_objects() -> tuple[tuple[str, str, str | None], ...]:
    """The ledger's own record (#2040)."""
    return (
        ("table", "ledger_meta", _LEDGER_META_SQL),
        ("table", "derived_regenerations", _DERIVED_REGENERATIONS_SQL),
        ("index", "sqlite_autoindex_derived_regenerations_1", None),
        (
            "table",
            "regeneration_notice_dismissals",
            _REGENERATION_NOTICE_DISMISSALS_SQL,
        ),
        ("table", "regeneration_set_aside", REGENERATION_SET_ASIDE_SQL),
        *_named_objects("trigger", _LEDGER_STATE_TRIGGERS),
    )


# --- end of the build's partition ---------------------------------------------


def _expected_schema_objects() -> list[tuple[str, str, str | None]]:
    """Return the one exact-current SQLite object contract."""
    return sorted(
        (
            *_description_advice_objects(),
            *_cover_taste_objects(),
            *_current_pointer_objects(),
            *_cover_objects(),
            *_decision_and_field_effect_objects(),
            *_report_and_setting_objects(),
            *_review_objects(),
            *_ATTENTION_FACT_OBJECTS,
            *_ledger_state_objects(),
            *_question_check_objects(),
            ("table", "reviewer_requests", REVIEWER_REQUESTS_SQL),
            ("index", "sqlite_autoindex_reviewer_requests_1", None),
            *_CHANGE_NUMBER_OBJECTS,
        )
    )


def _question_check_objects() -> tuple[tuple[str, str, str | None], ...]:
    """C4' question check (#2040): its ledger outcomes and their triggers."""
    return (
        ("table", "carry_outcomes", CARRY_OUTCOMES_SQL),
        *_named_objects("trigger", CARRY_OUTCOME_TRIGGERS),
    )


_CHECK_TOKENS = re.compile(
    r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|(?<![\w$])CHECK(?![\w$])|[()]|--|/\*|['\"`\[]",
    re.IGNORECASE,
)


def _check_expressions(sql: str) -> tuple[str, ...] | None:
    """Return every CHECK expression in one CREATE TABLE, or None.

    The scanner skips quoted strings and identifiers and matches parentheses;
    a CHECK it cannot take whole -- one not opened by a parenthesis, one left
    unclosed, a nested one, or one beside a comment or a bracket or backtick
    identifier -- makes the whole table unextractable rather than skipped.
    """
    expressions: list[str] = []
    depth = 0
    opened: tuple[int, int] | None = None  # (depth outside, expression start)
    awaiting = -1  # end of a CHECK keyword still waiting for its parenthesis
    for token in _CHECK_TOKENS.finditer(sql):
        text = token.group()
        if awaiting >= 0:
            if text != "(" or sql[awaiting : token.start()].strip():
                return None
            awaiting = -1
            opened = (depth, token.end())
            depth += 1
        elif text.upper() == "CHECK":
            if opened is not None:
                return None
            awaiting = token.end()
        elif text == "(":
            depth += 1
        elif text == ")":
            depth -= 1
            if depth < 0:
                return None
            if opened is not None and depth == opened[0]:
                expressions.append(sql[opened[1] : token.start()])
                opened = None
        elif text[0] not in "'\"" or len(text) == 1:
            return None
    if depth or opened is not None or awaiting >= 0:
        return None
    return tuple(expressions)


def _check_constraint_violation(
    connection: sqlite3.Connection, objects: list[tuple[str, str, str | None]]
) -> str | None:
    """Name the first table holding a row that one of its CHECKs refuses.

    SQLite's `integrity_check` and `quick_check` skip CHECK constraints on a
    `mode=ro` connection, so every read-only open re-evaluates them here
    (#1401). `objects` is the schema the application defines, which the caller
    has just proved the store holds; an expression is never taken from the
    store unproved. The one exception is the start's set-aside probe, which
    passes another build's schema from a file the runtime user owns in an
    owner-only folder; there any error leaves the store for its opener. Only a
    false result refuses: like SQLite's own enforcement,
    a CHECK whose expression is NULL passes. A table whose CHECKs cannot all be
    extracted is named as well, so an unreadable constraint refuses.
    """
    for kind, name, sql in objects:
        if kind != "table" or sql is None:
            continue
        expressions = _check_expressions(sql)
        if expressions is None:
            return name
        if (
            expressions
            and connection.execute(
                f'SELECT 1 FROM "{name}" WHERE NOT ('
                + ") OR NOT (".join(expressions)
                + ") LIMIT 1"
            ).fetchone()
            is not None
        ):
            return name
    return None


def _validate_schema_against(
    connection: sqlite3.Connection,
    expected_objects: list[tuple[str, str, str | None]],
    documents: ActivityDocuments | None = None,
    *,
    read_only: bool = False,
) -> None:
    objects = connection.execute(
        "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
    ).fetchall()
    if objects != expected_objects:
        if _plain_index_difference(connection):
            raise DerivedIndexUpdateRequired
        raise MetadataReportError("database is unavailable or incompatible")
    if read_only and (
        table := _check_constraint_violation(connection, expected_objects)
    ):
        raise MetadataReportError(
            f"database is unavailable or incompatible: CHECK constraint failed in {table}"
        )
    _validate_schema_contents(connection, documents)


def _validate_schema_contents(
    connection: sqlite3.Connection,
    documents: ActivityDocuments | None = None,
    *,
    offline: bool = False,
) -> None:
    """`offline` is regenerate-derived's ledger-only admission (ADR-0108)."""
    _validate_schema_contents_without_attention_facts(
        connection, documents, offline=offline
    )
    _require_equal_facts(
        connection,
        (
            (
                _ATTENTION_FACT_SOURCE_SQL,
                "SELECT connection_name,library_name,item_id,report_id,destination,"
                "cover_consideration_id,cover_policy_reference,cover_refresh_admits "
                "FROM review_attention_facts",
            ),
        ),
    )


def _validate_schema_contents_without_attention_facts(
    connection: sqlite3.Connection,
    documents: ActivityDocuments | None = None,
    *,
    offline: bool = False,
) -> None:
    """Validate every content rule #1232's exact predecessor also enforced.

    Each consideration's report is parsed once for both of its checks. Given a
    root's ``documents``, what validates is kept there by its exact bytes for
    the Activity reader (#1231), and a report's considerations are first tried
    while the no-change rows hold that report (#2852). Those that passed are not
    checked again here; every other one is, in the table's own order, so the
    first refusal is the one this walk alone would give.
    """
    tried = (
        None
        if documents is None
        else _HeldReportConsiderations(connection, documents.report)
    )
    _validate_schema_contents_without_review_field_facts(
        connection, documents, offline=offline, held=tried
    )
    _validate_review_field_facts(connection)
    parse = (
        lru_cache(maxsize=1)(MetadataReport.from_json)
        if documents is None
        else documents.report
    )
    for row in connection.execute(_CONSIDERATIONS_SQL):
        if tried is None or row[6] not in tried.passed:
            _validate_cover_consideration(row, parse)


_CONSIDERATIONS_SQL = "SELECT consideration.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id,consideration.currentness_document,consideration.rowid FROM cover_considerations consideration LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id"


def _validate_cover_consideration(
    row: tuple[Any, ...], parse: Callable[[str], MetadataReport]
) -> None:
    """One row of `_CONSIDERATIONS_SQL` expands, and holds its currentness."""
    document = expand_cover_consideration(*row[:5], parse_report=parse)
    if cover_consideration_currentness_document(document, parse) != row[5]:
        raise MetadataReportError("database is unavailable or incompatible")


class _HeldReportConsiderations:
    """Tries a report's considerations while that report is still parsed.

    It only ever notes a pass, by rowid. A consideration that is refused, or
    cannot be read, is left out and nothing is raised: this runs before checks
    that come first, and the walk in the table's order refuses it instead.
    """

    __slots__ = ("_connection", "_named", "_parse", "passed")

    def __init__(
        self, connection: sqlite3.Connection, parse: Callable[[str], MetadataReport]
    ) -> None:
        self._connection = connection
        self._parse = parse
        self._named: dict[object, list[int]] | None = None
        self.passed: set[int] = set()

    def __call__(self, report_id: object) -> None:
        try:
            if self._named is None:
                self._named = {}
                for rowid, named in self._connection.execute(
                    "SELECT rowid,report_id FROM cover_considerations"
                ):
                    self._named.setdefault(named, []).append(rowid)
            for rowid in self._named.get(report_id, ()):
                _validate_cover_consideration(
                    self._connection.execute(
                        _CONSIDERATIONS_SQL + " WHERE consideration.rowid=?", (rowid,)
                    ).fetchone(),
                    self._parse,
                )
                self.passed.add(rowid)
        except Exception:
            return


def _validate_schema_contents_without_review_field_facts(
    connection: sqlite3.Connection,
    documents: ActivityDocuments | None = None,
    *,
    offline: bool = False,
    held: Callable[[object], None] | None = None,
) -> None:
    if connection.execute("PRAGMA foreign_key_check").fetchall() or connection.execute(
        "PRAGMA integrity_check"
    ).fetchone() != ("ok",):
        raise MetadataReportError("database is unavailable or incompatible")
    try:
        validate_description_history(connection)
        validate_cover_taste_versions(connection)
        validate_cover_taste_verdicts(connection)
    except ValueError as error:
        raise MetadataReportError("database is unavailable or incompatible") from error
    _validate_metadata_policy_documents(connection)
    _validate_cover_selection_authorities(connection)
    _validate_field_effect_state(
        connection,
        offline=offline,
        parse_report=None if documents is None else documents.report,
        held=held,
    )
    if (
        connection.execute(_OWNER_ITEM_KEY_DISAGREES_SQL).fetchone()
        or _ledger_copy_disagrees(connection)
        or connection.execute(_OWNER_CONTROL_NOT_ONE_ROW_SQL).fetchone()
        or connection.execute(_DISMISSAL_BEFORE_ITS_REGENERATION_SQL).fetchone()
    ):
        raise MetadataReportError("database is unavailable or incompatible")
    validate_owner_field_answers(connection)
    # C4' question check (#2040).
    validate_carry_outcomes(connection)
    validate_preparation_presentation(connection)
    try:
        _validate_owner_settings_content(connection)
    except OwnerSettingsError as error:
        raise MetadataReportError("database is unavailable or incompatible") from error
    for row in connection.execute(
        "SELECT outbox_id,connection_name,library_name,item_id,proposal_set_id,"
        "report_id,review_case_id,checkpoint,outcome,created_at "
        "FROM provider_recovery_outbox"
    ):
        _validate_provider_recovery_outbox_row(row)


# The owner's preparation controls are exactly one ledger row, its singleton
# key the only one its CHECK admits (ADR-0108).
_OWNER_CONTROL_NOT_ONE_ROW_SQL = (
    "SELECT 1 WHERE (SELECT COUNT(*) FROM review_preparation_owner_control)<>1"
)
# An owner's decision keeps its work's key, so it still names its work once
# its case is gone; every ledger row that names the decision names the same
# work (ADR-0108).
_OWNER_ITEM_KEY_DISAGREES_SQL = (
    " UNION ALL ".join(
        f"SELECT 1 FROM {decisions} decision JOIN {table} named "
        "ON named.decision_id=decision.decision_id "
        f"WHERE (named.connection_name,named.library_name,named.{item}) "
        "IS NOT (decision.connection_name,decision.library_name,decision.item_id)"
        for decisions, table, item in (
            ("human_decisions", "human_decision_events", "item_id"),
            ("human_decisions", "owner_cover_selections", "item_id"),
            ("human_decisions", "field_effects", "work_id"),
            ("human_decisions", "field_effect_no_changes", "work_id"),
            ("owner_authored_descriptions", "field_effects", "work_id"),
            ("owner_authored_descriptions", "field_effect_no_changes", "work_id"),
        )
    )
    + " LIMIT 1"
)
# A ledger copy that disagrees with the derived row it was copied from while
# that row is there (ADR-0108). Cases, reports and decisions never change, so
# each copy equals them for as long as they exist: an owner decision's work,
# fingerprint, title, authors and target field are its case's; an authored
# description's title and authors its case's; a plan's and a no-change row's
# title the report they name, and the owner's their authors too (Automatic's
# keep none); Automatic's no-change row's kept value that report's; and a
# transition's size and settled counts its items'.
# Items or not, an owner decision's event names the decision's case and a
# transition's state is the one its counts give.
_CASE_FACT_SQL = "json_extract(review.document,'$.{}')"


def _ledger_copy_disagrees_sql(reports: str, title: str, authors: str) -> str:
    """The statement, reading a report's title and authors as named in `reports`."""
    return (
        "SELECT 1 FROM human_decisions decision JOIN review_cases review "
        "ON review.review_case_id=decision.review_case_id "
        f"JOIN {reports} report ON report.report_id=review.report_id "
        "WHERE (decision.connection_name,decision.library_name,decision.item_id) IS NOT ("
        + ",".join(
            _CASE_FACT_SQL.format("target." + key)
            for key in ("connection", "library", "item")
        )
        + ") OR decision.target_fingerprint IS NOT "
        + _CASE_FACT_SQL.format("target_fingerprint")
        + " OR decision.display_title IS NOT "
        + title
        + " OR decision.display_authors IS NOT "
        + authors
        # The target's field for the destination, the first that names it, as
        # `decision_copies` reads it; json() renders both texts alike.
        + " OR json(decision.target_field_document) IS NOT COALESCE((SELECT "
        "json(field.value) FROM json_each(review.document,'$.target.fields') field "
        "WHERE json_extract(field.value,'$.destination') IS decision.destination "
        "ORDER BY field.key LIMIT 1),'null') "
        "UNION ALL SELECT 1 FROM owner_authored_descriptions authored "
        "JOIN review_cases review ON review.review_case_id=authored.review_case_id "
        f"JOIN {reports} report ON report.report_id=review.report_id "
        "WHERE authored.display_title IS NOT "
        + title
        + " OR authored.display_authors IS NOT "
        + authors
        + " UNION ALL SELECT 1 FROM field_effect_no_changes named "
        "JOIN metadata_reports report ON report.report_id=named.report_id "
        "WHERE named.display_title IS NOT "
        + _REPORT_TITLE_VALUE_SQL
        + " OR named.display_authors IS NOT CASE WHEN named.origin='human' THEN "
        + _REPORT_AUTHORS_VALUE_SQL
        + " END OR json(named.kept_value_document) IS NOT CASE WHEN "
        "named.origin='automatic_policy' THEN "
        + _REPORT_KEPT_VALUE_SQL
        + " END UNION ALL SELECT 1 FROM field_effects effect"
        + _PLAN_REPORT_JOIN_SQL.replace(
            " metadata_reports report ", f" {reports} report "
        )
        + " WHERE report.report_id IS NOT NULL AND (effect.display_title IS NOT "
        + title
        + " OR effect.display_authors IS NOT CASE WHEN "
        + _PLAN_OWNER_SQL
        + " THEN "
        + authors
        + " END)"
        + " UNION ALL SELECT 1 FROM metadata_policy_transitions transition "
        "JOIN (SELECT transition_id,count(*) AS total,sum(state='complete') AS completed,"
        "sum(state='failed') AS failed FROM metadata_policy_transition_items "
        "GROUP BY transition_id) item ON item.transition_id=transition.transition_id "
        "WHERE (transition.total,transition.completed,transition.failed) "
        "IS NOT (item.total,item.completed,item.failed) "
        "UNION ALL SELECT 1 FROM human_decision_events event JOIN human_decisions "
        "decision ON decision.decision_id=event.decision_id "
        "WHERE event.review_case_id IS NOT decision.review_case_id "
        # As `_refresh_metadata_policy_transition` settles it.
        "UNION ALL SELECT 1 FROM metadata_policy_transitions WHERE state IS NOT CASE "
        "WHEN completed+failed<total THEN 'processing' "
        "WHEN failed>0 THEN 'completed_with_failures' ELSE 'completed' END"
        " LIMIT 1"
    )


_LEDGER_COPY_DISAGREES_SQL = _ledger_copy_disagrees_sql(
    "metadata_reports", _REPORT_TITLE_VALUE_SQL, _REPORT_AUTHORS_VALUE_SQL
)
# The same statement, with each report's title and authors read once and not
# again for every decision and plan that names it (#2852).
_LEDGER_COPY_DISAGREES_ONCE_SQL = (
    "WITH shown(report_id,title,authors) AS MATERIALIZED (SELECT report.report_id,"
    + _REPORT_TITLE_VALUE_SQL
    + ","
    + _REPORT_AUTHORS_VALUE_SQL
    + " FROM metadata_reports report) "
    + _ledger_copy_disagrees_sql("shown", "report.title", "report.authors")
)


def _ledger_copy_disagrees(connection: sqlite3.Connection) -> bool:
    """Whether a ledger copy disagrees with the derived row it was copied from.

    The once-read statement only ever says that none does. A row it finds, or
    an error over a report no copy names, is left to the statement that reads
    each named report alone.
    """
    try:
        if connection.execute(_LEDGER_COPY_DISAGREES_ONCE_SQL).fetchone() is None:
            return False
    except sqlite3.Error:
        pass
    return connection.execute(_LEDGER_COPY_DISAGREES_SQL).fetchone() is not None


# An owner selection whose copy disagrees with its comparison, or with its
# report's facts, while they are there (ADR-0108).
_OWNER_SELECTION_COPY_DISAGREES_SQL = (
    "SELECT 1 FROM owner_cover_selections selection "
    + _OWNER_SELECTION_COPY_JOIN_SQL
    + " WHERE consideration.consideration_id IS NOT NULL AND ("
    + " OR ".join(
        f"selection.{column} IS NOT {sql}"
        if column != "report_format"
        else f"(facts.report_id IS NOT NULL AND selection.{column} IS NOT {sql})"
        for column, sql in _OWNER_SELECTION_COPIES
    )
    + ") LIMIT 1"
)


def _validate_cover_selection_authorities(connection: sqlite3.Connection) -> None:
    """Require append-only cover authority rows to equal their canonical facts.

    The owner's selections are ledger: each is checked against its own
    decision always, and against the comparison, case and report it was made
    over while they are there. Automatic's selections and pointers are
    derived, and checked in full (ADR-0108).
    """
    try:
        selections: dict[str, tuple[str, str, str, dict[str, object]]] = {}
        selection_decision_ids: dict[str, str] = {}
        automatic_supersessions: dict[str, str | None] = {}
        # Owner selections whose comparison a regeneration took.
        uncompared: set[str] = set()
        for row in connection.execute(
            " UNION ALL ".join(
                "SELECT selection_id,connection_name,library_name,item_id,"
                f"'{kind}',decision_id,consideration_id,supersedes_selection_id,"
                f"occurred_at,document FROM {kind}_cover_selections"
                for kind in ("owner", "automatic")
            )
        ):
            document = json.loads(row[9])
            if (
                type(document) is not dict
                or _canonical_json(document) != row[9]
                or document.get("schema_version")
                != (
                    COVER_SELECTION_AUTHORITY_SCHEMA
                    if row[4] == "owner"
                    else AUTOMATIC_COVER_SELECTION_AUTHORITY_SCHEMA
                )
                or document.get("selection_id") != row[0]
                or document.get("kind") != row[4]
                or document.get("decision_id") != row[5]
                or document.get("consideration_id") != row[6]
                or document.get("supersedes_selection_id") != row[7]
                or type(document.get("decision_document")) is not str
            ):
                raise ValueError
            decision_document = cast(str, document["decision_document"])
            comparison = _selection_comparison(connection, row[6])
            if row[4] == "automatic":
                if comparison is None:
                    raise ValueError
                expanded_document, review_case_id, case = comparison
                consideration = json.loads(expanded_document)
                automatic_decision = CoverAutomaticDecision.from_json(decision_document)
                candidate = next(
                    (
                        value
                        for value in consideration["candidates"]
                        if value.get("reference")
                        == automatic_decision.candidate_reference
                    ),
                    None,
                )
                if (
                    automatic_decision.decision_id != row[5]
                    or automatic_decision.consideration_id != row[6]
                    or automatic_decision.review_case_id != review_case_id
                    or automatic_decision.occurred_at != row[8]
                    or candidate is None
                    or candidate.get("artifact_id") != automatic_decision.artifact_id
                    or candidate.get("incumbent") is not False
                    or candidate.get("selectable") is not True
                    or candidate.get("deterministic_rank_key")
                    != list(automatic_decision.rank_key)
                ):
                    raise ValueError
                expected_artifact: object = automatic_decision.artifact_id
                expected_rank: object = list(automatic_decision.rank_key)
                owner_facts: dict[str, object] = {}
                target: object = case.target
            else:
                expected_artifact, expected_rank, owner_facts = _owner_selection_facts(
                    connection, row, document, comparison
                )
                target = owner_facts["target"]
                if comparison is None:
                    uncompared.add(row[0])
            expected_selection_id = (
                "cover_selection_"
                + hashlib.sha256(decision_document.encode("utf-8")).hexdigest()
            )
            expected_document = _canonical_json(
                {
                    **owner_facts,
                    "candidate_artifact_id": expected_artifact,
                    "consideration_id": row[6],
                    "decision_document": decision_document,
                    "decision_id": row[5],
                    "kind": row[4],
                    "rank_key": expected_rank,
                    "schema_version": COVER_SELECTION_AUTHORITY_SCHEMA
                    if row[4] == "owner"
                    else AUTOMATIC_COVER_SELECTION_AUTHORITY_SCHEMA,
                    "selection_id": expected_selection_id,
                    "supersedes_selection_id": row[7],
                }
            )
            if (
                row[0] != expected_selection_id
                or row[9] != expected_document
                or type(target) is not dict
                or (row[1], row[2], row[3])
                != (target.get("connection"), target.get("library"), target.get("item"))
            ):
                raise ValueError
            selections[row[0]] = (row[1], row[2], row[3], document)
            selection_decision_ids[row[0]] = row[5]
            if row[4] == "automatic":
                automatic_supersessions[row[0]] = (
                    automatic_decision.supersedes_decision_id
                )
        for selection_id, (
            connection_name,
            library_name,
            item_id,
            document,
        ) in selections.items():
            # Automatic's predecessor is derived as it is, so it is there; an
            # owner's may have been Automatic's, which a regeneration takes
            # with the comparison the owner's choice was made over.
            predecessor = document.get("supersedes_selection_id")
            if predecessor is not None and (
                predecessor == selection_id
                or (predecessor not in selections and selection_id not in uncompared)
                or (
                    predecessor in selections
                    and selections[predecessor][:3]
                    != (connection_name, library_name, item_id)
                )
            ):
                raise ValueError
            if selection_id in automatic_supersessions and automatic_supersessions[
                selection_id
            ] != (
                None
                if predecessor is None
                else selection_decision_ids[cast(str, predecessor)]
            ):
                raise ValueError
        # Each pointer names a selection of its own kind for its work, and
        # no work has both: an owner's choice removes Automatic's pointer.
        pointed: set[tuple[str, str, str]] = set()
        for kind in ("owner", "automatic"):
            for row in connection.execute(
                "SELECT connection_name,library_name,item_id,selection_id "
                f"FROM {kind}_cover_pointers"
            ):
                if (
                    row[3] not in selections
                    or selections[row[3]][:3] != row[:3]
                    or selections[row[3]][3].get("kind") != kind
                    or row[:3] in pointed
                ):
                    raise ValueError
                pointed.add(row[:3])
        # An owner's choice copies what the taste profile counts it by; each
        # copy equals its comparison and report while they are there.
        if connection.execute(_OWNER_SELECTION_COPY_DISAGREES_SQL).fetchone():
            raise ValueError
    except (
        AutomaticDecisionError,
        HumanDecisionError,
        KeyError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
    ) as error:
        raise MetadataReportError("database is unavailable or incompatible") from error


def _selection_comparison(
    connection: sqlite3.Connection, consideration_id: str
) -> tuple[str, str, ReviewCase] | None:
    """The expanded comparison a cover selection names, its case id and its
    case; None when the comparison is not there. A comparison whose case is
    not there is refused: both are derived, and go together."""
    consideration_row = connection.execute(
        "SELECT consideration.document,consideration.review_case_id,report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM cover_considerations consideration LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
        "WHERE consideration.consideration_id=?",
        (consideration_id,),
    ).fetchone()
    if consideration_row is None:
        return None
    expanded_document = expand_cover_consideration(
        consideration_row[0], *consideration_row[2:]
    )
    case_row = connection.execute(
        "SELECT document FROM review_cases WHERE review_case_id=?",
        (consideration_row[1],),
    ).fetchone()
    if case_row is None:
        raise ValueError
    return expanded_document, consideration_row[1], ReviewCase.from_json(case_row[0])


def _owner_selection_facts(
    connection: sqlite3.Connection,
    row: tuple[Any, ...],
    document: dict[str, object],
    comparison: tuple[str, str, ReviewCase] | None,
) -> tuple[object, object, dict[str, object]]:
    """The chosen artifact, rank key and owner facts one owner selection row
    must hold.

    Accept names one manually eligible candidate; keep names the current
    cover, or nothing when the comparison could not read it (#1865); reject
    names nothing. The decision and the confirmation are ledger and always
    checked. The comparison and its case are derived: while they are there,
    every fact is theirs; once a regeneration took them, the facts only they
    could give stand as copied (ADR-0108). Raise ``ValueError`` for any other
    row.
    """
    decision_document = cast(str, document["decision_document"])
    human_decision = HumanDecision.from_json(decision_document)
    human = connection.execute(
        "SELECT document,target_field_document FROM human_decisions "
        "WHERE decision_id=?",
        (row[5],),
    ).fetchone()
    if (
        human_decision.decision_id != row[5]
        or human_decision.destination != "cover"
        or human_decision.occurred_at != row[8]
        or human is None
        or human[0] != decision_document
    ):
        raise ValueError
    confirmation = validate_cover_confirmation(document.get("confirmation"))
    # The target is the decision's case's, so its cover field is the one the
    # decision copied.
    target = document.get("target")
    fields = target.get("fields") if type(target) is dict else None
    if confirmation["expected_selection_id"] != row[7] or (
        type(fields) is not list
        or _canonical_json(
            next(
                (
                    field
                    for field in fields
                    if type(field) is dict and field.get("destination") == "cover"
                ),
                None,
            )
        )
        != human[1]
    ):
        raise ValueError
    if comparison is None:
        return _owner_selection_copies(human_decision, confirmation, document)
    expanded_document, review_case_id, case = comparison
    consideration = json.loads(expanded_document)
    if human_decision.review_case_id != review_case_id:
        raise ValueError
    candidate = next(
        (
            value
            for value in consideration["candidates"]
            if (
                human_decision.outcome == "accept"
                and human_decision.selected_value
                == {"kind": "cover", "value": value.get("artifact_id")}
            )
            or (
                human_decision.outcome == "keep_current"
                and value.get("incumbent") is True
            )
        ),
        None,
    )
    if human_decision.outcome == "reject":
        if human_decision.selected_value is not None or candidate is not None:
            raise ValueError
    elif candidate is None and not (
        human_decision.outcome == "keep_current" and keeps_unread_cover(consideration)
    ):
        raise ValueError
    if human_decision.outcome == "accept" and (
        candidate is None
        or not manual_cover_eligible(candidate)
        or (
            candidate["match_state"] == "match_not_confirmed"
            and confirmation["confirm_unverified_match"] is not True
        )
    ):
        raise ValueError
    candidate_kind, retained_plan_id = owner_cover_selection_kind(
        human_decision.outcome, candidate
    )
    return (
        None if candidate is None else candidate.get("artifact_id"),
        None if candidate is None else candidate.get("deterministic_rank_key"),
        {
            "candidate_kind": candidate_kind,
            "retained_plan_id": retained_plan_id,
            "confirmation": confirmation,
            "observed_identity": None if candidate is None else candidate["identity"],
            "candidate_reference": None
            if candidate is None
            else candidate["reference"],
            "original_sha256": None
            if candidate is None
            else candidate["original_sha256"],
            "preview_sha256": None
            if candidate is None
            else candidate["preview_sha256"],
            "consideration_digest": hashlib.sha256(
                expanded_document.encode()
            ).hexdigest(),
            "target": dict(case.target),
        },
    )


def _owner_selection_copies(
    human_decision: HumanDecision,
    confirmation: dict[str, object],
    document: dict[str, object],
) -> tuple[object, object, dict[str, object]]:
    """An owner selection's facts once its comparison is gone.

    What the decision settles is checked: a reject names no cover, only an
    accept names a kind, a retained original with its plan, and an accept
    names the cover it chose. The rest
    stands as copied: the observed identity, the cover's reference, digests
    and rank key and the comparison's digest are accepted gaps (ADR-0108).
    """
    chosen = human_decision.selected_value
    accepted = human_decision.outcome == "accept"
    rejected = human_decision.outcome == "reject"
    kind = (document.get("candidate_kind"), document.get("retained_plan_id"))
    if (
        (rejected and chosen is not None)
        or (accepted and (type(chosen) is not dict or chosen.get("kind") != "cover"))
        or (
            accepted
            and kind != ("candidate", None)
            and (kind[0] != "retained" or type(kind[1]) is not str)
        )
    ):
        raise ValueError
    return (
        cast(dict[str, object], chosen)["value"]
        if accepted
        else None
        if rejected
        else document.get("candidate_artifact_id"),
        None if rejected else document.get("rank_key"),
        {
            **{
                key: None if rejected else document.get(key)
                for key in (
                    "observed_identity",
                    "candidate_reference",
                    "original_sha256",
                    "preview_sha256",
                )
            },
            "candidate_kind": kind[0] if accepted else None,
            "retained_plan_id": kind[1] if accepted else None,
            "confirmation": confirmation,
            "consideration_digest": document.get("consideration_digest"),
            "target": document.get("target"),
        },
    )


def _validate_review_field_facts(connection: sqlite3.Connection) -> None:
    """Require every reconstructible browse fact to equal its canonical JSON."""
    # The ledger check already refused facts folded under another Unicode
    # version or rule list as derived state to regenerate.
    if browse_fact_identity_is_current(connection) is not True:
        raise MetadataReportError("database is unavailable or incompatible")
    review_expected = (
        "SELECT rc.review_case_id,"
        + _review_case_field_fact_values_sql("rc.document", offered=True)
        + " "
        "FROM review_cases rc,json_each(rc.document,'$.results') result"
    )
    review_actual = (
        "SELECT " + _REVIEW_CASE_FIELD_FACT_COLUMNS + " FROM review_case_field_facts"
    )
    shadow_expected = (
        "SELECT shadow.outcome_set_id,shadow.review_case_id,"
        + _SHADOW_OUTCOME_FIELD_FACT_VALUES_SQL
        + " FROM "
        "shadow_decision_outcomes shadow,json_each(shadow.document,'$.outcomes') outcome"
    )
    shadow_actual = (
        "SELECT outcome_set_id,review_case_id,destination,disposition,"
        "automatic_destination,policy_category FROM shadow_outcome_field_facts"
    )
    # Browse facts are compared only for the rows Library, Attention and search
    # can select, through the statements' own FROM fragments, and for the
    # staged lineage pointers the preparation pipeline copies into a package
    # without a check. Unselected history stays isolated until a read selects
    # it (#1199). Each set is materialized once per statement, not once per side.
    library = _CURRENT_LIBRARY_FROM_SQL + " WHERE COALESCE(c.outcome,'')<>'tombstoned'"
    staged_case = (
        " FROM current_review_case_lineages staged "
        "JOIN review_cases rc ON rc.review_case_id=staged.review_case_id"
    )
    participating = (
        "WITH participating_reports(id) AS MATERIALIZED (SELECT mr.report_id "
        + library
        + " UNION SELECT mr.report_id "
        + _CURRENT_REVIEW_FROM_SQL
        + " UNION SELECT report_id FROM current_review_case_lineages"
        " UNION SELECT rc.report_id" + staged_case + " UNION SELECT report_id "
        "FROM current_metadata_report_lineages"
        "),participating_proposals(id) AS MATERIALIZED (SELECT rc.proposal_set_id "
        + library
        + " UNION SELECT rc.proposal_set_id "
        + _CURRENT_REVIEW_FROM_SQL
        + " UNION SELECT proposal_set_id FROM current_review_case_lineages"
        " UNION SELECT rc.proposal_set_id" + staged_case + ") "
    )
    if not _review_field_facts_match(connection, review_expected):
        _require_equal_facts(connection, ((review_expected, review_actual),))
    _require_equal_facts(
        connection,
        (
            (shadow_expected, shadow_actual),
            _proposal_browse_fact_pair(" IN (SELECT id FROM participating_proposals)"),
        ),
        participating,
    )
    _require_equal_facts(
        connection,
        _report_browse_fact_pairs(" IN (SELECT id FROM participating_reports)"),
        participating,
        materialized=True,
    )


def _review_field_facts_match(connection: sqlite3.Connection, expected: str) -> bool:
    """Whether the stored field facts of cases certainly are the `expected` rows.

    It reads the cases once, where the comparison both ways reads them twice, and
    holds neither side in temporary space (#2852). Each expected row is looked up
    by the stored primary key and compared as stored. When every one is found, no
    two name one key, and as many are stored as expected, the two sides are the
    same rows. False, or an error, says only that it is not certain: the caller
    then compares them in full, and that refuses or not as it always has.
    """
    key, *values = _REVIEW_CASE_FIELD_FACT_COLUMNS.split(",")[1:]
    # A key column has text affinity, so an expected number or blob is ruled out
    # first; the values are compared without the stored column's affinity.
    try:
        ((expected_rows, found, stored),) = connection.execute(
            f"WITH expected({_REVIEW_CASE_FIELD_FACT_COLUMNS}) AS ({expected}) "
            "SELECT count(*),count(fact.review_case_id),"
            "(SELECT count(*) FROM review_case_field_facts) "
            "FROM expected LEFT JOIN review_case_field_facts fact "
            "ON fact.review_case_id=expected.review_case_id "
            f"AND fact.{key}=expected.{key} AND typeof(expected.{key})='text'"
            + "".join(f" AND +fact.{name} IS expected.{name}" for name in values)
        )
        return (
            expected_rows == found == stored
            and connection.execute(
                "SELECT 1 FROM review_cases rc WHERE (SELECT "
                "count(*)<>count(DISTINCT json_extract(result.value,'$.destination')) "
                "FROM json_each(rc.document,'$.results') result) LIMIT 1"
            ).fetchone()
            is None
        )
    except sqlite3.Error:
        return False


def _report_browse_fact_pairs(key: str) -> tuple[tuple[str, str], ...]:
    """A report's fact, author, flag, name form and media-health pairs, both
    sides restricted by `key`."""
    return (
        (
            "SELECT mr.report_id,"
            + _report_browse_fact_values_sql("mr.document")
            + " FROM metadata_reports mr WHERE mr.report_id"
            + key,
            "SELECT report_id,title_key,format,format_key,provider_limited,"
            "provider_match_state FROM metadata_report_browse_facts WHERE report_id"
            + key,
        ),
        (
            "SELECT mr.report_id,"
            + _report_browse_author_values_sql("metadata_reports mr,", "mr.document")
            + " AND mr.report_id"
            + key,
            "SELECT report_id,author_key FROM metadata_report_browse_authors "
            "WHERE report_id" + key,
        ),
        (
            "SELECT mr.report_id,"
            + _report_value_flag_values_sql("metadata_reports mr,", "mr.document")
            + " WHERE mr.report_id"
            + key,
            "SELECT report_id,destination,rule FROM metadata_report_value_flags "
            "WHERE report_id" + key,
        ),
        (
            "SELECT mr.report_id,"
            + _report_name_form_values_sql("metadata_reports mr,", "mr.document")
            + " AND mr.report_id"
            + key,
            "SELECT report_id,destination,form,form_key,form_digest FROM "
            "metadata_report_name_forms WHERE report_id" + key,
        ),
        (
            "SELECT mr.report_id,"
            + report_genre_name_values_sql("metadata_reports mr,", "mr.document")
            + " WHERE mr.report_id"
            + key,
            "SELECT report_id,origin,name,name_key,name_digest FROM "
            "metadata_report_genre_names WHERE report_id" + key,
        ),
        (
            "SELECT mr.report_id,"
            + _report_media_health_values_sql("metadata_reports mr,", "mr.document")
            + " WHERE mr.report_id"
            + key,
            "SELECT report_id,kind FROM metadata_report_media_health "
            "WHERE report_id" + key,
        ),
    )


def _proposal_browse_fact_pair(key: str) -> tuple[str, str]:
    """A proposal's fact pair, both sides restricted by `key`."""
    return (
        "SELECT proposal_set_id,"
        + _proposal_browse_fact_value_sql("document")
        + " FROM proposal_sets WHERE proposal_set_id"
        + key,
        "SELECT proposal_set_id,resolved_policy_id FROM proposal_set_browse_facts "
        "WHERE proposal_set_id" + key,
    )


def _require_equal_facts(
    connection: sqlite3.Connection,
    pairs: tuple[tuple[str, str], ...],
    prefix: str = "",
    parameters: dict[str, str] | None = None,
    *,
    materialized: bool = False,
) -> None:
    """Refuse unless each pair's two sides hold exactly the same rows.

    Open runs it over every participating row; publication and admission run
    it over the one report or proposal they make current again (#1199). With
    `materialized`, the expected side is read into a temporary table once
    rather than once for each direction: the report pairs derive their rows
    through Python and keep them small (#1343).
    """
    for expected, actual in pairs:
        tables = prefix
        if materialized:
            tables = (
                (prefix + "," if prefix else "WITH ")
                + "expected_facts AS MATERIALIZED ("
                + expected
                + ") "
            )
            expected = "SELECT * FROM expected_facts"
        mismatch = connection.execute(
            tables + "SELECT 1 FROM (" + expected + " EXCEPT " + actual + ") "
            "UNION ALL SELECT 1 FROM (" + actual + " EXCEPT " + expected + ") LIMIT 1",
            parameters or {},
        ).fetchone()
        if mismatch is not None:
            raise MetadataReportError("database is unavailable or incompatible")


def _validate_schema(
    connection: sqlite3.Connection,
    documents: ActivityDocuments | None = None,
    *,
    read_only: bool = False,
) -> None:
    """Prove the exact current schema; `read_only` marks a `mode=ro` connection."""
    _validate_ledger_meta(connection)
    _validate_schema_against(
        connection, _expected_schema_objects(), documents, read_only=read_only
    )


def _validate_metadata_policy_documents(connection: sqlite3.Connection) -> None:
    """Accept only canonical documents for the exact current policy schema."""
    try:
        drafts = connection.execute(
            "SELECT policy_id,document FROM metadata_policy_drafts"
        ).fetchall()
        if not drafts:
            raise MetadataPolicyError("metadata policy state is empty")
        for policy_id, document in drafts:
            profile = MetadataPolicyProfile.from_data(json.loads(document))
            if profile.policy_id != policy_id or profile.canonical_json != document:
                raise MetadataPolicyError("metadata policy draft is invalid")
        for generation, library, resolved_id, document in connection.execute(
            "SELECT generation,library_name,resolved_policy_id,document "
            "FROM metadata_policy_resolutions"
        ):
            resolved = ResolvedMetadataPolicy.from_data(json.loads(document))
            if (
                type(generation) is not int
                or generation < 1
                or resolved.library != library
                or resolved.resolved_id != resolved_id
                or resolved.canonical_json != document
            ):
                raise MetadataPolicyError("metadata policy resolution is invalid")
    except (
        json.JSONDecodeError,
        MetadataPolicyError,
        TypeError,
        ValueError,
        UnicodeError,
        sqlite3.Error,
    ) as error:
        raise MetadataReportError("database is unavailable or incompatible") from error


def _validate_report_row(row: tuple[object, ...]) -> str:
    _validated_report_row(row)
    return cast(str, row[8])


def _validated_report_row(
    row: tuple[object, ...],
    parse_report: Callable[[str], MetadataReport] | None = None,
) -> MetadataReport:
    """Return the typed report only after the complete persisted-row contract."""
    if len(row) != 9:
        raise MetadataReportError("persisted report is invalid")
    (
        report_id,
        connection,
        library,
        item,
        file_identity,
        content_digest,
        schema,
        digest,
        document,
    ) = row
    if (
        type(report_id) is not str
        or type(document) is not str
        or schema != REPORT_SCHEMA
        or type(digest) is not str
        or hashlib.sha256(document.encode("utf-8")).hexdigest() != digest
    ):
        raise MetadataReportError("persisted report is invalid")
    try:
        report = (parse_report or MetadataReport.from_json)(document)
    except ReportValueError as error:
        raise MetadataReportError("persisted report is invalid") from error
    if (
        report.report_id,
        report.target.connection,
        report.target.library,
        report.target.item,
        report.file.identity,
        report.file.content_digest,
    ) != (report_id, connection, library, item, file_identity, content_digest):
        raise MetadataReportError("persisted report envelope disagrees")
    return report


def _validate_review_browse_row(
    row: object,
    policy_destinations: dict[str, str] | None = None,
    genre_list: GenreList | None = None,
) -> tuple[str, str]:
    """A current case and its report, proved alike; ``genre_list`` is the
    list the case's set was read under, the shipped one when None (#1347)."""
    if (
        type(row) not in {tuple, sqlite3.Row}
        or len(row) != 2  # type: ignore[arg-type]
        or type(row[0]) is not str  # type: ignore[index]
        or type(row[1]) is not str  # type: ignore[index]
    ):
        raise MetadataReportError("review browse row is invalid")
    case = ReviewCase.from_json(row[0])  # type: ignore[index]
    report = MetadataReport.from_json(row[1])  # type: ignore[index]
    # Only the results are compared, so the stored set's own epoch serves.
    proposal = ProposalSet.from_json(case.proposal_document)
    if (
        case.report_id != report.report_id
        or case.target != report.target.to_data()
        or case.target_fingerprint != report.target.fingerprint
        or case.file_identity != report.file.identity
        or tuple(
            value.to_data()
            for value in evaluate_report(
                report,
                proposal.resolved_policy_id,
                policy_destinations,
                derived_epoch=proposal.derived_epoch,
                genre_list=genre_list,
                level_fills=proposal.level_fills,
                # Only the results are compared, and the reading of held
                # genres enters only the set's identity (#1347 S8).
                reads_held_genres=False,
            ).results
        )
        != case.results
    ):
        raise MetadataReportError("review browse row disagrees")
    return case.to_json(), report.to_json()


def _provider_recovery_outbox_id(
    connection: str,
    library: str,
    item: str,
    proposal_id: str | None,
    report_id: str,
    case_id: str | None,
    checkpoint: int | None,
    outcome: str,
) -> str:
    document = _canonical_json(
        {
            "case_id": case_id,
            "checkpoint": checkpoint,
            "connection": connection,
            "item": item,
            "library": library,
            "outcome": outcome,
            "proposal_id": proposal_id,
            "report_id": report_id,
        }
    )
    return "recovery_outbox_" + hashlib.sha256(document.encode("utf-8")).hexdigest()


def _validate_provider_recovery_outbox_row(row: tuple[object, ...]) -> None:
    if (
        len(row) != 10
        or not all(
            type(row[index]) is str and row[index] for index in (0, 1, 2, 3, 5, 8)
        )
        or (row[4] is not None and (type(row[4]) is not str or not row[4]))
        or (row[6] is not None and (type(row[6]) is not str or not row[6]))
        or (row[7] is not None and (type(row[7]) is not int or row[7] < 1))
        or type(row[9]) is not int
        or row[9] < 0
        # Short-circuit evaluation: reaching this disjunct means every column
        # test above passed, fixing each column's exact type.
        or row[0]
        != _provider_recovery_outbox_id(
            cast(str, row[1]),
            cast(str, row[2]),
            cast(str, row[3]),
            row[4],
            cast(str, row[5]),
            row[6],
            row[7],
            cast(str, row[8]),
        )
    ):
        raise MetadataReportError("provider recovery outbox is invalid")
