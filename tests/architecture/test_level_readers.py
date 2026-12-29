"""Who reads the refused WORK answers and the level storage (#1355, S10, S11).

`ProviderObservation.identity_refused_candidates` holds products set admission
refused. They are never live evidence: only the level seam and the level
derivation read them, through its set rule, and their producers carry them.
Every function that reads the attribute, or the serialized key, is listed with
its role, so a new reader fails here and is reviewed against S11 before it
lands. The report module itself, which validates, serializes and bounds them,
and the provider adapters, which only copy their lanes' records into the lane
result, are allowed whole. The review API and the write plan read them only to
name the evidence of a choice the owner made from a level offer, and the
description copy lookup reads only the formatted copy of claims an
alternative already cites, never to make an offer (#1995). The genre list
reads only their genre names, to know which works a change touches (#1347).

The level storage tables are read and written only by the level
reconciliation module, and created only by the schema (S10, amendment 2).
The gate's SQL fragments read only their reconciled-level columns (P4), and
the schema's field facts read the current offer (amendment 14). Automatic
decisions, consent and field-effect planning never name them.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).parents[2]
_ATTRIBUTE = "identity_refused_candidates"
_WHOLE_MODULES = (
    "src/mechanical_librarian/domain/metadata_report.py",
    "src/mechanical_librarian/adapters/providers/",
)
_READERS: dict[str, str] = {
    # The level seam (S5, S6): the set, rule 3 and the level-only identifier
    # classification of a retained record.
    "domain/proposal_set.py::_level_bound_identifiers": "level_seam",
    "domain/proposal_set.py::_level_candidate_sets": "level_seam",
    "domain/proposal_set.py::provider_candidate_level_admission": "level_seam",
    # S10's level derivation: the level's admissions over one report, and the
    # level packet's index of them (R2: never on the live path).
    "domain/proposal_set.py::level_evidence": "level_derivation",
    "domain/shadow_review.py::_packet_report_data": "level_derivation",
    # Producers: a lane result's own validation, a lane's ladder union and
    # the observation's aggregation.
    "application/metadata_report.py::ProviderLaneResult.__post_init__": "producer",
    "application/metadata_report.py::QualifiedLaneObservation."
    "identity_refused_candidates": "producer",
    "application/metadata_report.py::_rung_union": "producer",
    "application/metadata_report.py::_aggregate_identity_refused": "producer",
    # The review API cites a refused product's evidence when a level choice
    # names it (S10 "Readers", amendment 2): evidence only, never an offer.
    "application/review_web.py::_evidence_by_reference": "review_api_evidence",
    # The write plan names the provider whose refused product a level choice
    # cites (#1336): the provider's name only, never the record or an offer.
    "adapters/persistence/field_effect_activity.py::"
    "SQLiteFieldEffectActivityRepository._plan_source_labels": "write_plan_source_name",
    # A description alternative a level choice offers cites a refused
    # product's claim; its formatted copy is read from the claims the
    # alternative already cites, never to make an offer (#1995, S8).
    "domain/description_formatting.py::alternative_formatted": (
        "cited_description_copy"
    ),
    # A set names how the library's genre list reads every genre name its
    # report holds, a refused product's included, so two readings never share
    # a set or its level offers (#1347): a digest only, never an offer.
    "domain/proposal_set.py::_genre_reading": "genre_reading",
    # A retry successor keeps each carried lane's own records (AC6); since
    # #1477 it and preparation's link phase merge lanes through one producer.
    "application/metadata_report.py::persisted_lane_result": "producer",
    # The offline ledger replay counts them per level through the seam and
    # prints aggregates only; it is not installed (amendment 13).
    "scripts/admission_rule_levels.py::_count_records": "offline_ledger",
    "scripts/admission_rule_levels.py::replay_report": "offline_ledger",
    # The offline partial-author replay (#1355) asks the seam for each
    # record's verdict; counts go to stdout, names only to an owner-chosen
    # private file. It is not installed.
    "scripts/partial_author_replay.py::_records": "offline_replay",
    # The offline match-dropout measurement (#1353) asks only whether a record
    # an earlier report matched is still listed, refused or not; it prints
    # aggregates only and is not installed.
    "scripts/match_dropout_measurement.py::_listed": "offline_measurement",
    # The owner-run genre check names the source of each genre the list would
    # write, a level's fill included (#1347): the claims the elected value
    # already cites, on a private sheet, never an offer. It is not installed.
    "scripts/genre_list_sample.py::_source_names": "cited_source_name",
}


def _readers(path: Path) -> set[str]:
    found: set[str] = set()

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                visit(child, (*scope, child.name))
            elif isinstance(child, ast.ClassDef):
                visit(child, (*scope, child.name))
            else:
                if (
                    isinstance(child, ast.Attribute)
                    and child.attr == _ATTRIBUTE
                    and isinstance(child.ctx, ast.Load)
                ) or (
                    isinstance(child, ast.Subscript)
                    and isinstance(child.slice, ast.Constant)
                    and child.slice.value == _ATTRIBUTE
                    and isinstance(child.ctx, ast.Load)
                ):
                    found.add(".".join(scope))
                visit(child, scope)

    visit(ast.parse(path.read_text(encoding="utf-8")), ())
    return found


def test_only_the_level_seam_reads_identity_refused_candidates() -> None:
    found: dict[str, str] = {}
    for path in sorted(
        (*(ROOT / "src").rglob("*.py"), *(ROOT / "scripts").rglob("*.py"))
    ):
        relative = path.relative_to(ROOT).as_posix()
        if relative.startswith(_WHOLE_MODULES):
            continue
        short = relative.removeprefix("src/mechanical_librarian/")
        for function in _readers(path):
            found[f"{short}::{function}"] = _READERS.get(
                f"{short}::{function}", "unreviewed"
            )
    assert found == _READERS


# The modules that may name a level storage table at all (S10, amendment 2).
_LEVEL_TABLES = (
    "level_proposal_sets",
    "level_decision_notes",
    "review_case_level_offers",
    "review_case_level_reconciliation",
)
_LEVEL_TABLE_MODULES = {
    # The tables' DDL, and the field facts' SQL, which reads each field's
    # current offer as `compose_offer` does (amendments 14 and 24; held equal
    # by `test_sql_and_python_read_the_same_current_offer`).
    "adapters/persistence/schema.py": "ddl_and_offer_facts",
    "adapters/persistence/level_reconciliation.py": "level_reconciliation",
    # The gate's fragments: the reconciled-level columns only, never an offer.
    "adapters/persistence/level_sql.py": "gate",
}


def test_only_the_level_reconciliation_reads_the_level_tables() -> None:
    found: dict[str, str] = {}
    for path in sorted(
        (*(ROOT / "src").rglob("*.py"), *(ROOT / "scripts").rglob("*.py"))
    ):
        short = (
            path.relative_to(ROOT).as_posix().removeprefix("src/mechanical_librarian/")
        )
        if any(
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and any(table in node.value for table in _LEVEL_TABLES)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        ):
            found[short] = _LEVEL_TABLE_MODULES.get(short, "unreviewed")
    assert found == _LEVEL_TABLE_MODULES


# Who reads a case's stored level offers and composes them (S10 "Offer
# binding" and "Readers", amendment 2). Retained validation and the executor's
# authority check read every stored level through one helper; the review API
# reads the current offer through the decision store; composition is the
# review case's, used by the validator and the review API's read.
_OFFER_HELPERS = frozenset(
    {"stored_level_offers", "stored_level_offer_documents", "current_level_offer"}
)
_OFFER_READERS = {
    # Retained-decision readers, the command's current offer and the review
    # API's current-offer read (`review_case_level_offer`).
    "adapters/persistence/decisions.py": "retained_validation_and_command",
    # Browse and attention projections, their cache key and the detail
    # snapshot's current offer.
    "adapters/persistence/review_projections.py": "review_projections",
    # The executor's authority check (`_authority_source`).
    "adapters/persistence/field_effect_activity.py": "executor_authority",
    # The question check's offer part of the new case's question (ADR-0108,
    # step 3), read only once the case's level is reconciled.
    "adapters/persistence/question_check_runner.py": "question_check",
    # The cover check's current offer, which the carried cover binds, read
    # only once the case's level is reconciled (#2154).
    "adapters/persistence/cover_question_check.py": "cover_question_check",
}
_OFFER_COMPOSERS = {
    "domain/review_case.py": "composition",
    "domain/human_decision.py": "validator",
    "application/review_web.py": "review_api",
}


def _names(path: Path, wanted: frozenset[str]) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id in wanted)
        or (isinstance(node, ast.Attribute) and node.attr in wanted)
        or (
            isinstance(node, ast.alias)
            and (node.asname or node.name).split(".")[-1] in wanted
        )
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
    )


def test_only_amendment_two_reads_the_stored_level_offers() -> None:
    readers: dict[str, str] = {}
    composers: dict[str, str] = {}
    for path in sorted(
        (*(ROOT / "src").rglob("*.py"), *(ROOT / "scripts").rglob("*.py"))
    ):
        short = (
            path.relative_to(ROOT).as_posix().removeprefix("src/mechanical_librarian/")
        )
        if short == "adapters/persistence/level_reconciliation.py":
            continue
        if _names(path, _OFFER_HELPERS):
            readers[short] = _OFFER_READERS.get(short, "unreviewed")
        if _names(path, frozenset({"compose_offer"})):
            composers[short] = _OFFER_COMPOSERS.get(short, "unreviewed")
    assert readers == _OFFER_READERS
    assert composers == _OFFER_COMPOSERS
