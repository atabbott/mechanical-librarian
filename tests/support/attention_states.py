"""Library states that decide what a book asks, and every page that counts them."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import next_ordinal
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_web import LibraryLensFilter
from mechanical_librarian.domain.cover_automatic_decision import (
    SCHEMA_VERSION as COVER_AUTOMATIC_DECISION_SCHEMA,
)
from mechanical_librarian.domain.human_decision import COVER_SELECTION_AUTHORITY_SCHEMA
from mechanical_librarian.domain.shadow_decision import (
    DECISION_POLICY_SHA256,
    DECISION_POLICY_VERSION,
)
from mechanical_librarian.domain.shadow_outcome import SHADOW_OUTCOME_SCHEMA

_LABELS = (("primary", "books-1", "Owner room books-1"),)


_SEARCHES = (None, "work-000", "books-2", "deliberately", "absent")


_LENSES: tuple[LibraryLensFilter | None, ...] = (
    None,
    "needs_attention",
    "no_attention_needed",
    "not_matched",
)


_PAGES = ((50, 0), (7, 7), (5, 28))


def _library(
    repository: SQLiteMetadataReportRepository,
) -> tuple[object, ...]:
    """Every Library page, lens and count this state answers."""
    values: list[object] = []
    for search in _SEARCHES:
        values.append(repository.count_current_review_cases(search, _LABELS))
        for limit, offset in _PAGES:
            for lens in _LENSES:
                page = repository.read_current_library_page(
                    search, limit, offset, lens, _LABELS
                )
                values.append(
                    (
                        page.rows,
                        page.total,
                        page.attention_total,
                        page.not_matched_total,
                        page.match_reasons,
                    )
                )
    return tuple(values)


def _hex(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def _case_ids(repository: SQLiteMetadataReportRepository) -> list[str]:
    return [
        row[0]
        for row in repository._connection.execute(
            "SELECT review_case_id FROM current_review_packages "
            "WHERE review_case_id IS NOT NULL ORDER BY item_id"
        )
    ]


def _human_decision(
    repository: SQLiteMetadataReportRepository, case_id: str, destination: str
) -> None:
    key = _hex(f"human:{case_id}:{destination}")
    repository._connection.execute(
        "INSERT INTO human_decisions(ordinal,decision_id,review_case_id,proposal_id,"
        "target_fingerprint,destination,actor,outcome,selected_value_document,"
        "idempotency_digest,request_digest,occurred_at,document,"
        "connection_name,library_name,item_id,target_field_document) "
        "VALUES(?,?,?,?,?,?,'owner','accept','null',?,?,1,'{}',"
        "'primary','books','work','null')",
        (
            next_ordinal(repository._connection),
            f"human_decision_{key}",
            case_id,
            f"review_proposal_{key}",
            key,
            destination,
            key,
            key,
        ),
    )


def _automatic_decision(
    repository: SQLiteMetadataReportRepository, case_id: str, destination: str
) -> None:
    key = _hex(f"automatic:{case_id}:{destination}")
    repository._connection.execute(
        "INSERT INTO automatic_decisions(decision_id,review_case_id,destination,"
        "idempotency_digest,occurred_at,document,policy_generation) "
        "SELECT ?,?,?,?,1,json_object('policy_generation',generation),generation "
        "FROM metadata_policy_state",
        (f"automatic_decision_{key}", case_id, destination, key),
    )


def _consideration(
    repository: SQLiteMetadataReportRepository, case_id: str
) -> tuple[str, dict[str, object]]:
    consideration_id, currentness = repository._connection.execute(
        "SELECT consideration.consideration_id,consideration.currentness_document "
        "FROM current_cover_considerations current_cover JOIN cover_considerations "
        "consideration USING(consideration_id) WHERE current_cover.review_case_id=?",
        (case_id,),
    ).fetchone()
    return consideration_id, json.loads(currentness)


def _cover_selection(
    repository: SQLiteMetadataReportRepository,
    case_id: str,
    kind: str,
    consideration_case_id: str,
    *,
    point: bool = True,
) -> str:
    """Select a cover for the case's work, bound to another case's
    consideration, and point the work at it unless `point` is false."""
    consideration_id, _ = _consideration(repository, consideration_case_id)
    _, target = _consideration(repository, case_id)
    key = _hex(f"selection:{case_id}:{kind}")
    document = (
        json.dumps({"schema_version": COVER_SELECTION_AUTHORITY_SCHEMA})
        if kind == "owner"
        else json.dumps(
            {
                "decision_document": json.dumps(
                    {"schema_version": COVER_AUTOMATIC_DECISION_SCHEMA}
                )
            }
        )
    )
    decision = (
        f"human_decision_{key}" if kind == "owner" else f"automatic_decision_{key}"
    )
    target_key = (target["connection"], target["library"], target["item"])
    # The owner's selection names a decision this seed does not record, so
    # its foreign key is not enforced on these statements.
    connection = repository._connection
    connection.commit()
    connection.execute("PRAGMA foreign_keys=OFF")
    try:
        connection.execute(
            f"INSERT INTO {kind}_cover_selections(selection_id,connection_name,"
            "library_name,item_id,decision_id,consideration_id,"
            "supersedes_selection_id,occurred_at,document"
            + (
                ",cover_took_over) VALUES(?,?,?,?,?,?,NULL,1,?,0)"
                if kind == "owner"
                else ") VALUES(?,?,?,?,?,?,NULL,1,?)"
            ),
            (
                f"cover_selection_{key}",
                *target_key,
                decision,
                consideration_id,
                document,
            ),
        )
        if point:
            connection.execute(
                f"INSERT INTO {kind}_cover_pointers"
                "(connection_name,library_name,item_id,selection_id) VALUES(?,?,?,?)",
                (*target_key, f"cover_selection_{key}"),
            )
        connection.commit()
    finally:
        connection.execute("PRAGMA foreign_keys=ON")
    return f"cover_selection_{key}"


def _shadow_outcome(
    repository: SQLiteMetadataReportRepository,
    case_id: str,
    outcomes: tuple[tuple[str, str, str], ...],
) -> None:
    """Project shadow outcome facts: (destination, disposition, policy)."""
    report_id, proposal_set_id = repository._connection.execute(
        "SELECT report_id,proposal_set_id FROM review_cases WHERE review_case_id=?",
        (case_id,),
    ).fetchone()
    key = _hex(f"shadow:{case_id}")
    repository._connection.execute(
        "INSERT INTO shadow_decision_outcomes(outcome_set_id,review_case_id,"
        "report_id,proposal_set_id,resolved_policy_id,source_decision_set_id,"
        "evaluated_at,document) VALUES(?,?,?,?,?,'synthetic',1,?)",
        (
            f"shadow_outcome_set_{key}",
            case_id,
            report_id,
            proposal_set_id,
            f"resolved_policy_{key}",
            json.dumps(
                {
                    "schema_version": SHADOW_OUTCOME_SCHEMA,
                    "decision_policy_version": DECISION_POLICY_VERSION,
                    "decision_policy_sha256": DECISION_POLICY_SHA256,
                    "outcomes": [
                        {
                            "destination": destination,
                            "disposition": disposition,
                            "policy_destination": policy,
                            "policy_category": destination,
                        }
                        for destination, disposition, policy in outcomes
                    ],
                }
            ),
        ),
    )


def _outcome(read: Callable[[], object]) -> object:
    try:
        return read()
    except MetadataReportError as error:
        return ("refused", str(error))
