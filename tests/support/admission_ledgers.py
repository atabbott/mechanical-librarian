"""Small ledgers for the admission rule replay scripts, with sentinel texts."""

from __future__ import annotations

import io
import json
import sqlite3
from collections.abc import Mapping, Sequence
from itertools import count
from pathlib import Path
from typing import Literal, cast

import scripts.admission_rule_ledger as ledger
import scripts.admission_rule_series as series_replay

from mechanical_librarian.domain import shadow_decision, shadow_outcome
from mechanical_librarian.domain.metadata_report import TargetDestination

Profile = Literal["v26-like", "v57-like"]


REPOSITORY = Path(__file__).resolve().parents[2]


EBOOK_REVISION = "1" * 40


AUDIO_REVISION = "2" * 40


_SENTINEL = "ZQX-SENTINEL-"


class Sentinels:
    """Hands out unique sentinel strings for every free-text slot."""

    def __init__(self) -> None:
        self._counter = count(1)

    def __call__(self) -> str:
        return f"{_SENTINEL}{next(self._counter):04d}"


def _claim(
    text: Sentinels, kind: str, state: str = "valid", **extra: object
) -> dict[str, object]:
    return {
        "kind": kind,
        "state": state,
        "canonical": text(),
        "excerpt": text(),
        "reference": text(),
        "applicability": "unknown",
        "applicability_basis": "unlabelled",
        "basis": "package_metadata",
        "rear_provenance": None,
        **extra,
    }


