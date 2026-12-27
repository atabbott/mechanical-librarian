"""Persisted attention facts stay equal to their derivation (#1232).

`review_attention_facts` holds, per current package, report and field, the
attention predicate's stored part; triggers on every input recompute the facts
a changed row can reach in the writer's own statement. These tests hold the
input map to the derivation's tables, replay one write per maintained input
and operation comparing the facts with a fresh derivation after each, prove
that dropping any one trigger is caught by that replay, and pin the plans and
VM-step cost of the maintenance and the reads that use it.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import next_ordinal
from mechanical_librarian.adapters.persistence.review_sql import (
    _ATTENTION_FACT_SOURCE_SQL,
    _COVER_UNRESOLVED_OUTCOME_SQL,
    _VERIFIED_CURRENT_COVER_SQL,
    _pin_record_sql,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.cover_automatic_decision import (
    SCHEMA_VERSION as COVER_AUTOMATIC_DECISION_SCHEMA,
)
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    publish_audiobook_preview,
)
from tests.support.metadata_report_schemas import (
    AUTOMATIC_DECIDED_SQL,
    HUMAN_DECIDED_SQL,
    MANUAL_READY_COVER_ATTENTION_SQL,
    MEASURED_COVER_ATTENTION_SQL,
    PRE_1346_ATTENTION_FACT_SOURCE_SQL,
    PRIOR_AUTOMATIC_DECIDED_SQL,
    PRIOR_HUMAN_DECIDED_SQL,
    pre_2038_attention_sql,
)
from tests.support.owner_field_record import insert_record_row
from tests.support.owner_responsiveness import OwnerResponsivenessFixture
from tests.unit.test_browse_attention_statements import (
    _automatic_decision,
    _cover_selection,
    _hex,
    _human_decision,
    _shadow_outcome,
)
from tests.unit.test_report_browse_facts import _resolve_policies
from tests.unit.test_review_read_indexes import _plan, _representative_database

_FACTS_SQL = (
    "SELECT connection_name,library_name,item_id,report_id,destination,"
    "cover_consideration_id,cover_policy_reference,cover_refresh_admits "
    "FROM review_attention_facts"
)
# The derivation reaches these append-only parents only through a child whose
# immediate foreign key names them, so inserting one reaches no fact.
_PARENTS = {
    "review_cases": (("current_review_packages", "review_case_id"),),
    "metadata_reports": (
        ("current_review_packages", "report_id"),
        ("review_cases", "report_id"),
    ),
    "cover_considerations": (("current_cover_considerations", "consideration_id"),),
    "automatic_cover_selections": (("automatic_cover_pointers", "selection_id"),),
    # Why Automatic abstained, which an offer rule answers or not (#2252).
    "shadow_decision_outcomes": (("shadow_outcome_field_facts", "outcome_set_id"),),
}
# A parent whose child's validation, not a foreign key, names it: the case's
# chosen description names a decision of one half (#2038).
_VALIDATED_PARENTS = {
    "owner_authored_descriptions": ("current_description_decisions", "decision_id"),
}
_OPERATIONS = ("insert", "update", "delete")
# The fact source as main held it before #1249 removed the audiobook clause
# and let narrators ask under the authors' policy key, pinned by digest so the
# oracle cannot drift with the live text.
_AUTHORS_ASK = (
    "(result.destination='authors' AND json_extract(policy_resolution.document,"
    "'$.destinations.contributor_names')='ask') OR "
)
_NARRATORS_ASK = _AUTHORS_ASK.replace("'authors'", "'narrators'")
# #1310 later keeps a readable current cover out of the cover branch, and
# admits a refreshing cover by its raw outcome rather than its fact.
_KEPT_COVER_SQL = " AND NOT " + _VERIFIED_CURRENT_COVER_SQL
_RAW_REFRESH_SQL = "THEN " + _COVER_UNRESOLVED_OUTCOME_SQL + " END"
_FACT_REFRESH_SQL = "THEN result.unresolved_choice END"
_PRE_1249_ATTENTION_FACT_SOURCE_SQL = (
    PRE_1346_ATTENTION_FACT_SOURCE_SQL.replace(
        MEASURED_COVER_ATTENTION_SQL, MANUAL_READY_COVER_ATTENTION_SQL, 1
    )
    .replace(_NARRATORS_ASK, "", 1)
    .replace(
        "OR result.manual_bibliographic_attention=1",
        "OR facts.format <> 'epub' OR result.manual_bibliographic_attention=1",
        1,
    )
    .replace(HUMAN_DECIDED_SQL, PRIOR_HUMAN_DECIDED_SQL, 1)
    .replace(AUTOMATIC_DECIDED_SQL, PRIOR_AUTOMATIC_DECIDED_SQL, 1)
    .replace(_KEPT_COVER_SQL, "", 1)
    .replace(_RAW_REFRESH_SQL, _FACT_REFRESH_SQL, 1)
)
# The #1249 comparison holds every later rule fixed, so it keeps #1310's and
# #1363's.
_PRE_1249_WITH_KEPT_COVER_SQL = (
    _PRE_1249_ATTENTION_FACT_SOURCE_SQL.replace(
        "'$.manual_ready')=1)", "'$.manual_ready')=1)" + _KEPT_COVER_SQL, 1
    )
    .replace(_FACT_REFRESH_SQL, _RAW_REFRESH_SQL, 1)
    .replace(MANUAL_READY_COVER_ATTENTION_SQL, MEASURED_COVER_ATTENTION_SQL, 1)
)


def _facts(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return sorted(connection.execute(_FACTS_SQL).fetchall(), key=repr)


def _derived(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return sorted(connection.execute(_ATTENTION_FACT_SOURCE_SQL).fetchall(), key=repr)


@pytest.fixture(scope="module")
def _state(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """A small owner store whose fields ask for the owner for several reasons."""
    root = tmp_path_factory.mktemp("attention-facts")
    root.chmod(0o700)
    (root / "owner").mkdir(mode=0o700)
    fixture = OwnerResponsivenessFixture(root / "owner", 30, mixed=True)
    path = root / "state.sqlite3"
    try:
        fixture.repository._connection.execute("VACUUM INTO ?", (str(path),))
    finally:
        fixture.close()
    yield path


def _open(state: Path, directory: Path) -> SQLiteMetadataReportRepository:
    path = directory / "application.sqlite3"
    shutil.copyfile(state, path)
    repository = open_repository(path, create=False)
    # The replay writes rows whose parents a real write would also create;
    # maintenance reads none of those parents, so the checks are not needed.
    repository._connection.execute("PRAGMA foreign_keys=OFF")
    return repository


def _one(connection: sqlite3.Connection, sql: str, *parameters: object) -> tuple:
    row = connection.execute(sql, parameters).fetchone()
    assert row is not None, sql
    return tuple(row)


def _attentive(connection: sqlite3.Connection, destination: str) -> tuple:
    """A derived fact's package, case and field, chosen from the inputs."""
    return _one(
        connection,
        "SELECT c.connection_name,c.library_name,c.item_id,c.review_case_id,"
        "derived.destination FROM (" + _ATTENTION_FACT_SOURCE_SQL + ") derived "
        "JOIN current_review_packages c ON (c.connection_name,c.library_name,"
        "c.item_id)=(derived.connection_name,derived.library_name,derived.item_id) "
        "WHERE derived.destination=? ORDER BY c.item_id LIMIT 1",
        destination,
    )


