from __future__ import annotations

import hashlib
import re
import sqlite3
import tempfile
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import review_sql
from mechanical_librarian.adapters.persistence.genre_answers import read_listing
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.application.review_web import (
    BrowseReviewLibrary,
    _encode_cursor,
)
from mechanical_librarian.domain.genre_list import genre_name_digest, genre_name_key
from mechanical_librarian.domain.name_variants import name_form_digest
from tests.support import bounded_reads, representative_library
from tests.support.owner_responsiveness import OwnerResponsivenessFixture

# A work's attention facts by its key; where the case's ids come from their
# covering index after the facts, the search binds the work alone (#2116).
_FACTS_BY_KEY = (
    "SEARCH f USING PRIMARY KEY (connection_name=? AND library_name=? AND item_id=?"
)
# The listing joins read a comparison's currentness and a case's ids from
# their covering indexes, never the wide rows (#2116).
_POINTED_CURRENTNESS = (
    "SEARCH pointed USING COVERING INDEX cover_considerations_currentness"
)
_CASE_LISTING = "SEARCH rc USING COVERING INDEX review_cases_listing"


def test_measured_indexes_bound_representative_library_reads() -> None:
    with tempfile.TemporaryDirectory() as directory:
        connection = representative_library._representative_database(
            Path(directory) / "application.sqlite3"
        )
        try:
            lineage_plan = representative_library._plan(
                connection,
                review_sql._LATEST_PREPARATION_WORK_SQL,
                ("primary", "books", "item-0000"),
            )
            shadow_plan = representative_library._plan(
                connection,
                review_sql._SHADOW_OUTCOME_HISTORY_SQL,
                ("review_case_" + "0" * 64, 100),
            )
            count_plan = representative_library._plan(
                connection,
                review_sql._CURRENT_REVIEW_CASE_COUNT_SQL,
                (None, None, None, "", "", "", "", "", "[]", ""),
            )
            assert any(
                "USING INDEX review_preparation_work_lineage_history" in step
                for step in lineage_plan
            )
            assert not any("TEMP B-TREE" in step for step in lineage_plan)
            assert any(
                "USING INDEX shadow_decision_outcomes_case_history" in step
                or "USING COVERING INDEX shadow_decision_outcomes_case_history" in step
                for step in shadow_plan
            )
            assert not any("TEMP B-TREE" in step for step in shadow_plan)
            # Since #1232 the count reads each work's persisted attention facts
            # by key, and a cover fact's consideration by index, per work.
            assert any(_FACTS_BY_KEY in step for step in count_plan)
            assert any(_POINTED_CURRENTNESS in step for step in count_plan)
            assert any(_CASE_LISTING in step for step in count_plan)
            assert not any(re.match(r"SCAN (f|pointed)\b", step) for step in count_plan)
            assert not any("result VIRTUAL TABLE" in step for step in count_plan)

            result, steps, elapsed = bounded_reads._count_with_step_limit(
                connection, 1_000_000
            )
            assert result == (
                representative_library._WORKS,
                bounded_reads._representative_owner_action_count(
                    representative_library._WORKS
                )
                - representative_library._representative_human_decision_count(
                    representative_library._WORKS
                ),
            )
            assert steps <= 1_000_000
            assert elapsed < 1.0

            sizes = dict(
                connection.execute(
                    "SELECT name,sum(pgsize) FROM dbstat WHERE name IN "
                    "('review_preparation_work_lineage_history',"
                    "'shadow_decision_outcomes_case_history') GROUP BY name"
                )
            )
            assert set(sizes) == {
                "review_preparation_work_lineage_history",
                "shadow_decision_outcomes_case_history",
            }
            assert all(
                type(size) is int and size <= 1_048_576 for size in sizes.values()
            )

            connection.execute("DROP INDEX review_preparation_work_lineage_history")
            connection.commit()
            unindexed_lineage = representative_library._plan(
                connection,
                review_sql._LATEST_PREPARATION_WORK_SQL + " /* unindexed */",
                ("primary", "books", "item-0000"),
            )
            assert any(
                "SCAN review_preparation_work" in step for step in unindexed_lineage
            )
            assert any("TEMP B-TREE" in step for step in unindexed_lineage)
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                bounded_reads._call_with_step_limit(
                    connection,
                    2_000_000,
                    lambda: bounded_reads._read_each_preparation_lineage(connection),
                )

            connection.execute("DROP INDEX shadow_decision_outcomes_case_history")
            connection.commit()
            with pytest.raises(sqlite3.OperationalError, match="interrupted"):
                bounded_reads._call_with_step_limit(
                    connection,
                    2_000_000,
                    lambda: bounded_reads._read_each_shadow_history(connection),
                )
        finally:
            connection.close()