class Fixture:
    """One synthetic report, case, shadow outcome set and cover consideration."""

    def __init__(self, text: Sentinels, profile: Profile) -> None:
        self.text = text
        self.profile = profile
        self.provider_names: list[str] = []
        self.report: dict[str, object] = {
            "schema_version": "metadata-report-v57"
            if profile == "v57-like"
            else "metadata-report-v26",
            "file": {"format": "epub", "path": text()},
            "target": {"title": text(), "authors": [text()]},
            "local": {
                "claims": [_claim(text, "title")],
                "reasons": [],
                "status": "complete",
            },
            "field_results": [{"kind": "title", "state": "valid", "value": text()}],
            "identifier_evidence": [],
            "providers": [],
            "covers": [{"kind": "epub", "state": "retrieved", "path": text()}],
        }
        if profile == "v57-like":
            self.report["file"] = {"format": "m4b", "path": text()}
            self.report["audio"] = {
                "chapters": [{"title": text()}],
                "chapters_truncated": False,
                "chapter_rows_omitted": 0,
                "discovery_titles": [text()],
            }
        self.results: list[dict[str, object]] = []
        self.shadow: list[dict[str, object]] = []
        self.consideration: dict[str, object] | None = None
        # The library item the case is for, and the target values a rescan
        # changes (#1748).
        self.item = (text(), text(), text())
        self.target_values = [text()]
        self.current = True
        self.decisions: list[tuple[int, str, str, object]] = []
        self.automatic: list[tuple[str, dict[str, object]]] = []

    def decide(
        self, ordinal: int, destination: str, outcome: str, value: object = None
    ) -> None:
        """Record an owner decision; ``value`` is the selected value document."""
        self.decisions.append((ordinal, destination, outcome, value))

    def provider(self, *, status: str = "candidates") -> int:
        name = self.text()
        self.provider_names.append(name)
        provider: dict[str, object] = {
            "provider": name,
            "status": status,
            "candidates": [],
            "lanes": [],
            "diagnostics": [],
            "request_accounting": {"undispatched_incomplete": 0},
            "edition_enrichment_overflow": None,
        }
        cast("list[object]", self.report["providers"]).append(provider)
        return len(self.provider_names) - 1

    def _providers(self) -> list[dict[str, object]]:
        return cast("list[dict[str, object]]", self.report["providers"])

    def record(
        self, provider: int, work: str, *, lane: str = "isbn"
    ) -> tuple[str, str]:
        """Add a provider record; return its identity and one claim reference."""
        identity, claim = self.text(), self.text()
        self._providers()[provider]["candidates"] = [
            *cast("list[object]", self._providers()[provider]["candidates"]),
            {
                "identity": identity,
                "work_identity": work,
                "claims": [{"reference": claim, "kind": "title", "value": self.text()}],
                "evidence": [],
            },
        ]
        lane_entry: dict[str, object] = {
            "kind": lane,
            "status": "candidates",
            "candidates": [
                {
                    "edition_identity": identity,
                    "work_identity": work,
                    "reference": self.text(),
                }
            ],
            "matched_family": None,
        }
        if self.profile == "v57-like":
            lane_entry["diagnostics"] = []
            lane_entry["dispatch"] = {
                "outcome": "admitted",
                "rungs": [],
                "near_miss_seconds": None,
            }
        self._providers()[provider]["lanes"] = [
            *cast("list[object]", self._providers()[provider]["lanes"]),
            lane_entry,
        ]
        return identity, claim

    def bind(self, provider: int, identity: str, work: str, relation: str) -> None:
        cast("list[object]", self.report["identifier_evidence"]).append(
            {
                "relation": relation,
                "basis": "provider_identifier_agreement",
                "candidate_identity": identity,
                "work_identity": work,
                "provider": self.provider_names[provider],
                "reference": self.text(),
                "related_references": [self.text()],
            }
        )

    def result(
        self,
        destination: str,
        outcome: str,
        reasons: Sequence[str],
        references: Sequence[str] = (),
    ) -> None:
        alternatives = (
            [
                {
                    "alternative_id": self.text(),
                    "value": self.text(),
                    "evidence_references": list(references),
                }
            ]
            if references
            else []
        )
        self.results.append(
            {
                "destination": destination,
                "outcome": outcome,
                "reasons": list(reasons),
                "alternatives": alternatives,
                "selected_alternative_id": None,
            }
        )

    def decide_automatically(
        self,
        destination: str,
        outcome: str,
        candidate: str | None = None,
        *,
        generation: int = 1,
    ) -> None:
        """Store an automatic decision whose free-text slots are sentinels."""
        self.automatic.append(
            (
                destination,
                {
                    "outcome": outcome,
                    "candidate_id": candidate,
                    "destination": destination,
                    "value": self.text(),
                    "rule_id": self.text(),
                    "policy_option": self.text(),
                    "target_fingerprint": self.text(),
                    "policy_generation": generation,
                },
            )
        )

    def abstain(
        self, destination: str, code: str, disposition: str = "abstention"
    ) -> None:
        self.shadow.append(
            {
                "destination": destination,
                "disposition": disposition,
                "reason_code": code,
                "candidate_id": self.text(),
            }
        )

    def cover_candidate(
        self,
        outcome: str,
        provider: int,
        work: str,
        identity: str | None,
        *,
        designation: str | None = None,
        reasons: tuple[str, ...] | None = None,
    ) -> str:
        """Add a cover candidate; return its report cover source id.

        ``identity`` None is a work-level cover.
        """
        artifact, reference, source = self.text(), self.text(), self.text()
        cast("list[object]", self.report["covers"]).append(
            {
                "source_id": source,
                "kind": "hardcover",
                "state": "retrieved",
                "artifact": {"artifact_id": artifact},
                "provenance": {
                    "provider": self.provider_names[provider],
                    "designation": designation
                    or ("work" if identity is None else "exact_edition"),
                    "work_identity": work,
                    "edition_identity": identity,
                    "context": self.text(),
                },
            }
        )
        if self.consideration is None:
            self.consideration = {
                "identity_document": json.dumps({"candidates": []}),
                "candidates": [],
                "omissions": [],
            }
        identity_document = json.loads(
            cast("str", self.consideration["identity_document"])
        )
        identity_document["candidates"].append(
            {
                "candidate_reference": reference,
                "outcome": outcome,
                "evidence_references": [self.text()],
                **({} if reasons is None else {"reasons": list(reasons)}),
            }
        )
        self.consideration["identity_document"] = json.dumps(identity_document)
        cast("list[object]", self.consideration["candidates"]).append(
            {"reference": reference, "artifact_id": artifact, "url": self.text()}
        )
        return source