def _quiet(connection: sqlite3.Connection, destination: str) -> str:
    """A case whose owner-actionable field asks for nothing yet."""
    return str(
        _one(
            connection,
            "SELECT result.review_case_id FROM review_case_field_facts result "
            "JOIN current_review_packages c ON c.review_case_id=result.review_case_id "
            "WHERE result.destination=? AND result.has_owner_decision_actions=1 "
            "AND NOT EXISTS (SELECT 1 FROM shadow_decision_outcomes shadow "
            "WHERE shadow.review_case_id=result.review_case_id) AND NOT EXISTS (SELECT 1 FROM ("
            + _ATTENTION_FACT_SOURCE_SQL
            + ") d "
            "WHERE d.item_id=c.item_id AND d.destination=result.destination) "
            "ORDER BY c.item_id DESC LIMIT 1",
            destination,
        )[0]
    )


_Step = tuple[str, tuple[tuple[str, str], ...], Callable[[], object]]


def _steps(repository: SQLiteMetadataReportRepository) -> Iterator[_Step]:
    """One write per maintained input and operation, each changing the facts.

    Each step is yielded before it runs, so it chooses its target from the
    state every earlier step left, and only from the inputs.
    """
    connection = repository._connection
    run = connection.execute
    saved: dict[str, tuple] = {}

    def save(name: str, sql: str, *parameters: object) -> tuple:
        saved[name] = _one(connection, sql, *parameters)
        return saved[name]

    title = _attentive(connection, "title")
    yield (
        "package delete",
        (("current_review_packages", "delete"),),
        lambda: (
            save(
                "package",
                "SELECT * FROM current_review_packages WHERE item_id=?",
                title[2],
            ),
            run("DELETE FROM current_review_packages WHERE item_id=?", (title[2],)),
        ),
    )
    yield (
        "package insert",
        (("current_review_packages", "insert"),),
        lambda: run(
            "INSERT INTO current_review_packages VALUES(?,?,?,?,?,?,?,?,?)",
            saved["package"],
        ),
    )
    yield (
        "package names another report",
        (("current_review_packages", "update"),),
        lambda: run(
            "UPDATE current_review_packages SET report_id=(SELECT report_id "
            "FROM metadata_reports WHERE report_id<>current_review_packages.report_id "
            "ORDER BY report_id LIMIT 1) WHERE item_id=?",
            (title[2],),
        ),
    )

    def recording(case_id: str, report_id: str) -> None:
        """A recording's facts differ from an ebook's only through the fields
        an EPUB omits, so its narrators first ask for the owner (#1249)."""
        assert (
            run(
                "UPDATE review_case_field_facts SET unresolved_choice=1,"
                "has_owner_decision_actions=1 "
                "WHERE review_case_id=? AND destination='narrators'",
                (case_id,),
            ).rowcount
            == 1
        )
        run(
            "UPDATE metadata_report_browse_facts SET format='m4b' WHERE report_id=?",
            (report_id,),
        )

    # Attention reads that package under its case's report, which it no
    # longer names.
    case_report = _one(
        connection,
        "SELECT report_id FROM review_cases WHERE review_case_id=?",
        title[3],
    )[0]
    yield (
        "its case's report becomes a recording",
        (
            ("review_case_field_facts", "update"),
            ("metadata_report_browse_facts", "update"),
        ),
        lambda: recording(title[3], case_report),
    )
    title = _attentive(connection, "title")
    yield (
        "field settles",
        (("review_case_field_facts", "update"),),
        lambda: run(
            "UPDATE review_case_field_facts SET has_owner_decision_actions=0 "
            "WHERE review_case_id=? AND destination='title'",
            (title[3],),
        ),
    )
    title = _attentive(connection, "title")
    yield (
        "field fact delete",
        (("review_case_field_facts", "delete"),),
        lambda: (
            save(
                "field",
                "SELECT * FROM review_case_field_facts "
                "WHERE review_case_id=? AND destination='title'",
                title[3],
            ),
            run(
                "DELETE FROM review_case_field_facts "
                "WHERE review_case_id=? AND destination='title'",
                (title[3],),
            ),
        ),
    )
    yield (
        "field fact insert",
        (("review_case_field_facts", "insert"),),
        lambda: run(
            "INSERT INTO review_case_field_facts VALUES(?,?,?,?,?,?)", saved["field"]
        ),
    )
    quiet = _quiet(connection, "isbn")
    report = _one(
        connection, "SELECT report_id FROM review_cases WHERE review_case_id=?", quiet
    )[0]
    yield (
        "report becomes a recording",
        (
            ("review_case_field_facts", "update"),
            ("metadata_report_browse_facts", "update"),
        ),
        lambda: recording(quiet, report),
    )
    yield (
        "report facts delete",
        (("metadata_report_browse_facts", "delete"),),
        lambda: (
            save(
                "report",
                "SELECT * FROM metadata_report_browse_facts WHERE report_id=?",
                report,
            ),
            run(
                "DELETE FROM metadata_report_browse_facts WHERE report_id=?",
                (report,),
            ),
        ),
    )
    yield (
        "report facts insert",
        (("metadata_report_browse_facts", "insert"),),
        lambda: run(
            "INSERT INTO metadata_report_browse_facts VALUES(?,?,?,?,?,?)",
            saved["report"],
        ),
    )
    title = _attentive(connection, "title")
    yield (
        "owner decides",
        (("human_decisions", "insert"),),
        lambda: _human_decision(repository, title[3], "title"),
    )
    # #1358: the case is admitted again, so its decision is history and the
    # field asks again; lowering the floor or deleting the row settles it.
    decided = title[3]
    latest = "(SELECT MAX(ordinal) FROM human_decisions WHERE review_case_id=?)"
    yield (
        "case recurs",
        (("review_case_episodes", "insert"),),
        lambda: run(
            f"INSERT INTO review_case_episodes VALUES(?,{latest},0)",
            (decided, decided),
        ),
    )
    yield (
        "episode floor lowers",
        (("review_case_episodes", "update"),),
        lambda: run("UPDATE review_case_episodes SET decision_floor=0"),
    )
    yield (
        "episode floor rises",
        (("review_case_episodes", "update"),),
        lambda: run(
            f"UPDATE review_case_episodes SET decision_floor={latest}", (decided,)
        ),
    )
    yield (
        "episode delete",
        (("review_case_episodes", "delete"),),
        lambda: run("DELETE FROM review_case_episodes"),
    )
    title = _attentive(connection, "title")
    yield (
        "automation decides",
        (("automatic_decisions", "insert"),),
        lambda: _automatic_decision(repository, title[3], "title"),
    )
    # #1573: an automatic decision settles its field only in the generation it
    # was recorded under, so a change of generation asks for the field again.
    yield (
        "policy generation moves on",
        (("metadata_policy_state", "update"),),
        lambda: run("UPDATE metadata_policy_state SET generation=generation+1"),
    )
    yield (
        "policy generation returns",
        (("metadata_policy_state", "update"),),
        lambda: run("UPDATE metadata_policy_state SET generation=generation-1"),
    )
    yield (
        "policy state delete",
        (("metadata_policy_state", "delete"),),
        lambda: (
            save("policy state", "SELECT * FROM metadata_policy_state"),
            run("DELETE FROM metadata_policy_state"),
        ),
    )
    yield (
        "policy state insert",
        (("metadata_policy_state", "insert"),),
        lambda: run(
            "INSERT INTO metadata_policy_state VALUES(?,?,?,?,?)",
            saved["policy state"],
        ),
    )
    quiet = _quiet(connection, "description")
    yield (
        "abstention asks",
        (("shadow_outcome_field_facts", "insert"),),
        lambda: _shadow_outcome(
            repository, quiet, (("description", "abstention", "ask"),)
        ),
    )
    # The chosen advice names a decision of one half (#2038).
    authored = f"automatic_decision_{_hex('authored')}"
    run(
        "INSERT INTO automatic_description_decisions VALUES(?,?,?,?,?)",
        (authored, quiet, f"description_candidate_{_hex('authored')}", "a" * 64, "{}"),
    )
    yield (
        "description authored",
        (("current_description_decisions", "insert"),),
        lambda: run(
            "INSERT INTO current_description_decisions VALUES(?,?)", (quiet, authored)
        ),
    )
    elsewhere = _attentive(connection, "title")[3]
    yield (
        "authored description names another case",
        (("current_description_decisions", "update"),),
        lambda: run(
            "UPDATE current_description_decisions SET review_case_id=?", (elsewhere,)
        ),
    )
    yield (
        "authored description names its case again",
        (("current_description_decisions", "update"),),
        lambda: run(
            "UPDATE current_description_decisions SET review_case_id=?", (quiet,)
        ),
    )
    yield (
        "authored description withdrawn",
        (("current_description_decisions", "delete"),),
        lambda: run("DELETE FROM current_description_decisions"),
    )
    yield (
        "abstention applies",
        (("shadow_outcome_field_facts", "update"),),
        lambda: run(
            "UPDATE shadow_outcome_field_facts SET disposition='applied' "
            "WHERE review_case_id=?",
            (quiet,),
        ),
    )
    yield (
        "abstention returns",
        (("shadow_outcome_field_facts", "update"),),
        lambda: run(
            "UPDATE shadow_outcome_field_facts SET disposition='abstention' "
            "WHERE review_case_id=?",
            (quiet,),
        ),
    )
    yield (
        "abstention withdrawn",
        (("shadow_outcome_field_facts", "delete"),),
        lambda: run(
            "DELETE FROM shadow_outcome_field_facts WHERE review_case_id=?", (quiet,)
        ),
    )
    quiet = _quiet(connection, "isbn")

    def pause() -> None:
        _shadow_outcome(repository, quiet, (("isbn", "applied", "automatic"),))
        run(
            "UPDATE automatic_safety_state SET paused=1,global_suspension=NULL,"
            "category_suspensions_document='[]'"
        )

    yield (
        "safety pauses an applied field",
        (
            ("shadow_outcome_field_facts", "insert"),
            ("automatic_safety_state", "update"),
        ),
        pause,
    )
    yield (
        "safety reset",
        (("automatic_safety_state", "delete"),),
        lambda: run("DELETE FROM automatic_safety_state"),
    )
    yield (
        "safety pauses",
        (("automatic_safety_state", "insert"),),
        lambda: run(
            "INSERT INTO automatic_safety_state(singleton,paused,global_suspension,"
            "category_suspensions_document,updated_at) VALUES(1,1,NULL,'[]',1)"
        ),
    )
    yield (
        "safety resumes",
        (("automatic_safety_state", "update"),),
        lambda: run("UPDATE automatic_safety_state SET paused=0"),
    )
    yield (
        "policy asks",
        (("metadata_policy_resolutions", "insert"),),
        lambda: _resolve_policies(repository, "books-1"),
    )
    yield (
        "policy automates",
        (("metadata_policy_resolutions", "update"),),
        lambda: run(
            "UPDATE metadata_policy_resolutions SET document=json_set(document,"
            "'$.destinations.isbn_form','automatic') WHERE library_name='books-1'"
        ),
    )
    yield (
        "policy asks again",
        (("metadata_policy_resolutions", "update"),),
        lambda: run(
            "UPDATE metadata_policy_resolutions SET document=json_set(document,"
            "'$.destinations.isbn_form','ask') WHERE library_name='books-1'"
        ),
    )
    asking = _one(
        connection,
        "SELECT rc.proposal_set_id FROM review_cases rc JOIN current_review_packages c "
        "ON c.review_case_id=rc.review_case_id WHERE c.library_name='books-1' "
        "ORDER BY c.item_id LIMIT 1",
    )[0]
    yield (
        "proposal facts delete",
        (("proposal_set_browse_facts", "delete"),),
        lambda: (
            save(
                "proposal",
                "SELECT * FROM proposal_set_browse_facts WHERE proposal_set_id=?",
                asking,
            ),
            run(
                "DELETE FROM proposal_set_browse_facts WHERE proposal_set_id=?",
                (asking,),
            ),
        ),
    )
    yield (
        "proposal facts insert",
        (("proposal_set_browse_facts", "insert"),),
        lambda: run(
            "INSERT INTO proposal_set_browse_facts VALUES(?,?)", saved["proposal"]
        ),
    )
    yield (
        "proposal forgets its policy",
        (("proposal_set_browse_facts", "update"),),
        lambda: run(
            "UPDATE proposal_set_browse_facts SET resolved_policy_id=NULL "
            "WHERE proposal_set_id=?",
            (asking,),
        ),
    )
    yield (
        "policy withdrawn",
        (("metadata_policy_resolutions", "delete"),),
        lambda: run("DELETE FROM metadata_policy_resolutions"),
    )
    cover = _attentive(connection, "cover")
    yield (
        "cover pointer delete",
        (("current_cover_considerations", "delete"),),
        lambda: (
            save(
                "pointer",
                "SELECT * FROM current_cover_considerations WHERE review_case_id=?",
                cover[3],
            ),
            run(
                "DELETE FROM current_cover_considerations WHERE review_case_id=?",
                (cover[3],),
            ),
        ),
    )
    yield (
        "cover pointer insert",
        (("current_cover_considerations", "insert"),),
        lambda: run(
            "INSERT INTO current_cover_considerations VALUES(?,?)", saved["pointer"]
        ),
    )
    yield (
        "cover reconsidered",
        (("current_cover_considerations", "update"),),
        lambda: (
            run(
                "INSERT INTO cover_considerations SELECT ?,"
                + ",".join(
                    "json_set(currentness_document,'$.manual_ready',0)"
                    if column == "currentness_document"
                    else column
                    for column in _columns(connection, "cover_considerations")[1:]
                )
                + " FROM cover_considerations WHERE consideration_id=?",
                (f"cover_consideration_{_hex('unready')}", saved["pointer"][1]),
            ),
            run(
                "UPDATE current_cover_considerations SET consideration_id=? "
                "WHERE review_case_id=?",
                (f"cover_consideration_{_hex('unready')}", cover[3]),
            ),
        ),
    )
    cover = _attentive(connection, "cover")
    yield (
        "owner selects a cover",
        (("owner_cover_pointers", "insert"),),
        lambda: _cover_selection(repository, cover[3], "owner", cover[3]),
    )
    yield (
        "owner selection withdrawn",
        (("owner_cover_pointers", "delete"),),
        lambda: (
            save(
                "selection",
                "SELECT * FROM owner_cover_pointers "
                "WHERE (connection_name,library_name,item_id)=(?,?,?)",
                *cover[:3],
            ),
            run("DELETE FROM owner_cover_pointers"),
        ),
    )
    yield (
        "owner selection restored",
        (("owner_cover_pointers", "insert"),),
        lambda: run(
            "INSERT INTO owner_cover_pointers VALUES(?,?,?,?)",
            saved["selection"],
        ),
    )
    other = _attentive(connection, "cover")
    yield (
        "owner selection moves to another work",
        (("owner_cover_pointers", "update"),),
        lambda: run(
            "UPDATE owner_cover_pointers SET connection_name=?,library_name=?,"
            "item_id=?,selection_id=? WHERE (connection_name,library_name,item_id)"
            "=(?,?,?)",
            (
                *other[:3],
                _cover_selection(repository, other[3], "owner", other[3], point=False),
                *cover[:3],
            ),
        ),
    )
    yield (
        "automation selects the current comparison's cover",
        (("automatic_cover_pointers", "insert"),),
        lambda: _cover_selection(repository, cover[3], "automatic", cover[3]),
    )
    yield (
        "automation's selection withdrawn",
        (("automatic_cover_pointers", "delete"),),
        lambda: (
            save(
                "automatic",
                "SELECT * FROM automatic_cover_pointers "
                "WHERE (connection_name,library_name,item_id)=(?,?,?)",
                *cover[:3],
            ),
            run("DELETE FROM automatic_cover_pointers"),
        ),
    )
    yield (
        "automation's selection restored",
        (("automatic_cover_pointers", "insert"),),
        lambda: run(
            "INSERT INTO automatic_cover_pointers VALUES(?,?,?,?)",
            saved["automatic"],
        ),
    )
    stale = f"cover_selection_{_hex('stale')}"
    yield (
        "automation moves to another consideration",
        (("automatic_cover_pointers", "update"),),
        lambda: (
            run(
                "INSERT INTO automatic_cover_selections(selection_id,connection_name,"
                "library_name,item_id,decision_id,consideration_id,"
                "supersedes_selection_id,occurred_at,document) "
                "VALUES(?,?,?,?,?,?,NULL,1,?)",
                (
                    stale,
                    *cover[:3],
                    f"automatic_decision_{_hex('stale')}",
                    f"cover_consideration_{_hex('unready')}",
                    json.dumps(
                        {
                            "decision_document": json.dumps(
                                {"schema_version": COVER_AUTOMATIC_DECISION_SCHEMA}
                            )
                        }
                    ),
                ),
            ),
            run(
                "UPDATE automatic_cover_pointers SET selection_id=? "
                "WHERE (connection_name,library_name,item_id)=(?,?,?)",
                (stale, *cover[:3]),
            ),
        ),
    )
    yield (
        "connection suspended",
        (("field_effect_suspensions", "insert"),),
        lambda: run(
            "INSERT INTO field_effect_suspensions(scope,connection_name,destination,"
            "reason,updated_at,document) "
            "VALUES('connection','primary','','connection_unavailable',1,'{}')"
        ),
    )
    yield (
        "suspension narrows to one field",
        (("field_effect_suspensions", "update"),),
        lambda: run(
            "UPDATE field_effect_suspensions SET scope='destination',"
            "destination='cover',reason='field_unavailable'"
        ),
    )
    yield (
        "suspension moves to another field",
        (("field_effect_suspensions", "update"),),
        lambda: run("UPDATE field_effect_suspensions SET destination='title'"),
    )
    yield (
        "suspension cleared",
        (("field_effect_suspensions", "delete"),),
        lambda: run("DELETE FROM field_effect_suspensions"),
    )

    # The record holds an owner's answer from an earlier case against
    # Automatic's decision and asks the field; the same answer given on this
    # case settles it; a Resume open over it lets Automatic settle, and its
    # failure holds the field again (ADR-0108, C2b-15).
    held = _attentive(connection, "title")
    earlier = "review_case_" + _hex("earlier")
    held_key = (
        "WHERE (connection_name,library_name,item_id,destination)=(?,?,?,'title')"
    )
    yield (
        "automation decides the held field",
        (("automatic_decisions", "insert"),),
        lambda: _automatic_decision(repository, held[3], "title"),
    )
    yield (
        "the owner's earlier answer holds the field",
        (("owner_field_answers", "insert"),),
        lambda: insert_record_row(
            connection,
            held[3],
            "title",
            answer_id=f"human_decision_{_hex('held')}",
            answered_on=earlier,
        ),
    )
    yield (
        "the answer is this case's own",
        (("owner_field_answers", "update"),),
        lambda: run(
            f"UPDATE owner_field_answers SET review_case_id=? {held_key}",
            (held[3], *held[:3]),
        ),
    )
    yield (
        "the answer is an earlier case's again",
        (("owner_field_answers", "update"),),
        lambda: run(
            f"UPDATE owner_field_answers SET review_case_id=? {held_key}",
            (earlier, *held[:3]),
        ),
    )
    # The question check leaves the earlier answer waiting for its plan,
    # which settles the field, then for a Resume that is not open, which
    # does not (ADR-0108, Attention; #2040). Both stay provisional, so the
    # rows can still be rewritten in place below.
    yield (
        "the question check leaves the answer waiting",
        (("carry_outcomes", "insert"),),
        lambda: run(
            "INSERT INTO carry_outcomes(answer_id,review_case_id,episode,"
            "connection_name,library_name,item_id,destination,outcome,"
            "carried_decision_id,checked_at,derived_epoch) "
            "VALUES(?,?,0,?,?,?,'title','deferred',NULL,1,0)",
            (f"human_decision_{_hex('held')}", held[3], *held[:3]),
        ),
    )
    yield (
        "the question check waits on a Resume no longer open",
        (("carry_outcomes", "update"),),
        lambda: run(
            "UPDATE carry_outcomes SET outcome='resume_pending' WHERE review_case_id=?",
            (held[3],),
        ),
    )
    requested = f"owner_field_event_{_hex('requested')}"
    yield (
        "a Resume opens over it",
        (("owner_field_answers", "update"),),
        lambda: (
            run(
                "INSERT INTO owner_field_events(event_id,connection_name,library_name,"
                "item_id,destination,kind,request_id,over_ordinal,scan_id,answer_id,"
                "occurred_at) VALUES(?,?,?,?,'title','resume_requested',NULL,1,"
                "'scan',NULL,1)",
                (requested, *held[:3]),
            ),
            run(
                "UPDATE owner_field_answers SET open_resume_id=? "
                "WHERE (connection_name,library_name,item_id,destination)=(?,?,?,?)",
                (requested, *held[:3], "title"),
            ),
        ),
    )
    yield (
        "the Resume fails",
        (("owner_field_events", "insert"),),
        lambda: run(
            "INSERT INTO owner_field_events(event_id,connection_name,library_name,"
            "item_id,destination,kind,request_id,over_ordinal,scan_id,answer_id,"
            "occurred_at) VALUES(?,?,?,?,'title','resume_failed',?,1,NULL,NULL,2)",
            (f"owner_field_event_{_hex('failed')}", *held[:3], requested),
        ),
    )
    yield (
        "the answer leaves the record",
        (("owner_field_answers", "delete"),),
        lambda: run(
            "DELETE FROM owner_field_answers "
            "WHERE (connection_name,library_name,item_id,destination)=(?,?,?,?)",
            (*held[:3], "title"),
        ),
    )

    # A changed pin asks a quiet field, a pin in force settles it again, and
    # its answer leaving the record takes the question with it (ADR-0085,
    # Amendment 2; ADR-0108).
    pinned = _quiet(connection, "isbn")
    changed = "0" * 64
    in_force = (
        "(SELECT ml_pin_fingerprint('isbn',field.value) FROM review_cases pinned,"
        "json_each(pinned.document,'$.target.fields') field "
        "WHERE pinned.review_case_id=? "
        "AND json_extract(field.value,'$.destination')='isbn')"
    )
    key = (
        "WHERE destination='isbn' AND (connection_name,library_name,item_id)="
        "(SELECT connection_name,library_name,item_id "
        "FROM current_review_case_lineages WHERE review_case_id=?)"
    )
    yield (
        "a changed pin asks",
        (("owner_field_answers", "insert"),),
        lambda: insert_record_row(
            connection,
            pinned,
            "isbn",
            answer_id=f"human_decision_{_hex('pinned')}",
            pin_fingerprint=changed,
        ),
    )
    yield (
        "the pin is in force again",
        (("owner_field_answers", "update"),),
        lambda: run(
            f"UPDATE owner_field_answers SET pin_fingerprint={in_force} {key}",
            (pinned, pinned),
        ),
    )
    yield (
        "the pin changes again",
        (("owner_field_answers", "update"),),
        lambda: run(
            f"UPDATE owner_field_answers SET pin_fingerprint=? {key}",
            (changed, pinned),
        ),
    )
    yield (
        "the pinned answer leaves the record",
        (("owner_field_answers", "delete"),),
        lambda: run(f"DELETE FROM owner_field_answers {key}", (pinned,)),
    )
    # A value changed in Audiobookshelf asks the quiet field
    # again (ADR-0085, Amendment 7).
    yield (
        "a value changed in Audiobookshelf asks",
        (("owner_library_edits", "insert"),),
        lambda: run(
            "INSERT INTO owner_library_edits(edit_id,connection_name,library_name,"
            "item_id,destination,ordinal,basis_kind,basis_id,basis_version,"
            "observed_version,observed_value_document,review_case_id,recorded_at) "
            "SELECT ?,connection_name,library_name,item_id,'isbn',?,'write',"
            "'plan',?,?,'\"Typed\"',review_case_id,1 "
            "FROM current_review_case_lineages WHERE review_case_id=?",
            (
                "library_edit_" + _hex("edited"),
                next_ordinal(connection),
                "a" * 64,
                "b" * 64,
                pinned,
            ),
        ),
    )