def test_production_surfaces_use_measured_indexes_within_scale_budget() -> None:
    with tempfile.TemporaryDirectory() as directory:
        connection = representative_library._representative_database(
            Path(directory) / "application.sqlite3"
        )
        repository = SQLiteMetadataReportRepository(connection)
        browse = BrowseReviewLibrary(repository)
        case_id = str(
            connection.execute(
                "SELECT review_case_id FROM review_cases LIMIT 1"
            ).fetchone()[0]
        )
        calls: tuple[tuple[str, Callable[[], object]], ...] = (
            (
                "Library",
                lambda: browse.library(lens="all", search=None, limit=50, cursor=None),
            ),
            (
                "Library attention lens",
                lambda: browse.library(
                    lens="needs_attention", search=None, limit=50, cursor=None
                ),
            ),
            (
                "Library search",
                lambda: browse.library(
                    lens="all",
                    search="Representative title 0198",
                    limit=50,
                    cursor=None,
                ),
            ),
            (
                "Library active label search",
                lambda: browse.library(
                    lens="all",
                    search="Active Reading Room",
                    limit=50,
                    cursor=None,
                    library_labels=(("primary", "books", "Active Reading Room"),),
                ),
            ),
            (
                "Attention",
                lambda: browse.attention(search=None, limit=50, cursor=None),
            ),
            # With a visit recorded and 300 works past its boundary, the New
            # lens reads the same relation plus one report probe a work (#1351).
            (
                "Library new lens",
                lambda: browse.library(
                    lens="new", search=None, limit=50, cursor=None, now=1_000
                ),
            ),
            # Library progress counts every candidate, as each page's totals
            # do, and reads no shadow outcome (#1335).
            ("Library progress", lambda: browse.progress()),
        )
        seen = representative_library._WORKS - 300
        connection.execute(
            "INSERT INTO library_visit VALUES(1,?,?,?,?,?,?,1000)",
            (
                seen,
                representative_library._WORKS,
                seen,
                seen,
                representative_library._WORKS,
                seen,
            ),
        )
        connection.commit()
        library_steps = 0
        for name, call in calls:
            result, steps, elapsed = bounded_reads._call_with_step_limit(
                connection, bounded_reads._READ_VM_STEP_BUDGET, call
            )
            assert result is not None, name
            assert steps <= bounded_reads._READ_VM_STEP_BUDGET, name
            assert elapsed < bounded_reads._READ_WALL_BUDGET_SECONDS, name
            if name == "Library":
                library_steps = steps
            elif name == "Library progress":
                assert steps <= library_steps * 3 // 2, (steps, library_steps)

            statements: list[str] = []
            connection.set_trace_callback(statements.append)
            try:
                call()
            finally:
                connection.set_trace_callback(None)
            materialized = next(
                statement
                for statement in statements
                if "CANDIDATES AS MATERIALIZED (SELECT" in statement.upper()
            )
            materialized_plan = representative_library._plan(
                connection, materialized, ()
            )
            # Since #1232 candidates read persisted attention facts by key and
            # test a cover fact's live authority through its consideration.
            assert any(_FACTS_BY_KEY in step for step in materialized_plan), name
            assert any(_POINTED_CURRENTNESS in step for step in materialized_plan), name
            assert any(_CASE_LISTING in step for step in materialized_plan), name
            assert not any(
                re.match(r"SCAN (f|pointed)\b", step) for step in materialized_plan
            ), name

        plan_calls = tuple(
            (name, call) for name, call in calls if name != "Library progress"
        ) + (
            (
                "selected work and history",
                lambda: repository.read_current_review_case(case_id, 100),
            ),
        )
        for name, call in plan_calls:
            field_fact_statements = tuple(
                statement
                for statement in representative_library._traced_selects(
                    connection, call
                )
                if "shadow_outcome_field_facts" in statement
            )
            assert field_fact_statements, name
            for statement in field_fact_statements:
                assert any(
                    "shadow_outcome_field_facts_case" in step
                    for step in representative_library._plan(connection, statement, ())
                ), name
        history_statements = tuple(
            statement
            for statement in representative_library._traced_selects(
                connection,
                lambda: repository.read_current_review_case(case_id, 100),
            )
            if "FROM shadow_decision_outcomes " in statement
        )
        assert history_statements
        assert all(
            any(
                "shadow_decision_outcomes_case_history" in step
                for step in representative_library._plan(connection, statement, ())
            )
            for statement in history_statements
        )

        # SQLite 3.53 skipped the per-row lineage walk only while no
        # suspension existed; one for another connection changes no result
        # and must leave every surface inside the same budget (#1211).
        connection.execute(
            "INSERT INTO field_effect_suspensions(scope,connection_name,destination,"
            "reason,updated_at,document) VALUES('connection','other','',"
            "'connection_unavailable',0,'{}')"
        )
        connection.commit()
        for name, call in calls:
            result, steps, elapsed = bounded_reads._call_with_step_limit(
                connection, bounded_reads._READ_VM_STEP_BUDGET, call
            )
            assert result is not None, name
            assert steps <= bounded_reads._READ_VM_STEP_BUDGET, name
            assert elapsed < bounded_reads._READ_WALL_BUDGET_SECONDS, name
        repository.close()