def _database(
    path: Path,
    profile: Profile,
    fixtures: Sequence[Fixture],
    *,
    owner_tables: bool = False,
    floors: Mapping[int, int] | None = None,
    automatic: bool = True,
    generation: int | None = 1,
) -> Path:
    """Write the fixtures as cases ``case-{index}-...``, in index order.

    Owner decisions get a ``human_decisions`` table where any fixture decides
    or ``owner_tables`` asks; ``floors`` (fixture index -> decision floor)
    adds ``review_case_episodes``. ``automatic`` False omits the
    automatic-decision table, and ``generation`` None the policy state naming
    the active generation.
    """
    connection = sqlite3.connect(path)
    currentness = ",currentness_document TEXT" if profile == "v57-like" else ""
    connection.executescript(
        "CREATE TABLE current_review_packages (connection_name TEXT,library_name TEXT,"
        "item_id TEXT,proposal_set_id TEXT,report_id TEXT,review_case_id TEXT,"
        "checkpoint TEXT,outcome TEXT);"
        "CREATE TABLE review_cases (review_case_id TEXT PRIMARY KEY,proposal_set_id TEXT,"
        "report_id TEXT,document TEXT);"
        "CREATE TABLE metadata_reports (report_id TEXT PRIMARY KEY,document TEXT);"
        "CREATE TABLE shadow_decision_outcomes (outcome_set_id TEXT,review_case_id TEXT,"
        "report_id TEXT,proposal_set_id TEXT,resolved_policy_id TEXT,"
        "source_decision_set_id TEXT,evaluated_at INTEGER,document TEXT);"
        "CREATE TABLE cover_considerations (consideration_id TEXT,review_case_id TEXT,"
        "report_id TEXT,replay_digest TEXT,document_digest TEXT,supersedes_id TEXT,"
        f"occurred_at INTEGER{currentness},document TEXT);"
        "CREATE TABLE current_cover_considerations (review_case_id TEXT,consideration_id TEXT);"
        "CREATE TABLE catalogue_entries (title TEXT);"
    )
    if profile == "v57-like":
        connection.execute("CREATE TABLE review_attention_facts (review_case_id TEXT)")
    if owner_tables or any(fixture.decisions for fixture in fixtures):
        connection.execute(
            "CREATE TABLE human_decisions (ordinal INTEGER PRIMARY KEY,"
            "decision_id TEXT,review_case_id TEXT,destination TEXT,outcome TEXT,"
            "selected_value_document TEXT)"
        )
    if floors is not None:
        connection.execute(
            "CREATE TABLE review_case_episodes (review_case_id TEXT PRIMARY KEY,"
            "decision_floor INTEGER,event_floor INTEGER)"
        )
    if automatic:
        connection.execute(
            "CREATE TABLE automatic_decisions (decision_id TEXT,review_case_id TEXT,"
            "destination TEXT,document TEXT)"
        )
    if generation is not None:
        connection.execute(
            "CREATE TABLE metadata_policy_state (singleton INTEGER,generation INTEGER)"
        )
        connection.execute(
            "INSERT INTO metadata_policy_state VALUES (1,?)", (generation,)
        )
    for ordinal, fixture in enumerate(fixtures):
        text = fixture.text
        case, report_id = f"case-{ordinal}-{text()}", f"report-{text()}"
        connection.execute(
            "INSERT INTO metadata_reports VALUES (?,?)",
            (report_id, json.dumps(fixture.report)),
        )
        connection_name, library, item = fixture.item
        document = {
            "results": fixture.results,
            "target": {
                "connection": connection_name,
                "library": library,
                "item": item,
                "fields": [{"value": value} for value in fixture.target_values],
            },
        }
        connection.execute(
            "INSERT INTO review_cases VALUES (?,?,?,?)",
            (case, text(), report_id, json.dumps(document)),
        )
        if fixture.current:
            connection.execute(
                "INSERT INTO current_review_packages VALUES (?,?,?,?,?,?,?,?)",
                (text(), text(), text(), text(), report_id, case, text(), "review"),
            )
        for number, destination, outcome, value in fixture.decisions:
            connection.execute(
                "INSERT INTO human_decisions VALUES (?,?,?,?,?,?)",
                (number, text(), case, destination, outcome, json.dumps(value)),
            )
        if floors is not None and ordinal in floors:
            connection.execute(
                "INSERT INTO review_case_episodes VALUES (?,?,?)",
                (case, floors[ordinal], 0),
            )
        connection.execute(
            "INSERT INTO shadow_decision_outcomes VALUES (?,?,?,?,?,?,?,?)",
            (
                text(),
                case,
                report_id,
                text(),
                text(),
                text(),
                1,
                json.dumps({"outcomes": fixture.shadow}),
            ),
        )
        if fixture.consideration is not None:
            consideration = text()
            values: tuple[object, ...] = (
                consideration,
                case,
                report_id,
                text(),
                text(),
                None,
                1,
            )
            if profile == "v57-like":
                values += ("{}",)
            connection.execute(
                f"INSERT INTO cover_considerations VALUES ({','.join('?' * (len(values) + 1))})",
                (*values, json.dumps(fixture.consideration)),
            )
            connection.execute(
                "INSERT INTO current_cover_considerations VALUES (?,?)",
                (case, consideration),
            )
        connection.execute("INSERT INTO catalogue_entries VALUES (?)", (text(),))
        assert automatic or not fixture.automatic
        for destination, decision in fixture.automatic:
            connection.execute(
                "INSERT INTO automatic_decisions VALUES (?,?,?,?)",
                (text(), case, destination, json.dumps(decision)),
            )
    # A superseded case the replay must not read: it carries every signal.
    stale = Fixture(Sentinels(), profile)
    stale.result("isbn", "defer", ["identifier_applicability_unresolved"])
    connection.execute(
        "INSERT INTO review_cases VALUES (?,?,?,?)",
        ("stale-case", "x", "stale-report", json.dumps({"results": stale.results})),
    )
    connection.execute(
        "INSERT INTO metadata_reports VALUES (?,?)",
        ("stale-report", json.dumps(stale.report)),
    )
    connection.commit()
    connection.close()
    return path