def _columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")]


def _replay(
    repository: SQLiteMetadataReportRepository,
) -> list[tuple[str, tuple[tuple[str, str], ...], bool, bool]]:
    """Run every step: (name, inputs, facts equal derivation, derivation moved)."""
    connection = repository._connection
    outcomes = []
    for name, inputs, write in _steps(repository):
        before = _derived(connection)
        write()
        after = _derived(connection)
        outcomes.append((name, inputs, _facts(connection) == after, after != before))
    connection.commit()
    return outcomes


def test_input_map_names_every_table_the_derivation_reads(tmp_path: Path) -> None:
    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        connection = repository._connection
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
            if re.search(rf"\b{row[0]}\b", _ATTENTION_FACT_SOURCE_SQL)
        }
        assert tables == (
            set(schema._ATTENTION_INPUTS) | set(_PARENTS) | set(_VALIDATED_PARENTS)
        )
        assert connection.execute("PRAGMA foreign_keys").fetchone() == (1,)
        triggers = dict(
            connection.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        )

        def refused(table: str) -> set[str]:
            return {
                operation
                for operation in _OPERATIONS
                if any(
                    re.fullmatch(
                        f"CREATE TRIGGER \\w+ BEFORE {operation.upper()} ON {table} "
                        "BEGIN SELECT RAISE\\(ABORT, '[^']*'\\); END",
                        sql,
                    )
                    for sql in triggers.values()
                )
            }

        for table, (operations, _scope) in schema._ATTENTION_INPUTS.items():
            assert operations == tuple(
                operation
                for operation in _OPERATIONS
                if operation not in refused(table)
            ), table
            for operation in operations:
                assert re.match(
                    f"CREATE TRIGGER {table}_refresh_attention_{operation} AFTER "
                    f"{operation.upper()}( OF [a-z_,]+)? ON {table}( WHEN .+?)? BEGIN ",
                    triggers[f"{table}_refresh_attention_{operation}"],
                )
        for table, children in _PARENTS.items():
            assert refused(table) == {"update", "delete"}, table
            for child, column in children:
                assert any(
                    (row[2], row[3]) == (table, column)
                    for row in connection.execute(f"PRAGMA foreign_key_list({child})")
                ), (table, child)
        for table, (child, column) in _VALIDATED_PARENTS.items():
            assert refused(table) == {"update", "delete"}, table
            for operation in ("insert", "update"):
                assert (
                    f"FROM {table} WHERE decision_id=NEW.{column}"
                    in triggers[f"{child}_validate_{operation}"]
                ), (table, child)
        assert len([name for name in triggers if "_refresh_attention_" in name]) == sum(
            len(ops) for ops, _ in schema._ATTENTION_INPUTS.values()
        )