def test_deep_browse_pages_sort_thin_keys_before_loading_documents() -> None:
    """A page's document payload stays fixed past 2,000 attention rows."""
    with tempfile.TemporaryDirectory() as directory:
        connection = representative_library._representative_database(
            Path(directory) / "application.sqlite3", works=4_100
        )
        repository = SQLiteMetadataReportRepository(connection)
        browse = BrowseReviewLibrary(repository)
        try:
            calls = (
                (
                    "library",
                    lambda cursor: browse.library(
                        lens="all", search=None, limit=50, cursor=cursor
                    ),
                ),
                (
                    "attention",
                    lambda cursor: browse.attention(
                        search=None, limit=50, cursor=cursor
                    ),
                ),
            )
            for surface, call in calls:
                first = call(None)
                page = first
                seen = 0
                while True:
                    page_items = page["items"]
                    assert type(page_items) is list
                    seen += len(page_items)
                    next_cursor = page["next_cursor"]
                    assert next_cursor is None or type(next_cursor) is str
                    if next_cursor is None:
                        break
                    page = call(next_cursor)
                cursor = _encode_cursor(
                    1_500,
                    surface,
                    "all" if surface == "library" else "needs_attention",
                    None,
                )
                deep = call(cursor)
                first_items = first["items"]
                deep_items = deep["items"]
                assert type(first_items) is list
                assert type(deep_items) is list
                assert len(first_items) == 50
                assert len(deep_items) == 50
                if surface == "attention":
                    total = first["total"]
                    assert type(total) is int
                    assert total >= 2_000
                else:
                    counts = first["counts"]
                    assert type(counts) is dict
                    total = counts["all"]
                    assert type(total) is int
                assert seen == total
                statements: list[str] = []
                connection.set_trace_callback(statements.append)
                try:
                    call(cursor)
                finally:
                    connection.set_trace_callback(None)
                statement = next(
                    value
                    for value in statements
                    if "CANDIDATES AS MATERIALIZED (SELECT" in value.upper()
                )
                # Everything before the page's document select chooses and
                # orders keys: it reads no case or report document at all, and
                # takes its sort key from the persisted browse facts (#1199).
                sorter, documents = statement.split(") SELECT rc.document", 1)
                # Whole words: a digest column such as `mr.document_digest` is a
                # thin key, not the document.
                assert re.search(r"\b(?:rc|mr)\.document\b", sorter) is None
                assert "facts.title_key AS title_order" in sorter
                assert "JOIN metadata_report_browse_facts facts" in sorter
                assert documents.startswith(",")
                assert re.search(r"\bmr\.document\b", documents) is not None
                plan = representative_library._plan(connection, statement, ())
                assert any("SEARCH facts USING PRIMARY KEY" in step for step in plan)
                assert sum("MATERIALIZE candidates" in step for step in plan) == 1
                # The documents come from the case and report rows joined to
                # the limited page of keys; the sorter's own joins to those
                # tables read thin columns only, as the text above proves.
                limited = plan.index("SCAN page LEFT-JOIN")
                assert plan.index("MATERIALIZE page") < limited
                for joined in ("rc", "mr"):
                    assert any(
                        step.startswith(f"SEARCH {joined} ")
                        and step.endswith("LEFT-JOIN")
                        for step in plan[limited + 1 :]
                    )
                if surface == "attention":
                    assert "AS disposition" not in sorter
                    assert "AS disposition" in documents
                    assert "count(*) AS total FROM attentive" in sorter
                else:
                    assert "COALESCE(sum(attention),0)" in sorter
        finally:
            repository.close()