def _always(_commit: str, _revision: str) -> bool:
    return True


def _no_attention(_root: Path, _database: Path) -> ledger.AttentionProbe:
    return ledger.AttentionProbe((), 0, 0)


def _series_probe(
    w9: Mapping[int, bool] | None = None,
    a8: Sequence[int] = (),
    a9: Sequence[int] = (),
    **counts: int,
) -> series_replay.SeriesProbe:
    return series_replay.SeriesProbe(
        {key: counts.get(key, 0) for key in series_replay.COUNTS},
        dict(w9 or {}),
        frozenset(a8),
        frozenset(a9),
    )


def _no_series(_root: Path, _database: Path, _cases: str) -> series_replay.SeriesProbe:
    return _series_probe()


def _run(
    arguments: Sequence[str],
    *,
    ancestry: ledger.Ancestry = _always,
    attention: ledger.AttentionReader = _no_attention,
    series: series_replay.SeriesReader = _no_series,
) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    code = ledger.main(
        list(arguments),
        stdout=stdout,
        stderr=stderr,
        ancestry=ancestry,
        attention=attention,
        series_replay=series,
    )
    return code, stdout.getvalue(), stderr.getvalue()


def _arguments(
    snapshots: Sequence[tuple[str, Path, str]], root: Path, *extra: str
) -> list[str]:
    arguments: list[str] = []
    for label, database, revision in snapshots:
        arguments += [
            "--snapshot",
            label,
            str(database),
            revision,
            "--source-root",
            label,
            str(root),
        ]
    return [*arguments, *extra]


def _strings(value: object, keys: list[str], values: list[str]) -> None:
    if isinstance(value, dict):
        for key, item in cast("dict[str, object]", value).items():
            keys.append(key)
            _strings(item, keys, values)
    elif isinstance(value, list):
        for item in cast("list[object]", value):
            _strings(item, keys, values)
    elif isinstance(value, str):
        values.append(value)


def _test_vocabulary(labels: Sequence[str]) -> set[str]:
    vocabulary = {value.value for value in TargetDestination}
    vocabulary |= set(shadow_outcome._REASON_CODES) | set(shadow_decision._REASON_CODES)
    vocabulary |= {"audiobook", "ebook", "other_reason", "automatic_safety_suspended"}
    vocabulary |= {"measurable", "gate_postdates_source", "block_not_retained"}
    vocabulary |= {"cause_not_separable", "informational"}
    vocabulary |= {
        gate.unranked_note
        for gate in ledger.CATALOGUE
        if gate.unranked_note is not None
    }
    vocabulary |= {"alternative", "cover_candidates", "not_identity", "not_retained"}
    vocabulary |= {ledger.LEDGER_SCHEMA, *labels}
    for gate in ledger.CATALOGUE:
        vocabulary |= {
            gate.gate_id,
            gate.family,
            gate.gate,
            gate.location,
            gate.origin,
            gate.corpus,
            gate.introduced_in,
            gate.destinations,
            gate.loosened,
            gate.disposition,
        }
    return vocabulary