_REPLACE = re.compile(
    r"\bOR\s+REPLACE\b|\bREPLACE\s+INTO\b|\bON\s+CONFLICT\s+REPLACE\b"
)


def _literal(node: ast.expr) -> str | None:
    """A string constant, or a `+` chain of them, as the statement it builds."""
    if isinstance(node, ast.Constant) and type(node.value) is str:
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _literal(node.left), _literal(node.right)
        return None if left is None or right is None else left + right
    return None


def test_no_write_replaces_a_row_without_its_delete_trigger(tmp_path: Path) -> None:
    """REPLACE deletes a conflicting row without firing its delete triggers.

    Unless recursive triggers are on, that row's facts would be left behind.
    Every string literal in `src` and `scripts` is read, with adjacent and `+`
    joined literals as one, in the upper case this repository writes SQL in so
    that prose is not mistaken for it. A statement assembled from a name or an
    f-string field at run time is not seen, which is why the created schema is
    also read for a table-level conflict clause.
    """
    root = Path(__file__).resolve().parents[2]
    for path in (*(root / "src").rglob("*.py"), *(root / "scripts").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.expr) and (text := _literal(node)) is not None:
                assert not _REPLACE.search(text), (path, text)
    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        for (sql,) in repository._connection.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"
        ):
            assert not _REPLACE.search(sql), sql


