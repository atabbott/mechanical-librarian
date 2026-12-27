"""Cases admitted under the replayed rule, and the replay that reads them."""

from __future__ import annotations

import dataclasses
import io
import json
import sqlite3
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import scripts.admission_rule_a6 as a6
import scripts.admission_rule_ledger as ledger

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.domain import shadow_decision
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.admission_ledgers import (
    EBOOK_REVISION,
    Fixture,
    Sentinels,
    _arguments,
    _database,
    _no_series,
)
from tests.support.proposal_evidence import (
    bibliographic_report as _bibliographic_report,
)
from tests.support.proposal_evidence import consensus_provider_title

V22 = "deterministic-shadow-decision-policy-v22"


SCALAR = ("authors", "language", "narrators", "publishedDate", "publisher", "title")


def _candidate(text: Sentinels, **overrides: object) -> a6.Candidate:
    """A candidate that passes every v22 check for an edition destination."""
    base = a6.Candidate(
        candidate_id=text(),
        value={"kind": "text", "value": text()},
        scope="edition",
        date_event=None,
        date_precision=None,
        assessment="replaces_target",
        evidence_references=(text(),),
        evidence_scope="edition",
        binding="established",
        recording=False,
        narrator_agreement=False,
        independent_title=False,
        publication_event=None,
        publication_consistency=None,
        has_publication=False,
        local=1,
        correlations=1,
        preservation=0,
        action=True,
        citations_present=True,
        citations_known=True,
        combinations_known=True,
        eligible=True,
    )
    return dataclasses.replace(base, **overrides)  # type: ignore[arg-type]


def _work(text: Sentinels, **overrides: object) -> a6.Candidate:
    work: dict[str, object] = {
        "scope": "work",
        "evidence_scope": "work",
        "binding": "associated_work_only",
    }
    return _candidate(text, **{**work, **overrides})


def _proposal(
    text: Sentinels,
    destination: str,
    candidates: Sequence[a6.Candidate],
    *,
    reason: str | None = "insufficient_support",
    **overrides: object,
) -> a6.Proposal:
    base = a6.Proposal(
        destination=destination,
        outcome="propose_change",
        reasons=("unique_typed_candidate",),
        current={"kind": "text", "value": text()},
        sufficiency="candidate",
        preservation=0,
        report_only=destination in shadow_decision._REPORT_ONLY_SOURCE_DESTINATIONS,
        consensus_title=False,
        tidy_title=False,
        evidence_led=False,
        reason=reason,
        candidates=tuple(candidates),
    )
    return dataclasses.replace(base, **overrides)  # type: ignore[arg-type]


def _breakdown_fixture(text: Sentinels) -> tuple[Fixture, dict[str, str]]:
    fixture = Fixture(text, "v26-like")
    provider = fixture.provider()
    work = text()
    accepted, claim = fixture.record(provider, work)
    fixture.bind(provider, accepted, work, "accepted")
    # Proposable, automatic, abstained: the abstention's own cost.
    fixture.result("title", "propose_change", ["unique_typed_candidate"], [claim])
    fixture.shadow.append(
        {
            "destination": "title",
            "disposition": "abstention",
            "reason_code": "insufficient_support",
            "policy_destination": "automatic",
            "candidate_id": text(),
        }
    )
    # Proposable but owner-reserved by policy: not A6's cost.
    fixture.result("publisher", "propose_change", ["unique_typed_candidate"], [claim])
    fixture.shadow.append(
        {
            "destination": "publisher",
            "disposition": "abstention",
            "reason_code": "insufficient_support",
            "policy_destination": "manual",
            "candidate_id": text(),
        }
    )
    # Blocked without an alternative: the blocked population, class "none".
    fixture.result("language", "defer", ["no_supported_evidence"])
    fixture.abstain("language", "no_eligible_action")
    # The echo is reported, never a population.
    fixture.result("authors", "defer", ["no_positive_preservation_evidence"])
    fixture.abstain("authors", "evidence_sufficiency_manual")
    title = fixture.results[0]
    alternative = ledger._dicts(title["alternatives"])[0]
    # The owner accepted the value the title relaxation admits: one label.
    fixture.decide(1, "title", "accept", alternative["value"])
    return fixture, {
        "alternative": cast("str", alternative["alternative_id"]),
        "claim": claim,
    }


def _replay(text: Sentinels, database: Path, identities: dict[str, str]) -> a6.A6Reader:
    connection = ledger._open_snapshot(database)
    case_id = cast(
        "str",
        connection.execute("SELECT review_case_id FROM review_cases").fetchone()[0],
    )
    connection.close()
    title = _proposal(
        text,
        "title",
        [
            _work(
                text,
                candidate_id=identities["alternative"],
                evidence_references=(identities["claim"],),
                local=0,
                correlations=2,
                eligible=False,
            )
        ],
    )
    language = _proposal(
        text, "language", [], reason="no_eligible_action", outcome="defer"
    )

    def reader(_root: Path, _database: Path) -> a6.A6Probe:
        return a6.A6Probe(V22, frozenset(SCALAR), True, {case_id: (title, language)}, 0)

    return reader