def test_opening_a_work_reads_no_more_as_the_library_grows(tmp_path: Path) -> None:
    """Opening the same work takes the same VM steps at 200 and 800 works (#2116).

    Each detail read walked every cover selection, cover event, no-change and
    description candidate in the library, so its steps grew with the library.
    """
    steps: list[int] = []
    for works in (200, 800):
        root = tmp_path / str(works)
        root.mkdir(mode=0o700)
        fixture = OwnerResponsivenessFixture(root, works, mixed=True)
        try:
            case_id = fixture.cases[2].review_case_id
            fixture.application.case_detail(case_id)
            connection = fixture.repository._connection
            counted = 0

            def count() -> int:
                nonlocal counted
                counted += 1
                return 0

            connection.set_progress_handler(count, 1)
            try:
                fixture.application.case_detail(case_id)
            finally:
                connection.set_progress_handler(None, 0)
            steps.append(counted)
        finally:
            fixture.close()
    assert steps[1] <= steps[0] * 11 // 10, steps


def test_name_variant_reads_stay_within_budget_at_scale(tmp_path: Path) -> None:
    """The Names reads (#1522) over 4,100 works: each one statement within
    the read budget, every group reached through the pages' cursors."""
    connection = representative_library._representative_database(
        tmp_path / "application.sqlite3", works=4_100, names=True
    )
    repository = SQLiteMetadataReportRepository(connection)
    try:
        narrator = representative_library._NAME_FORMS[0].format(
            representative_library._person(9_000)
        )
        offset = 0
        groups = 0
        while True:
            page, steps, elapsed = bounded_reads._call_with_step_limit(
                connection,
                bounded_reads._READ_VM_STEP_BUDGET,
                partial(
                    repository.read_name_groups,
                    "primary",
                    "books",
                    "authors",
                    51,
                    offset,
                ),
            )
            assert steps <= bounded_reads._READ_VM_STEP_BUDGET, offset
            assert elapsed < bounded_reads._READ_WALL_BUDGET_SECONDS, offset
            groups += min(len(page.groups), 50)
            if len(page.groups) <= 50:
                break
            offset += 50
        assert groups == page.total_groups == 1_025
        for name, call in (
            ("summary", repository.read_name_variant_counts),
            (
                "works",
                lambda: repository.read_name_works(
                    "primary",
                    "books",
                    "narrators",
                    name_form_digest(narrator),
                    21,
                    0,
                ),
            ),
        ):
            result, steps, elapsed = bounded_reads._call_with_step_limit(
                connection, bounded_reads._READ_VM_STEP_BUDGET, call
            )
            assert result, name
            assert steps <= bounded_reads._READ_VM_STEP_BUDGET, name
            assert elapsed < bounded_reads._READ_WALL_BUDGET_SECONDS, name
    finally:
        repository.close()


def test_genre_reads_stay_within_budget_at_scale(tmp_path: Path) -> None:
    """The genre list reads (#1347) over 4,100 works: every value the list
    counts, and one name's works found by its token, each within the read
    budget."""
    connection = representative_library._representative_database(
        tmp_path / "application.sqlite3", works=4_100, genres=True
    )
    repository = SQLiteMetadataReportRepository(connection)
    try:
        token = genre_name_digest(genre_name_key("Shelf 07"))
        for name, call in (
            ("uses", lambda: repository.read_genre_name_uses("books")),
            ("works", lambda: repository.read_genre_works("books", token, 5)),
        ):
            result, steps, elapsed = bounded_reads._call_with_step_limit(
                connection, bounded_reads._READ_VM_STEP_BUDGET, call
            )
            assert result, name
            assert steps <= bounded_reads._READ_VM_STEP_BUDGET, (name, steps)
            assert elapsed < bounded_reads._READ_WALL_BUDGET_SECONDS, name
        uses = repository.read_genre_name_uses("books")
        assert len(uses) == 8_200
        total, works = repository.read_genre_works("books", token, 5)
        assert (total, len(works)) == (82, 5)
    finally:
        repository.close()