def test_every_maintained_write_keeps_facts_equal_to_their_derivation(
    _state: Path, tmp_path: Path
) -> None:
    with closing(_open(_state, tmp_path)) as repository:
        outcomes = _replay(repository)
    assert [name for name, _, equal, _ in outcomes if not equal] == []
    assert [name for name, _, _, moved in outcomes if not moved] == []
    covered = {pair for _, inputs, _, _ in outcomes for pair in inputs}
    assert covered == {
        (table, operation)
        for table, (operations, _) in schema._ATTENTION_INPUTS.items()
        for operation in operations
    }


@pytest.mark.parametrize(
    "trigger",
    sorted(schema._ATTENTION_INPUT_TRIGGERS),
)
def test_a_missing_maintenance_trigger_is_caught(
    _state: Path, tmp_path: Path, trigger: str
) -> None:
    with closing(_open(_state, tmp_path)) as repository:
        repository._connection.execute(f"DROP TRIGGER {trigger}")
        outcomes = _replay(repository)
    table, operation = trigger.split("_refresh_attention_")
    assert any(
        not equal for _, inputs, equal, _ in outcomes if (table, operation) in inputs
    ), trigger


def test_open_refuses_facts_that_disagree_with_their_derivation(
    _state: Path, tmp_path: Path
) -> None:
    for tamper in (
        "DELETE FROM review_attention_facts WHERE item_id="
        "(SELECT min(item_id) FROM review_attention_facts)",
        "UPDATE review_attention_facts SET cover_refresh_admits=1-cover_refresh_admits "
        "WHERE cover_refresh_admits IS NOT NULL",
        "UPDATE review_attention_facts SET cover_policy_reference="
        "json_quote(cover_policy_reference) WHERE cover_policy_reference IS NOT NULL",
        "INSERT INTO review_attention_facts SELECT connection_name,library_name,"
        "item_id,report_id,'asin',NULL,NULL,NULL FROM review_attention_facts LIMIT 1",
    ):
        path = tmp_path / "tampered.sqlite3"
        shutil.copyfile(_state, path)
        with closing(sqlite3.connect(path)) as connection:
            assert connection.execute(tamper).rowcount
            connection.commit()
        before = path.read_bytes()
        with pytest.raises(
            MetadataReportError, match="^database is unavailable or incompatible$"
        ):
            open_repository(path, create=False)
        assert path.read_bytes() == before, tamper