def _breakdown_run(tmp_path: Path, *extra: str) -> tuple[int, str, str]:
    text = Sentinels()
    fixture, identities = _breakdown_fixture(text)
    database = _database(tmp_path / "a6.sqlite3", "v26-like", [fixture])
    stdout, stderr = io.StringIO(), io.StringIO()
    code = ledger.main(
        [
            *_arguments([("snap-a", database, EBOOK_REVISION)], tmp_path),
            "--a6-abstention",
            *extra,
        ],
        stdout=stdout,
        stderr=stderr,
        ancestry=lambda _commit, _revision: True,
        attention=lambda _root, _db: ledger.AttentionProbe((), 0, 0, SCALAR, True),
        series_replay=_no_series,
        decision_replay=_replay(text, database, identities),
    )
    return code, stdout.getvalue(), stderr.getvalue()


def admitting_fixture(text: Sentinels, *, alternatives: int = 1) -> Fixture:
    """A proposable title that ``replay_all`` makes the title relaxation admit.

    The admitted candidate is the first alternative; any further alternative
    is another value the owner could choose.
    """
    fixture = Fixture(text, "v26-like")
    provider = fixture.provider()
    work = text()
    accepted, claim = fixture.record(provider, work)
    fixture.bind(provider, accepted, work, "accepted")
    fixture.result("title", "propose_change", ["unique_typed_candidate"], [claim])
    title = fixture.results[0]
    title["alternatives"] = [
        *ledger._dicts(title["alternatives"]),
        *(
            {"alternative_id": text(), "value": text(), "evidence_references": []}
            for _ in range(alternatives - 1)
        ),
    ]
    fixture.shadow.append(
        {
            "destination": "title",
            "disposition": "abstention",
            "reason_code": "insufficient_support",
            "policy_destination": "automatic",
            "candidate_id": text(),
        }
    )
    return fixture


def title_value(fixture: Fixture, index: int = 0) -> object:
    """The value of the fixture's title alternative; the first is admitted."""
    return ledger._dicts(fixture.results[0]["alternatives"])[index]["value"]


def replay_all(
    database: Path,
    *,
    version: str = V22,
    failed: int = 0,
    skip: Sequence[str] = ("stale-case",),
) -> a6.A6Reader:
    """A replay that admits each case's first title alternative by relaxation."""
    connection = sqlite3.connect(database)
    rows = connection.execute("SELECT review_case_id,document FROM review_cases")
    cases: dict[str, tuple[a6.Proposal, ...]] = {}
    text = Sentinels()
    for case_id, document in rows.fetchall():
        results = json.loads(document)["results"]
        titles = [item for item in results if item["destination"] == "title"]
        if case_id in skip or not titles:
            continue
        alternative = titles[0]["alternatives"][0]
        candidate = _work(
            text,
            candidate_id=alternative["alternative_id"],
            evidence_references=tuple(alternative["evidence_references"]),
            local=0,
            correlations=2,
            eligible=False,
        )
        cases[case_id] = (_proposal(text, "title", [candidate]),)
    connection.close()

    def reader(_root: Path, _database: Path) -> a6.A6Probe:
        return a6.A6Probe(version, frozenset(SCALAR), True, cases, failed)

    return reader


def _title_report(*authorities: str) -> MetadataReport:
    """No current title, and providers agreeing on one: the title relaxation
    admits it under main's checks (no local match, two correlations)."""
    return _bibliographic_report(
        current_title=None,
        providers=tuple(
            consensus_provider_title(name, "Vexmorin Ledger", authority=name)
            for name in authorities
        ),
    )


def _publish_case(
    repository: SQLiteMetadataReportRepository,
    report: MetadataReport,
    replacing: MetadataReport | None = None,
) -> str:
    repository.publish(
        report, lambda: True, None if replacing is None else replacing.report_id
    )
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    case_id = cast(
        "str", json.loads(repository.admit_review_case(proposal))["review_case_id"]
    )
    repository.persist_shadow_outcome(case_id, 4)
    return case_id


def decide_title(
    repository: SQLiteMetadataReportRepository, case_id: str, outcome: str, key: str
) -> None:
    """Record the owner's decision on the title, accepting its one value."""
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(item for item in case.proposals if item["destination"] == "title")
    alternatives = cast(
        "list[dict[str, object]]",
        cast("dict[str, object]", proposal["result"])["alternatives"],
    )
    repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="title",
            actor="owner",
            outcome=outcome,
            selected_value=cast("dict[str, object]", alternatives[0]["value"])
            if outcome == "accept"
            else None,
            idempotency_key=f"owner-labels-{key}",
            occurred_at=1_000,
        )
    )


def product_store(
    database: Path, *, decide: str | None = None, rescan: bool = False
) -> list[str]:
    """One product-built ebook whose title a relaxation admits; its case ids."""
    repository = open_repository(database)
    first = _title_report("hardcover", "open_library")
    cases = [_publish_case(repository, first)]
    if decide is not None:
        decide_title(repository, cases[0], decide, decide)
    if rescan:
        later = _title_report("hardcover", "open_library", "google_books")
        cases.append(_publish_case(repository, later, first))
    repository.close()
    return cases