def _write_every_held_name_away(connection: sqlite3.Connection) -> None:
    """The heaviest ledger for the genre reads: every name every work holds
    was applied by a press, and each of those writes is verified."""
    digest = lambda text: hashlib.sha256(text.encode()).hexdigest()  # noqa: E731
    copied = [
        row[1]
        for row in connection.execute("PRAGMA table_info(human_decisions)")
        if row[1]
        not in {
            "ordinal",
            "decision_id",
            "review_case_id",
            "connection_name",
            "library_name",
            "item_id",
            "carried_from",
            "idempotency_digest",
        }
    ]
    (template,) = connection.execute(
        "SELECT decision_id FROM human_decisions LIMIT 1"
    ).fetchone()
    held = connection.execute(
        "SELECT ml.connection_name,ml.library_name,ml.item_id,ml.review_case_id,"
        "gn.name_key FROM current_review_packages ml "
        "JOIN metadata_report_genre_names gn ON gn.report_id=ml.report_id "
        "AND gn.origin='held'"
    ).fetchall()
    presses: dict[str, int] = {}
    connection.execute("PRAGMA foreign_keys=OFF")
    with connection:
        for index, (name, library, item, case, key) in enumerate(held):
            decision = "human_decision_" + digest(f"decision{index}")
            connection.execute(
                "INSERT INTO human_decisions(idempotency_digest,decision_id,"
                "review_case_id,connection_name,library_name,item_id,"
                + ",".join(copied)
                + ") SELECT ?,?,?,?,?,?,"
                + ",".join(copied)
                + " FROM human_decisions WHERE decision_id=?",
                (digest(f"key{index}"), decision, case, name, library, item, template),
            )
            connection.execute(
                "INSERT INTO field_effects(plan_id,decision_id,connection_name,"
                "library_name,work_id,destination,state,attempt,updated_at,document) "
                "VALUES(?,?,?,?,?,'genres','verified',1,1,'{}')",
                (
                    "effect_plan_" + digest(f"plan{index}"),
                    decision,
                    name,
                    library,
                    item,
                ),
            )
            position = presses.get(key, 0)
            press = digest(f"press{key}{position // 200}")
            if position % 200 == 0:
                connection.execute(
                    "INSERT INTO genre_answer_applications VALUES"
                    "(?,?,1,?,?,NULL,?,200,?,?,1)",
                    (
                        press,
                        library,
                        key,
                        key,
                        digest("group"),
                        digest(press),
                        digest("r"),
                    ),
                )
            connection.execute(
                "INSERT INTO genre_answer_application_works VALUES"
                "(?,?,?,?,?,'chosen',?,1)",
                (press, name, item, position % 200, case, decision),
            )
            presses[key] = position + 1
    connection.execute("PRAGMA foreign_keys=ON")


@pytest.mark.parametrize("written", (False, True))
def test_genre_reads_leave_written_works_within_budget_at_scale(
    tmp_path: Path, written: bool
) -> None:
    """S-5 (#1347): a work whose write from a press of the name is verified
    leaves the name's uses, its works and the press's listing. Over 4,100
    works, with no press and with every held name written away, each read
    stays within the read budget."""
    connection = representative_library._representative_database(
        tmp_path / "application.sqlite3", works=4_100, genres=True
    )
    if written:
        _write_every_held_name_away(connection)
    repository = SQLiteMetadataReportRepository(connection)
    try:
        token = genre_name_digest(genre_name_key("Shelf 07"))
        key = genre_name_key("Shelf 07")
        results = {}
        for name, call in (
            ("uses", lambda: repository.read_genre_name_uses("books")),
            ("works", lambda: repository.read_genre_works("books", token, 5)),
            (
                "listing",
                lambda: read_listing(connection, "books", token, key, None, 200),
            ),
        ):
            result, steps, elapsed = bounded_reads._call_with_step_limit(
                connection, bounded_reads._READ_VM_STEP_BUDGET, call
            )
            assert steps <= bounded_reads._READ_VM_STEP_BUDGET, (name, steps)
            assert elapsed < bounded_reads._READ_WALL_BUDGET_SECONDS, name
            results[name] = result
        assert len(results["uses"]) == (0 if written else 8_200)
        assert results["works"][0] == (0 if written else 82)
        assert results["listing"][0] == (0 if written else 82)
    finally:
        repository.close()