def test_open_refuses_the_predecessor_without_attention_facts(
    _state: Path, tmp_path: Path
) -> None:
    path = tmp_path / "predecessor.sqlite3"
    shutil.copyfile(_state, path)
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(
            "".join(
                f"DROP {kind.upper()} {name};"
                for kind, name, _ in reversed(schema._ATTENTION_FACT_OBJECTS)
            )
        )
    before = path.read_bytes()
    with pytest.raises(
        MetadataReportError, match="^database is unavailable or incompatible$"
    ):
        open_repository(path, create=False)
    assert path.read_bytes() == before


def _bound(statement: str) -> str:
    """A trigger body statement with its row references as parameters."""
    return re.sub(r"\b(?:NEW|OLD)\.\w+", "?", statement)


def test_maintenance_reaches_its_scope_by_index() -> None:
    """Each refresh recomputes the facts its scope names, never the library.

    A safety change, a policy activation and a change of generation are global
    inputs and are left out.
    Plans depend on the schema alone, so a small store fixes the plan an
    owner-scale store gets.
    """
    with tempfile.TemporaryDirectory() as directory:
        connection = _representative_database(
            Path(directory) / "application.sqlite3", works=40
        )
        try:
            body = schema._ATTENTION_REFRESH_SQL.split(" BEGIN ", 1)[1]
            delete, insert = (part.strip() for part in body.split("; ")[:2])
            statements = [
                _bound(delete),
                _bound(insert.split(") ", 1)[1].removesuffix("; END")),
                *(
                    _bound(scope.format(row="NEW"))
                    for table, (_operations, scope) in schema._ATTENTION_INPUTS.items()
                    # Global inputs: a safety change reaches every automatic
                    # field, a policy activation every proposal it resolves,
                    # and a change of generation every automatic decision.
                    if table
                    not in (
                        "automatic_safety_state",
                        "metadata_policy_resolutions",
                        "metadata_policy_state",
                    )
                ),
            ]
            plans = [
                _plan(connection, statement, (None,) * statement.count("?"))
                for statement in statements
            ]
            for plan in plans:
                assert not any(
                    re.match(r"SCAN (c|rc|result|mr|facts|policy|outcome)\b", step)
                    for step in plan
                ), plan
        finally:
            connection.close()


def test_one_decision_refreshes_one_field_at_any_library_size() -> None:
    """A decision's maintenance costs the same at 40 works and at 400."""
    costs = []
    for works in (40, 400):
        with tempfile.TemporaryDirectory() as directory:
            connection = _representative_database(
                Path(directory) / "application.sqlite3", works=works
            )
            try:
                case_id = connection.execute(
                    "SELECT review_case_id FROM current_review_packages "
                    "WHERE review_case_id IS NOT NULL ORDER BY item_id LIMIT 1"
                ).fetchone()[0]
                steps = 0
                ordinal = next_ordinal(connection)

                def progress() -> int:
                    nonlocal steps
                    steps += 100
                    return 0

                connection.set_progress_handler(progress, 100)
                connection.execute(
                    "INSERT INTO human_decisions(ordinal,decision_id,review_case_id,"
                    "proposal_id,target_fingerprint,destination,actor,outcome,"
                    "selected_value_document,idempotency_digest,request_digest,"
                    "occurred_at,document,connection_name,library_name,item_id,"
                    "target_field_document) VALUES(?,?,?,?,?,'title','owner','accept',"
                    "'null',?,?,1,'{}','primary','books','work','null')",
                    (
                        ordinal,
                        f"human_decision_{_hex(case_id)}",
                        case_id,
                        f"review_proposal_{_hex(case_id)}",
                        _hex(case_id),
                        _hex(case_id),
                        _hex(case_id),
                    ),
                )
                connection.set_progress_handler(None, 0)
                assert _facts(connection) == _derived(connection)
                costs.append(steps)
            finally:
                connection.close()
    assert costs[1] <= costs[0] * 1.5 + 200, costs


def test_update_guards_name_exactly_the_columns_the_facts_read(
    tmp_path: Path,
) -> None:
    """Derived from the source statement and each scope, not from reading them."""
    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        connection = repository._connection
        reads: dict[str, set[str]] = {}

        def record(
            action: int, table: str | None, column: str | None, *_: object
        ) -> int:
            if action == sqlite3.SQLITE_READ and table and column:
                reads.setdefault(table, set()).add(column)
            return sqlite3.SQLITE_OK

        connection.set_authorizer(record)
        connection.execute("EXPLAIN " + _ATTENTION_FACT_SOURCE_SQL).fetchall()
        connection.set_authorizer(None)
    updated = {
        table: reads.get(table, set()) | set(re.findall(r"\{row\}\.(\w+)", scope))
        for table, (operations, scope) in schema._ATTENTION_INPUTS.items()
        if "update" in operations
    }
    assert {
        table: set(columns)
        for table, columns in schema._ATTENTION_UPDATED_COLUMNS.items()
    } == updated
    # Every guarded column is compared by its stored value alone.
    for table, columns in schema._ATTENTION_UPDATED_COLUMNS.items():
        assert all(
            f"OLD.{name} IS NOT NEW.{name} COLLATE BINARY"
            in schema._ATTENTION_INPUT_TRIGGERS[f"{table}_refresh_attention_update"]
            for name in columns
        ), table


def test_a_write_that_changes_no_read_column_refreshes_no_fact(
    _state: Path, tmp_path: Path
) -> None:
    with closing(_open(_state, tmp_path)) as repository:
        connection = repository._connection
        _replay(repository)
        _resolve_policies(repository, "books-1")
        connection.execute(
            "INSERT INTO field_effect_suspensions(scope,connection_name,destination,"
            "reason,updated_at,document) "
            "VALUES('connection','primary','','connection_unavailable',1,'{}')"
        )

        def changes(sql: str, *parameters: object) -> tuple[int, int]:
            before = connection.total_changes
            rows = connection.execute(sql, parameters).rowcount
            return rows, connection.total_changes - before

        def stamped() -> int:
            return connection.execute(
                "SELECT coalesce(max(change_number),0) FROM change_numbers"
            ).fetchone()[0]

        # Each input rewritten to its own values: only the rows themselves,
        # and on a table Activity stamps on update, each row's one change
        # number (#2108).
        rewritten = []
        for table in schema._ATTENTION_UPDATED_COLUMNS:
            assignments = ",".join(
                f"{name}={name}" for name in _columns(connection, table)
            )
            stamps = int(
                f"{table}_change_number_update"
                in schema.CHANGE_NUMBER_TRIGGERS.get(table, {})
            )
            numbered = stamped()
            rows, changed = changes(f"UPDATE {table} SET {assignments}")
            assert changed == rows * (1 + stamps), table
            assert stamped() - numbered == rows * stamps, table
            if rows:
                rewritten.append(table)
        assert {
            "current_review_packages",
            "automatic_safety_state",
            "field_effect_suspensions",
            "metadata_policy_resolutions",
        } <= set(rewritten), rewritten
        # A repeated failure re-records only a suspension's reason and time.
        assert changes(
            "UPDATE field_effect_suspensions SET reason='insufficient_permission',"
            "updated_at=2,document='{\"again\":1}'"
        ) == (1, 1)
        connection.execute("DELETE FROM field_effect_suspensions")
        # Re-recording the safety state writes every column; only its time moves.
        decisions = repository._decisions
        state = decisions.automatic_safety_state()
        _shadow_outcome(
            repository, _quiet(connection, "isbn"), (("isbn", "applied", "automatic"),)
        )
        before = connection.total_changes
        decisions._set_automatic_safety_state(state, 2)
        assert connection.total_changes - before == 1
        facts = _facts(connection)
        decisions._set_automatic_safety_state(
            type(state)(
                not state.paused, state.global_suspension, state.category_suspensions
            ),
            3,
        )
        assert connection.total_changes - before > 2
        assert _facts(connection) == _derived(connection) != facts


def _predecessor(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return sorted(
        connection.execute(_PRE_1249_WITH_KEPT_COVER_SQL).fetchall(), key=repr
    )


def test_the_predecessor_oracle_is_mains_fact_source_before_1249() -> None:
    # Main read one cover selection table then (#2038).
    assert (
        hashlib.sha256(
            pre_2038_attention_sql(_PRE_1249_ATTENTION_FACT_SOURCE_SQL).encode()
        ).hexdigest()
        == "1513216e8213975ceedf17f5ddd01cf7f3ba4c8ab6c68678f9013399bc7b9d86"
    )
    # Exactly two edits: the audiobook clause leaves, and narrators asks
    # beside authors; #1285 later lets a withdrawn field ask again, #1310
    # keeps a verified current cover out of the cover branch, #1573 lets
    # only the active generation's automatic decision settle a field, and
    # #1363 splits the cover branch by the measured stage.
    assert _ATTENTION_FACT_SOURCE_SQL.count(_NARRATORS_ASK) == 1
    assert _PRE_1249_ATTENTION_FACT_SOURCE_SQL.count(_AUTHORS_ASK) == 1
    assert (
        _PRE_1249_ATTENTION_FACT_SOURCE_SQL.replace("OR facts.format <> 'epub' ", "", 1)
        .replace(_AUTHORS_ASK, _AUTHORS_ASK + _NARRATORS_ASK, 1)
        .replace(PRIOR_HUMAN_DECIDED_SQL, HUMAN_DECIDED_SQL, 1)
        .replace(PRIOR_AUTOMATIC_DECIDED_SQL, AUTOMATIC_DECIDED_SQL, 1)
        .replace("'$.manual_ready')=1)", "'$.manual_ready')=1)" + _KEPT_COVER_SQL, 1)
        .replace(_FACT_REFRESH_SQL, _RAW_REFRESH_SQL, 1)
        .replace(MANUAL_READY_COVER_ATTENTION_SQL, MEASURED_COVER_ATTENTION_SQL, 1)
        == PRE_1346_ATTENTION_FACT_SOURCE_SQL
    )


def test_ebook_facts_equal_the_predecessor_derivation(_state: Path) -> None:
    """Removing the audiobook clause moves no ebook fact (#1249)."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "state.sqlite3"
        shutil.copyfile(_state, path)
        with closing(sqlite3.connect(path)) as connection:
            schema._register_casefold(connection)
            assert connection.execute(
                "SELECT count(*) FROM metadata_report_browse_facts WHERE format<>'epub'"
            ).fetchone() == (0,)
            assert _facts(connection) == _derived(connection)
            assert _derived(connection) == _predecessor(connection)
            # Negative control: one recording separates the two derivations.
            report = _one(
                connection,
                "SELECT report_id FROM review_cases WHERE review_case_id=?",
                _quiet(connection, "isbn"),
            )[0]
            connection.execute(
                "UPDATE metadata_report_browse_facts SET format='m4b' "
                "WHERE report_id=?",
                (report,),
            )
            assert _derived(connection) != _predecessor(connection)
        connection = _representative_database(path.with_name("r.sqlite3"), works=40)
        try:
            assert _derived(connection)
            assert _derived(connection) == _predecessor(connection)
        finally:
            connection.close()


def test_open_refuses_a_store_maintained_by_the_predecessor_source(
    _state: Path, tmp_path: Path
) -> None:
    path = tmp_path / "predecessor.sqlite3"
    shutil.copyfile(_state, path)
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(
            "DROP TRIGGER review_attention_refresh_apply;"
            + schema._ATTENTION_REFRESH_SQL.replace(
                _ATTENTION_FACT_SOURCE_SQL, _PRE_1249_WITH_KEPT_COVER_SQL, 1
            )
            + ";"
        )
    before = path.read_bytes()
    with pytest.raises(
        MetadataReportError, match="^database is unavailable or incompatible$"
    ):
        open_repository(path, create=False)
    assert path.read_bytes() == before


def test_a_recordings_settled_fill_has_no_attention_fact(tmp_path: Path) -> None:
    """A settled ASIN fill under Ask asks for nothing, as an ebook's would."""
    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        connection = repository._connection
        # Activation needs one Automatic option; isbn forms no field here.
        case_id, _ = publish_audiobook_preview(
            repository, admitted_audiobook_report(), ("isbn_form",)
        )
        assert _one(
            connection,
            "SELECT unresolved_choice,has_owner_decision_actions "
            "FROM review_case_field_facts WHERE review_case_id=? AND destination='asin'",
            case_id,
        ) == (0, 1)
        assert _facts(connection) == _derived(connection)
        assert "asin" not in {row[4] for row in _facts(connection)}
        # Control: the predecessor derivation counted it on the format alone.
        assert "asin" in {row[4] for row in _predecessor(connection)}


def test_pinning_and_a_changed_pin_keep_the_facts_equal_to_the_live_attention(
    tmp_path: Path,
) -> None:
    """Each pin step refreshes the field's fact, and the Library agrees (#1346)."""
    from mechanical_librarian.application.review_web import BrowseReviewLibrary
    from tests.support.automatic_title import title_store as _store
    from tests.support.owner_values import rewritten

    store, report, _ = _store(tmp_path, title="ask")
    connection = store.repository._connection

    def title_asked() -> bool:
        facts = _facts(connection)
        assert facts == _derived(connection)
        (item,) = cast(
            "list[dict[str, object]]",
            BrowseReviewLibrary(store.repository).library(
                lens="all", search=None, limit=25, cursor=None
            )["items"],
        )
        assert item["attention_count"] == len(facts)
        return any(fact[4] == "title" for fact in facts)

    store.publish(report)
    assert title_asked()
    store.decide("pin")
    assert not title_asked()
    store.publish(rewritten(report, title="Another Example Title"))
    assert title_asked()
    store.publish(rewritten(report, publisher="Changed Elsewhere"))
    assert not title_asked()
    store.publish(rewritten(report, title="Another Example Title"))
    store.decide("unpin")
    assert title_asked()
    store.close()


def test_a_pin_over_a_chosen_value_keeps_the_facts_equal_to_the_live_attention(
    tmp_path: Path,
) -> None:
    """A pin on a chosen value leaves the field settled by its choice, an
    unpin leaves the choice, and a pinned choice never read back asks; the
    facts and the Library agree at each step (#1346, K-D15)."""
    from mechanical_librarian.application.review_web import BrowseReviewLibrary
    from tests.support.automatic_title import title_store as _store
    from tests.support.owner_values import rewritten

    store, report, _ = _store(tmp_path, title="ask")
    connection = store.repository._connection

    def title_asked(pinned: int) -> bool:
        facts = _facts(connection)
        assert facts == _derived(connection)
        (item,) = cast(
            "list[dict[str, object]]",
            BrowseReviewLibrary(store.repository).library(
                lens="all", search=None, limit=25, cursor=None
            )["items"],
        )
        assert (item["attention_count"], item["pinned_count"]) == (len(facts), pinned)
        return any(fact[4] == "title" for fact in facts)

    store.publish(report)
    assert title_asked(0)
    store.decide("owner_entered", {"kind": "text", "value": "The Silent Orchard"})
    assert not title_asked(0)
    store.decide("pin")
    assert not title_asked(1)
    store.decide("unpin")
    assert not title_asked(0)
    store.decide("pin")
    store.decide("owner_entered", {"kind": "text", "value": "Another Chosen Title"})
    assert not title_asked(0)
    store.decide("pin")
    assert not title_asked(1)
    # The choice was never written, so the next case carries its pin as changed.
    store.publish(rewritten(report, publisher="Changed Elsewhere"))
    assert title_asked(1)
    store.decide("unpin")
    assert title_asked(0)
    store.close()


def _kept_store_attention(tmp_path: Path, *, pin: bool):
    """A written work kept for its recent write, with the reader of what it
    asks: the facts, which equal their derivation, and the Library's count."""
    from mechanical_librarian.application.review_web import BrowseReviewLibrary
    from tests.support.owner_values import OwnerStore
    from tests.support.review_cases import _report

    store = OwnerStore(tmp_path, _report())
    connection = store.repository._connection

    def asked() -> tuple[object, ...]:
        facts = _facts(connection)
        assert facts == _derived(connection)
        (item,) = cast(
            "list[dict[str, object]]",
            BrowseReviewLibrary(store.repository).library(
                lens="all", search=None, limit=25, cursor=None
            )["items"],
        )
        assert item["attention_count"] == len(facts)
        assert store.repository.count_current_attention_fields(None, ()) == len(facts)
        return tuple(fact[4] for fact in facts)

    assert "title" in asked()
    written = "Exact evaluator candidate"
    decision = store.decide("owner_entered", {"kind": "text", "value": written})
    if pin:
        store.decide("pin")
    store.write(decision)
    (verified_at,) = connection.execute(
        "SELECT MAX(occurred_at) FROM field_effect_events WHERE kind='verified'"
    ).fetchone()
    store.publish(_report(written, competing=False), now=verified_at + 1)
    assert store.repository.review_case_kept(store.case.review_case_id)
    return store, asked, verified_at


def test_a_kept_case_asks_nothing_its_earlier_case_answered(
    tmp_path: Path,
) -> None:
    """A case kept for a recent write has nothing to decide, so the earlier
    case's answer, which nothing carried here, settles its field rather than
    asking it: no attention fact and no count (#1523, S18; C2b-15, C2b-18)."""
    store, asked, _ = _kept_store_attention(tmp_path, pin=False)
    assert asked() == ()
    store.close()


def test_a_changed_pin_on_a_kept_case_asks(tmp_path: Path) -> None:
    """A pin whose value changed elsewhere asks on a kept case as on any
    case; while the pinned value stays, nothing is asked (#1523, S18)."""
    from tests.support.review_cases import _report

    store, asked, verified_at = _kept_store_attention(tmp_path, pin=True)
    assert asked() == ()
    store.publish(_report("Changed Elsewhere", actionable=False), now=verified_at + 2)
    assert store.repository.review_case_kept(store.case.review_case_id)
    assert asked() == ("title",)
    store.close()


def _transition_reason(connection: sqlite3.Connection) -> str:
    return connection.execute(
        "SELECT transition.reason FROM current_review_case_lineages pointer "
        "JOIN review_case_transitions transition "
        "ON transition.transition_id=pointer.transition_id"
    ).fetchone()[0]


def test_a_changed_pin_keeps_a_case_with_nothing_else_to_decide(
    tmp_path: Path,
) -> None:
    """A work never written, whose pinned value changed elsewhere while no
    source proposes anything, keeps a case that asks the pin instead of
    retiring silently. It is kept like a written work's case, so it asks for
    no cover or description advice (ADR-0105)."""
    from tests.support.owner_values import OwnerStore
    from tests.support.review_cases import _report

    store = OwnerStore(tmp_path, _report())
    store.decide("pin")
    assert (
        store.admit(_report("Changed Elsewhere", actionable=False), now=store.clock())
        == "superseded"
    )
    assert _transition_reason(store.repository._connection) == "actionable"
    assert store.repository.review_case_kept(store.case.review_case_id)
    # The record keeps the pin, which reads as changed on the kept case.
    assert store.repository._connection.execute(
        "SELECT "
        + _pin_record_sql(":case", "'title'", True)
        + ","
        + _pin_record_sql(":case", "'title'", False),
        {"case": store.case.review_case_id},
    ).fetchall() == [(0, 1)]
    assert [fact[4] for fact in _facts(store.repository._connection)] == ["title"]
    # Read back with the pinned value, the work has nothing to ask again.
    assert store.admit(_report(actionable=False), now=store.clock()) == "retired"
    assert _facts(store.repository._connection) == []
    store.close()


def test_a_pin_still_in_force_lets_a_case_with_nothing_to_decide_retire(
    tmp_path: Path,
) -> None:
    """A pin that still holds its value asks nothing, so the work retires
    when nothing is left to decide, with or without a scan time."""
    from tests.support.owner_values import OwnerStore
    from tests.support.review_cases import _report

    store = OwnerStore(tmp_path, _report())
    store.decide("pin")
    assert store.admit(_report(actionable=False), now=store.clock()) == "retired"
    store.close()


def test_a_changed_pin_keeps_the_case_without_a_scan_time(tmp_path: Path) -> None:
    """Only the recent-write rule needs the scan's time; a changed pin keeps
    the case on any admission."""
    from tests.support.owner_values import OwnerStore
    from tests.support.review_cases import _report

    store = OwnerStore(tmp_path, _report())
    store.decide("pin")
    assert store.admit(_report("Changed Elsewhere", actionable=False)) == "superseded"
    store.close()
