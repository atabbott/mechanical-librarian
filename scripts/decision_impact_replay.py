"""Replay a library's stored reports under several builds, and say which
decisions change and why (#1418).

A workbench instrument, not part of the installed product. It answers what an
upgrade would decide differently before the upgrade is made: ``run`` takes a
copy of an application database and two or more commits, oldest first, and
compares what each build decides for every current work.

Two builds cannot be imported in one process, and the earlier one's decisions
must be its own, never re-implemented here. So ``run`` extracts each commit's
``src`` with ``git archive`` and starts one ``emit`` process per build, all at
once. Each works on its own temporary copy, which it deletes:

1. the build's own ``regenerate-derived`` transaction rebuilds the copy, so
   the owner's answers, pins, policy and pauses are carried as an upgrade
   carries them. Only the binding to a live volume is left out, which needs
   Linux; the copy is this process's alone;
2. each current work's stored report is published, evaluated under the
   library's active policy, admitted, reconciled to Book matching's level and
   projected through the repository, in the order preparation takes. No
   source is asked and nothing is read from Audiobookshelf;
3. each field's state is read back: ``asks`` (in Attention), ``owner`` (the
   owner answered it), ``fills`` or ``replaces`` (Automatic writes it),
   ``keeps`` (Automatic keeps the current value), ``none``, or
   ``unreadable`` (Audiobookshelf's value could not be read and nothing is
   decided), with the decision's reason, the proposal's reasons and the
   value Automatic writes.

Covers are apart. A republished work has no cover comparison, because
comparing needs the pictures, so covers are in neither the fields nor the
Attention counts. The measured cover stage runs again over each comparison the
copy stores: its outcome and reason, the covers it leaves out, the ones that
only a title and author match offers, and same-art groups (#1355, #1362,
#1363). EPUB covers recovered from a malformed declaration, and each refusal,
are counted from the stored reports, as the reading build left them (#1357).
A rule that reads the file or asks a source again cannot show here. A cover
is ``automatic`` when the build may fill it without asking where Policy sets
Cover to Automatic: the stage fills an empty cover, on an ebook or on an
accepted recording whose fill the qualification record names (#2992).

``--option FIELD=OPTION`` decides every work as if the owner had picked that
Policy option and set the field to Automatic, in every build. A build that does
not qualify the option asks instead, as its Policy page would. The owner's own
policy is not changed. Use it to see a rule that an option they have not chosen
would switch on.

``fidelity`` says how far to trust the replay. Where the copy was written by a
build of the same derived version, it counts the fields whose stored state is
the replay's state. Differences are what the stored state holds beside the
reports, such as a description adviser's decision.

The output folder is new and owner-only. ``decision-impact.json`` and
``decision-impact.md`` hold counts only: every string is a key written here, a
medium, a field, a state, a reason code of one of the builds, or a commit;
anything else raises before either is written. Everything under ``private/``
holds titles and values: one emission per build, and ``changed.json``, every
changed field with both states. ``--ledger`` also runs
``admission_rule_ledger.py`` in its four forms over what the last build
prepared (#1350, #1745, #1746, #1355); that needs the full git history.

Usage:
    uv run python scripts/decision_impact_replay.py run \\
        --database /copy/application.sqlite3 --output /results \\
        --build BEFORE [--build BETWEEN ...] --build AFTER [--ledger]

A change that appears between two builds comes from what landed between them,
so name each merge commit to tell the rules apart. Every build must read the
copy's report schema, or its works are only counted, and be able to migrate its
ledger. Exit status 2 means nothing was compared or, with the reports already
written, that an admission ledger failed; the message says which.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final, TextIO, cast
from urllib.parse import quote

import mechanical_librarian
from mechanical_librarian.adapters.persistence import regeneration, schema
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    _automatic_decision_value,
)
from mechanical_librarian.adapters.persistence.genre_lists import proposal_genre_list
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application import cover_policy
from mechanical_librarian.application.cover_consideration import (
    SCHEMA_VERSION as CONSIDERATION_SCHEMA,
)
from mechanical_librarian.application.proposal_sets import CreateProposalSet
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.audiobook_decision_qualification import (
    F46_COVER_FILL_IDENTITY,
    F46_PASSING_AUTOMATIC_OPTIONS,
)
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.cover_evidence import (
    EpubCoverFallback,
    EpubCoverRecoveryRefusal,
)
from mechanical_librarian.domain.cover_qualification_policy import (
    cover_aware_qualified_policy_options,
)
from mechanical_librarian.domain.cover_rules import (
    STAGE_REASONS,
    CoverExclusion,
    CoverOutcome,
)
from mechanical_librarian.domain.kindle_inspection import automatic_excluded_format
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    AUDIO_FILE_FORMATS,
    REPORT_SCHEMA,
    MetadataReport,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import (
    _OUTCOME_REASON_SETS,
    MEDIA_KINDS,
    ProposalSet,
    audiobook_review_scope,
    canonical_target_fields,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_outcome import _REASON_CODES, ShadowOutcomeSet
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

SCHEMA: Final = "decision-impact-replay-v1"
EMISSION_SCHEMA: Final = SCHEMA + "-emission"
ROOT: Final = Path(__file__).resolve().parents[1]
FIELDS: Final = tuple(
    value.value for value in TargetDestination if value is not TargetDestination.COVER
)
WRITES: Final = ("fills", "replaces")
STATES: Final = ("asks", "owner", *WRITES, "keeps", "none", "unreadable")
NOT_REPLAYED: Final = ("schema_unsupported", "replay_failed")
COVERS_NOT_REPLAYED: Final = (
    "comparison_unsupported",
    "comparison_without_pictures",
    "replay_failed",
)
_COVER_COUNTS: Final = ("automatic", "title_and_author_only", "same_art")
_NO_REASON: Final = "no_reason"
_UNLISTED: Final = "unlisted_reason"
_ANOTHER_VALUE: Final = "another_value"
_COMMIT: Final = re.compile(r"[0-9a-f]{40}")
_REPORT_SCHEMA: Final = re.compile(r"metadata-report-v[0-9]{1,6}")
_AT: Final = 1
_KEYS: Final = frozenset(
    {
        "schema",
        "report_schema",
        "builds",
        "commit",
        "commit_before",
        "commit_after",
        "derived_version",
        "ledger_format_version",
        "works",
        "read",
        "replayed",
        "not_replayed",
        "not_prepared",
        "fidelity",
        "same",
        "differs",
        "attention",
        "before",
        "after",
        "fields",
        "by_field",
        "by_medium",
        "entered",
        "left",
        "changed_fields",
        "changed_works",
        "not_compared",
        "changes",
        "medium",
        "field",
        "from",
        "to",
        "from_reasons",
        "to_reasons",
        "count",
        "states",
        "covers",
        "outcomes",
        "outcome",
        "reason",
        "excluded",
        "covers_not_replayed",
        "epub_cover_recovery",
        "recovered",
        "refused",
        "owner_answers",
        "asked_again",
        "steps",
        "total",
        *_COVER_COUNTS,
    }
)
_COMMIT_KEYS: Final = frozenset({"commit", "commit_before", "commit_after"})
# Every current work but those of one package outcome. A replayed work without
# a case stays ``report_only``, where preparation records ``evidence_only``, so
# only the copy given is read without that outcome.
_WORKS_SQL: Final = (
    "SELECT c.connection_name,c.library_name,c.item_id,c.review_case_id,"
    "COALESCE(cr.document,r.document) FROM current_review_packages c "
    "JOIN metadata_reports r ON r.report_id=c.report_id "
    "LEFT JOIN review_cases rc ON rc.review_case_id=c.review_case_id "
    "LEFT JOIN metadata_reports cr ON cr.report_id=rc.report_id "
    "WHERE c.outcome<>?1 ORDER BY c.package_position"
)
# Current readings whose preparation did not finish. A book that left the
# library keeps its reading, but neither its package nor its work.
_WAITING_SQL: Final = (
    "SELECT count(*) FROM current_metadata_report_lineages reading "
    "WHERE NOT EXISTS (SELECT 1 FROM current_review_packages c "
    "WHERE c.report_id=reading.report_id AND c.outcome<>'report_only') "
    "AND (EXISTS (SELECT 1 FROM current_review_packages c "
    "WHERE c.report_id=reading.report_id) "
    "OR EXISTS (SELECT 1 FROM review_preparation_work w "
    "WHERE (w.connection_name,w.library_name,w.item_id)="
    "(reading.connection_name,reading.library_name,reading.item_id)))"
)
_ATTENTION_SQL: Final = (
    "SELECT connection_name,library_name,item_id,destination "
    "FROM review_attention_facts WHERE destination<>'cover'"
)
_OWNER_SQL: Final = (
    "SELECT connection_name,library_name,item_id,destination "
    "FROM owner_field_answers WHERE destination<>'cover'"
)
_CASE_SQL: Final = (
    "SELECT rc.document,ps.document FROM review_cases rc JOIN proposal_sets ps "
    "ON ps.proposal_set_id=rc.proposal_set_id WHERE rc.review_case_id=?"
)
_GENERATION_SQL: Final = "(SELECT generation FROM metadata_policy_state)"
_DECISIONS_SQL: Final = (
    "SELECT document FROM automatic_decisions WHERE review_case_id=? "
    "AND policy_generation=" + _GENERATION_SQL
)
# The active generation's outcome sets, the latest last.
_OUTCOMES_SQL: Final = (
    "SELECT document FROM shadow_decision_outcomes WHERE review_case_id=? "
    "AND json_extract(document,'$.policy_generation')="
    + _GENERATION_SQL
    + " ORDER BY evaluated_at,rowid"
)
_CONSIDERATIONS_SQL: Final = (
    "SELECT r.connection_name,r.library_name,r.item_id,cc.document,r.document "
    "FROM current_review_packages c "
    "JOIN current_cover_considerations current ON current.review_case_id=c.review_case_id "
    "JOIN cover_considerations cc ON cc.consideration_id=current.consideration_id "
    "JOIN metadata_reports r ON r.report_id=cc.report_id ORDER BY c.package_position"
)

Json = dict[str, Any]


class Refusal(Exception):
    """A fixed refusal; the message never carries a path or a value."""


# ------------------------------------------------------------------ emit


class _CopyBinding:
    """What a regeneration asks of its binding, for a copy no server holds."""

    def __init__(self, path: Path) -> None:
        self.parent_descriptor = os.open(path.parent, os.O_RDONLY)
        self.descriptor = os.open(path, os.O_RDONLY)
        self.keep_journal = False

    def require_current(self) -> None:
        """The copy is this process's alone, so it is always current."""

    def close(self) -> None:
        os.close(self.descriptor)
        os.close(self.parent_descriptor)


def read_only(path: Path) -> sqlite3.Connection:
    """The copy given, opened so that nothing can write it, or a refusal."""
    if not path.is_file():
        raise Refusal("database not found")
    wal = path.with_name(path.name + "-wal")
    if wal.exists() and wal.stat().st_size:
        raise Refusal("the copy has changes still in its -wal file")
    try:
        connection = sqlite3.connect(
            f"file:{quote(str(path.absolute()), safe='/')}?mode=ro", uri=True
        )
        connection.execute("PRAGMA query_only=ON")
        names = {
            name for (name,) in connection.execute("SELECT name FROM sqlite_master")
        }
    except sqlite3.Error:
        raise Refusal("database unreadable") from None
    if not {"ledger_meta", "current_review_packages", "metadata_reports"} <= names:
        connection.close()
        raise Refusal("not an application database this replay reads")
    return connection


def rebuild(path: Path) -> None:
    """The build's own derived rebuild, run on a private copy."""
    connection = sqlite3.connect(path, isolation_level=None)
    session = regeneration.SQLiteRegenerationSession(
        connection,
        cast("Any", _CopyBinding(path)),
        lambda: _AT,
        _AT,
        None,
        b"",
    )
    try:
        regeneration._prepare(connection)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=OFF")
        # The retained copy a run needs is the file this copy was made from.
        session._backup_sha256 = "0" * 64
        session.regenerate(retire_pending=True, inspection=session.inspect(None))
    finally:
        session.close()


def choose_options(
    repository: SQLiteMetadataReportRepository,
    options: Mapping[str, str],
    libraries: Collection[str],
) -> None:
    """Make the copy's active policy use these options, each on Automatic where
    this build qualifies it and on Ask me where it does not."""
    ((active, generation, document),) = repository._connection.execute(
        "SELECT s.active_policy_id,s.generation,d.document FROM metadata_policy_state s "
        "JOIN metadata_policy_drafts d ON d.policy_id=s.active_policy_id"
    ).fetchall()
    profile = json.loads(document)
    qualified = cover_aware_qualified_policy_options()
    for field, option in options.items():
        profile["options"][field] = option
        profile["destinations"][field] = (
            "automatic" if f"{field}:{option}" in qualified else "ask"
        )
    try:
        chosen = MetadataPolicyProfile.from_data(profile)
    except ValueError:
        raise Refusal("an option is not one this build has") from None
    if chosen.policy_id == active:
        return
    resolved = [
        (library, resolve_policy(chosen, library)) for library in sorted(libraries)
    ]
    repository.activate_metadata_policy(
        repository.create_metadata_policy_draft(chosen.canonical_json),
        active,
        tuple(
            (library, value.resolved_id, value.canonical_json)
            for library, value in resolved
        ),
        _AT,
        expected_active_generation=generation,
    )


def _report(text: str) -> MetadataReport | None:
    """The report, or ``None`` when it has another schema than this build's."""
    if json.loads(text).get("schema_version") != REPORT_SCHEMA:
        return None
    return MetadataReport.from_json(text)


def prepare(repository: SQLiteMetadataReportRepository, report: MetadataReport) -> None:
    """One work, from its report to its projected decisions."""
    repository.publish(report, lambda: True)
    if (
        report.file.format in AUDIO_FILE_FORMATS
        and audiobook_review_scope(report) is None
    ):
        # Preparation proposes nothing for a recording it cannot identify.
        return
    policy = repository.current_resolved_metadata_policy(report.target.library)
    if policy is None:
        # A first generation stores no resolution: its profile resolves.
        ((document,),) = repository._connection.execute(
            "SELECT d.document FROM metadata_policy_state s "
            "JOIN metadata_policy_drafts d ON d.policy_id=s.active_policy_id"
        ).fetchall()
        policy = resolve_policy(
            MetadataPolicyProfile.from_data(json.loads(document)), report.target.library
        )
    # The build's own proposal step, so the set is the one its admission expects
    # whatever that build adds to it, such as Book matching's fills.
    proposal = ProposalSet.from_json(
        CreateProposalSet(repository, lambda _: True, lambda _: policy).run(
            report.report_id
        )
    )
    case = json.loads(repository.admit_review_case(proposal)).get("review_case_id")
    if case is not None:
        repository.reconcile_case_level(case, _AT)
        repository.persist_shadow_outcome(case, _AT)


def _plain(value: object) -> object:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _decided(
    connection: sqlite3.Connection, case_id: str, report: MetadataReport
) -> tuple[dict[str, tuple[str, object]], dict[str, str], dict[str, list[str]]]:
    """What Automatic does with each field of one case, with the value it
    writes; each field's decision reason; and its proposal's reasons."""
    case_text, proposal_text = connection.execute(_CASE_SQL, (case_id,)).fetchone()
    case, proposal = (
        ReviewCase.from_json(case_text),
        ProposalSet.from_json(proposal_text),
    )
    offers = {
        result.destination.value: list(result.reasons) for result in proposal.results
    }
    kept = {
        alternative.alternative_id
        for result in proposal.results
        for alternative in result.alternatives
        if alternative.assessment.value == "preserves_target"
    }
    sources: dict[str, ShadowOutcomeSet] = {}
    reasons: dict[str, str] = {}
    for (text,) in connection.execute(_OUTCOMES_SQL, (case_id,)):
        source = ShadowOutcomeSet.from_json(text)
        for outcome in source.outcomes:
            sources[outcome.outcome_id] = source
            reasons[outcome.destination] = outcome.reason_code
    targets = canonical_target_fields(report.target.fields)
    actions: dict[str, tuple[str, object]] = {}
    for (text,) in connection.execute(_DECISIONS_SQL, (case_id,)):
        decision = AutomaticDecision.from_json(text)
        if decision.outcome != "candidate" or decision.candidate_id in kept:
            state = "none" if decision.outcome == "ignore" else "keeps"
            actions[decision.destination] = (state, None)
            continue
        value = _automatic_decision_value(
            decision,
            case,
            report,
            proposal,
            sources[decision.source_outcome_id],
            proposal_genre_list(
                connection, proposal.proposal_set_id, report.target.library
            )[1],
        )
        held = targets[TargetDestination(decision.destination)].state
        actions[decision.destination] = (
            "replaces" if held is TargetFieldState.VALUE else "fills",
            _plain(value),
        )
    return actions, reasons, offers


def _key(*item: str) -> str:
    return json.dumps(item, ensure_ascii=False)


def read_works(
    connection: sqlite3.Connection, broken: Collection[str] = ()
) -> tuple[dict[str, Json], Counter[str]]:
    """Every current work's fields as the store holds them, apart from the
    ``broken`` ones, and how many could not be read."""
    asking = set(connection.execute(_ATTENTION_SQL).fetchall())
    answered = set(connection.execute(_OWNER_SQL).fetchall())
    works: dict[str, Json] = {}
    missed: Counter[str] = Counter()
    for *item, case_id, text in connection.execute(_WORKS_SQL, ("",)).fetchall():
        if _key(*item) in broken:
            continue
        try:
            report = _report(text)
            if report is None:
                missed["schema_unsupported"] += 1
                continue
            actions, reasons, offers = (
                ({}, {}, {})
                if case_id is None
                else _decided(connection, case_id, report)
            )
        except Exception:
            # One surprising work must not hide the rest; it is counted.
            missed["replay_failed"] += 1
            continue
        targets = canonical_target_fields(report.target.fields)
        fields: Json = {}
        for name in FIELDS:
            target = targets[TargetDestination(name)]
            state, value = actions.get(name, ("none", None))
            if (*item, name) in asking:
                state, value = "asks", None
            elif (*item, name) in answered:
                state, value = "owner", None
            elif state == "none" and target.state in {
                TargetFieldState.UNLOADED,
                TargetFieldState.MALFORMED,
                TargetFieldState.OVERSIZED,
            }:
                state = "unreadable"
            fields[name] = {
                "state": state,
                "value": value,
                "answered": (*item, name) in answered,
                "reasons": [reasons.get(name, _NO_REASON), *offers.get(name, [])],
            }
        title = targets[TargetDestination.TITLE].value
        works[_key(*item)] = {
            "medium": "audiobook" if report.audio is not None else "ebook",
            "title": title if isinstance(title, str) else None,
            "fields": fields,
        }
    return works, missed


@contextlib.contextmanager
def _replaced(name: str, value: object) -> Iterator[None]:
    current = getattr(cover_policy, name)
    setattr(cover_policy, name, value)
    try:
        yield
    finally:
        setattr(cover_policy, name, current)


def _no_picture(_artifact: str, _variant: str) -> bytes:
    raise ValueError("the replay reads no picture")


def cover_stage(report_text: str, comparison: Mapping[str, Any]) -> Json:
    """The measured cover stage, run again over a stored comparison.

    Identity classification and the packet's binding read picture bytes. The
    comparison holds what they returned, so for this call alone they give the
    stored rows back.
    """
    policy = json.loads(comparison["policy_document"])
    policy.pop("schema_version")
    identity = SimpleNamespace(document=comparison["identity_document"])
    with (
        _replaced("classify_cover_identity", lambda *_a, **_k: identity),
        _replaced("bind_cover_packet", lambda *_a: None),
    ):
        report = cover_policy.adjudicate_cover_policy(
            report_text,
            comparison["packet_document"],
            (),
            None,
            cover_policy.CoverPolicy(**policy),
            read_preview=_no_picture,
            provider_fetching=comparison["provider_fetching"],
            work_identity_level=WorkIdentityLevel(comparison["work_identity_level"]),
        )
    book = MetadataReport.from_json(report_text)
    decided = json.loads(report.document)
    stage = decided["stage"]
    met = {
        row["outcome"]
        for row in json.loads(comparison["identity_document"])["candidates"]
    }
    return {
        "outcome": stage["outcome"],
        "reason": stage["reason"] or _NO_REASON,
        "choice": stage["choice"],
        "automatic": stage["outcome"] == "fill"
        and decided["actual_target_state"] == "known_empty"
        and decided["status"] == "recommended"
        and not automatic_excluded_format(book.file.format)
        and (
            book.audio is None
            or (
                F46_COVER_FILL_IDENTITY in F46_PASSING_AUTOMATIC_OPTIONS
                and admitted_audiobook_identity(book)
            )
        ),
        "excluded": sorted({row["exclusion"] for row in stage["exclusions"]}),
        "same_art": bool(stage["groups"]),
        "title_and_author_only": "title_creator_work_match" in met
        and not met & {"verified_manifestation_match", "verified_work_match"},
    }


def read_covers(connection: sqlite3.Connection) -> tuple[dict[str, Json], Counter[str]]:
    covers: dict[str, Json] = {}
    missed: Counter[str] = Counter()
    for *item, text, report_text in connection.execute(_CONSIDERATIONS_SQL):
        comparison = json.loads(text)
        if (
            comparison.get("schema_version") != CONSIDERATION_SCHEMA
            or json.loads(report_text).get("schema_version") != REPORT_SCHEMA
        ):
            missed["comparison_unsupported"] += 1
        elif comparison.get("packet_document") is None:
            missed["comparison_without_pictures"] += 1
        else:
            try:
                covers[_key(*item)] = cover_stage(report_text, comparison)
            except Exception:
                missed["replay_failed"] += 1
    return covers, missed


def recoveries(reports: Sequence[MetadataReport]) -> dict[str, dict[str, int]]:
    """Covers recovered from malformed EPUB declarations, by the fallbacks
    that agreed, and the refusals (#1357)."""
    recovered: Counter[str] = Counter()
    refused: Counter[str] = Counter()
    for report in reports:
        recovery = report.cover_recovery
        if recovery is None:
            continue
        if recovery.refusal is not None:
            refused[recovery.refusal.value] += 1
            continue
        for fallback in recovery.fallbacks:
            recovered[fallback.value] += 1
    return {"recovered": dict(recovered), "refused": dict(refused)}


def _codes() -> list[str]:
    """Every reason code this build can give a field or a cover."""
    return sorted(
        {
            *_REASON_CODES,
            *STAGE_REASONS,
            *(
                code
                for sets in _OUTCOME_REASON_SETS.values()
                for reasons in sets
                for code in reasons
            ),
        }
    )


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def emit(
    database: Path, scratch: Path, options: Mapping[str, str] | None = None
) -> Json:
    """What the running build decides over the copy, under the owner's policy
    with any ``options`` chosen in place of theirs."""
    source = read_only(database)
    copy = scratch / "application.sqlite3"
    try:
        ((ledger_format, derived),) = source.execute(
            "SELECT ledger_format_version,derived_version FROM ledger_meta"
        ).fetchall()
        if ledger_format > schema.LEDGER_FORMAT_VERSION:
            raise Refusal("the copy's ledger is newer than this build's")
        texts = [row[-1] for row in source.execute(_WORKS_SQL, ("report_only",))]
        ((waiting,),) = source.execute(_WAITING_SQL).fetchall()
        covers, covers_missed = read_covers(source)
        stored = read_works(source)[0] if derived == schema.DERIVED_VERSION else None
        with contextlib.closing(sqlite3.connect(copy)) as target:
            source.backup(target)
    except sqlite3.Error:
        raise Refusal("database unreadable") from None
    finally:
        source.close()
    copy.chmod(0o600)
    rebuild(copy)
    missed: Counter[str] = Counter()
    broken: set[str] = set()
    reports: list[MetadataReport] = []
    with contextlib.closing(open_repository(copy)) as repository:
        # A lost copy is made again, so it need not reach the disk.
        repository._connection.execute("PRAGMA synchronous=OFF")
        if options:
            choose_options(
                repository,
                options,
                {json.loads(text)["target"]["library"] for text in texts},
            )
        for text in texts:
            try:
                report = _report(text)
                if report is None:
                    missed["schema_unsupported"] += 1
                    continue
            except Exception:
                missed["replay_failed"] += 1
                continue
            reports.append(report)
            try:
                prepare(repository, report)
            except Exception:
                missed["replay_failed"] += 1
                # It is published by now, and would read as a work on which
                # nothing was decided.
                book = report.target
                broken.add(_key(book.connection, book.library, book.item))
    with contextlib.closing(sqlite3.connect(copy)) as connection:
        works, unread = read_works(connection, broken)
    fidelity = None
    if stored is not None:
        same = sum(
            works[key]["fields"][name]["state"] == work["fields"][name]["state"]
            for key, work in stored.items()
            if key in works
            for name in FIELDS
        )
        total = len(FIELDS) * sum(key in works for key in stored)
        fidelity = {"same": same, "differs": total - same} if total else None
    return {
        "schema": EMISSION_SCHEMA,
        "database": _digest(database),
        "report_schema": REPORT_SCHEMA,
        "derived_version": schema.DERIVED_VERSION,
        "ledger_format_version": schema.LEDGER_FORMAT_VERSION,
        "codes": _codes(),
        "read": len(texts),
        "not_prepared": waiting,
        "not_replayed": dict(missed + unread),
        "fidelity": fidelity,
        "works": works,
        "covers": covers,
        "covers_not_replayed": dict(covers_missed),
        "epub_cover_recovery": recoveries(reports),
    }


# --------------------------------------------------------------- compare


def _counted(counts: Counter[Any], names: Sequence[str]) -> list[Json]:
    """Rows of named columns and a count, the largest first."""
    return [
        {**dict(zip(names, key, strict=True)), "count": count}
        for key, count in sorted(counts.items(), key=lambda row: (-row[1], row[0]))
    ]


def _attention(emission: Json, keys: set[str]) -> Json:
    fields = [
        (key, emission["works"][key]["medium"], name)
        for key in keys
        for name in FIELDS
        if emission["works"][key]["fields"][name]["state"] == "asks"
    ]
    return {
        "fields": len(fields),
        "works": len({key for key, _, _ in fields}),
        "by_field": dict(Counter(name for _, _, name in fields)),
        "by_medium": dict(Counter(medium for _, medium, _ in fields)),
    }


def _reasons(field: Json, listed: set[str]) -> str:
    return "+".join(code if code in listed else _UNLISTED for code in field["reasons"])


def _cover_counts(emission: Json, keys: set[str]) -> Json:
    covers = [emission["covers"][key] for key in keys]
    return {
        "outcomes": _counted(
            Counter((cover["outcome"], cover["reason"]) for cover in covers),
            ("outcome", "reason"),
        ),
        "excluded": dict(
            Counter(code for cover in covers for code in cover["excluded"])
        ),
        **{name: sum(cover[name] for cover in covers) for name in _COVER_COUNTS},
    }


def compare(before: Json, after: Json) -> tuple[Json, list[Json]]:
    """What changed between two builds' emissions: counts, and every changed
    field with both sides."""
    if before["database"] != after["database"]:
        raise Refusal("the builds read different databases")
    listed = {*before["codes"], *after["codes"], _NO_REASON}
    keys = before["works"].keys() & after["works"].keys()
    changes: Counter[tuple[str, ...]] = Counter()
    detail: list[Json] = []
    moved: Counter[str] = Counter()
    for key in sorted(keys):
        old, new = before["works"][key], after["works"][key]
        for name in FIELDS:
            was, now = old["fields"][name], new["fields"][name]
            if (was["state"], was["value"]) == (now["state"], now["value"]):
                continue
            to = _ANOTHER_VALUE if was["state"] == now["state"] else now["state"]
            changes[
                (
                    new["medium"],
                    name,
                    was["state"],
                    to,
                    _reasons(was, listed),
                    _reasons(now, listed),
                )
            ] += 1
            moved["entered"] += to == "asks"
            moved["left"] += was["state"] == "asks"
            moved["asked_again"] += to == "asks" and now["answered"]
            detail.append(
                {
                    "work": json.loads(key),
                    "title": new["title"],
                    "medium": new["medium"],
                    "field": name,
                    "before": was,
                    "after": now,
                }
            )
    cover_keys = before["covers"].keys() & after["covers"].keys()
    cover_changes: Counter[tuple[str, ...]] = Counter()
    for key in sorted(cover_keys):
        was, now = before["covers"][key], after["covers"][key]
        if was == now:
            continue
        cover_changes[
            (was["outcome"], now["outcome"], was["reason"], now["reason"])
        ] += 1
        detail.append(
            {"work": json.loads(key), "field": "cover", "before": was, "after": now}
        )
    document = {
        "commit_before": before["commit"],
        "commit_after": after["commit"],
        "works": len(keys),
        "not_compared": len(before["works"].keys() ^ after["works"].keys()),
        "attention": {
            "before": _attention(before, keys),
            "after": _attention(after, keys),
            "entered": moved["entered"],
            "left": moved["left"],
        },
        "owner_answers": {"asked_again": moved["asked_again"]},
        "changed_fields": sum(changes.values()),
        "changed_works": len(
            {json.dumps(row["work"]) for row in detail if row["field"] != "cover"}
        ),
        "changes": _counted(
            changes, ("medium", "field", "from", "to", "from_reasons", "to_reasons")
        ),
        "covers": {
            "works": len(cover_keys),
            "not_compared": len(before["covers"].keys() ^ after["covers"].keys()),
            "before": _cover_counts(before, cover_keys),
            "after": _cover_counts(after, cover_keys),
            "changes": _counted(
                cover_changes, ("from", "to", "from_reasons", "to_reasons")
            ),
        },
    }
    return document, detail


def _build(emission: Json) -> Json:
    works = emission["works"].values()
    states: Counter[tuple[str, str, str]] = Counter(
        (work["medium"], name, field["state"])
        for work in works
        for name, field in work["fields"].items()
    )
    return {
        "commit": emission["commit"],
        "report_schema": emission["report_schema"],
        "derived_version": emission["derived_version"],
        "ledger_format_version": emission["ledger_format_version"],
        "read": emission["read"],
        "not_prepared": emission["not_prepared"],
        "replayed": len(emission["works"]),
        "not_replayed": emission["not_replayed"],
        "covers_not_replayed": emission["covers_not_replayed"],
        "fidelity": emission["fidelity"],
        "states": _counted(states, ("medium", "field", "to")),
    }


def summarise(emissions: Sequence[Json]) -> tuple[Json, list[Json]]:
    """The aggregate over consecutive builds, checked to hold counts only,
    and every changed field from the first build to the last."""
    steps = [
        compare(old, new)[0] for old, new in zip(emissions, emissions[1:], strict=False)
    ]
    total, detail = compare(emissions[0], emissions[-1])
    document = {
        "schema": SCHEMA,
        "builds": [_build(emission) for emission in emissions],
        "epub_cover_recovery": emissions[-1]["epub_cover_recovery"],
        "steps": steps if len(steps) > 1 else [],
        "total": total,
    }
    require_aggregate(document, vocabulary(emissions))
    return document, detail


def vocabulary(emissions: Sequence[Json]) -> frozenset[str]:
    """Every string the aggregate may hold, commits apart. A build's reason
    codes are its product's own constants, and must read as such."""
    codes = {code for emission in emissions for code in emission["codes"]}
    if any(re.fullmatch(r"[a-z0-9_]{1,80}", code) is None for code in codes):
        raise Refusal("a build's reason codes are not codes")
    schemas = {emission["report_schema"] for emission in emissions}
    if any(_REPORT_SCHEMA.fullmatch(name) is None for name in schemas):
        raise Refusal("a build's report schema is not one")
    return frozenset(
        _KEYS
        | codes
        | schemas
        | {SCHEMA, _NO_REASON, _UNLISTED, _ANOTHER_VALUE}
        | set(FIELDS)
        | set(MEDIA_KINDS)
        | set(STATES)
        | set(NOT_REPLAYED)
        | set(COVERS_NOT_REPLAYED)
        | {
            value.value
            for closed in (
                CoverOutcome,
                CoverExclusion,
                EpubCoverFallback,
                EpubCoverRecoveryRefusal,
            )
            for value in closed
        }
    )


def require_aggregate(value: object, words: frozenset[str]) -> None:
    """Raise unless every string is in ``words`` and every other leaf a count."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key not in words:
                raise Refusal("output holds a string outside the vocabulary")
            if key in _COMMIT_KEYS and _COMMIT.fullmatch(str(item)):
                continue
            require_aggregate(item, words)
    elif isinstance(value, list):
        for item in value:
            require_aggregate(item, words)
    elif isinstance(value, str):
        if not set(value.split("+")) <= words:
            raise Refusal("output holds a string outside the vocabulary")
    elif value is not None and (type(value) is not int or value < 0):
        raise Refusal("output holds a value that is not a count")


def _table(rows: Sequence[Json], columns: Sequence[str]) -> list[str]:
    if not rows:
        return ["None.", ""]
    return [
        "| " + " | ".join(columns) + " |",
        "| " + " | ".join("---" for _ in columns) + " |",
        *(
            "| " + " | ".join(str(row[column]) for column in columns) + " |"
            for row in rows
        ),
        "",
    ]


def _comparison_text(heading: str, value: Json) -> list[str]:
    attention, covers = value["attention"], value["covers"]
    return [
        f"## {heading}: `{value['commit_before'][:8]}` to `{value['commit_after'][:8]}`",
        "",
        f"{value['works']} works compared, {value['not_compared']} read by one build "
        f"only. {value['changed_fields']} fields changed on {value['changed_works']} "
        f"works. {value['owner_answers']['asked_again']} fields the owner had "
        "answered ask again.",
        "",
        *_table(
            [
                {"Attention, covers apart": side, **attention[side]}
                for side in ("before", "after")
            ],
            ("Attention, covers apart", "fields", "works"),
        ),
        f"{attention['left']} fields left Attention and {attention['entered']} "
        "entered it.",
        "",
        *_table(
            value["changes"],
            ("medium", "field", "from", "to", "from_reasons", "to_reasons", "count"),
        ),
        f"Covers, over {covers['works']} stored comparisons, and "
        f"{covers['not_compared']} replayed by one build only:",
        "",
        *_table(
            covers["changes"], ("from", "to", "from_reasons", "to_reasons", "count")
        ),
    ]


def markdown(document: Json) -> str:
    """The aggregate as one page."""
    covers = document["total"]["covers"]["after"]
    recovery = document["epub_cover_recovery"]
    lines = [
        "# Decision impact",
        "",
        *_table(
            [
                {
                    **build,
                    "commit": build["commit"][:8],
                    "not replayed": sum(build["not_replayed"].values()),
                    "covers not replayed": sum(build["covers_not_replayed"].values()),
                    "stored state matched": "not comparable"
                    if build["fidelity"] is None
                    else f"{build['fidelity']['same']} of "
                    f"{sum(build['fidelity'].values())} fields",
                }
                for build in document["builds"]
            ],
            (
                "commit",
                "derived_version",
                "read",
                "replayed",
                "not replayed",
                "covers not replayed",
                "stored state matched",
            ),
        ),
        f"{document['builds'][0]['not_prepared']} current readings in the copy had "
        "not finished preparation, and are not read.",
        "",
    ]
    for number, step in enumerate(document["steps"], 1):
        lines += _comparison_text(f"Step {number}", step)
    lines += _comparison_text("First to last", document["total"])
    lines += [
        "## What the last build decides for covers",
        "",
        *_table(covers["outcomes"], ("outcome", "reason", "count")),
        f"{covers['automatic']} are empty covers Automatic may fill. "
        f"{covers['title_and_author_only']} comparisons have only a title and author "
        f"match to offer. {covers['same_art']} group copies of one picture.",
        "",
        "Covers recovered from a malformed EPUB declaration, and refusals:",
        "",
        *_table(
            [
                {"result": result, "code": code, "count": count}
                for result, codes in recovery.items()
                for code, count in sorted(codes.items())
            ],
            ("result", "code", "count"),
        ),
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------- run

LEDGER_FORMS: Final = {
    "admission-ledger": (),
    "admission-ledger-a6": ("--a6-abstention",),
    "admission-ledger-a3": ("--a3-combination",),
    "admission-ledger-levels": ("--work-identity-levels",),
}


def _write_new(path: Path, text: str) -> None:
    with os.fdopen(
        os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
        "w",
        encoding="utf-8",
    ) as handle:
        handle.write(text)


def _json(value: object) -> str:
    return json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def _commit(repository: Path, revision: str) -> str:
    found = subprocess.run(
        [
            "git",
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            revision + "^{commit}",
        ],
        cwd=repository,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if _COMMIT.fullmatch(found) is None:
        raise Refusal("a build is not a commit of this repository")
    return found


def _extract(repository: Path, commit: str, folder: Path) -> Path:
    """One commit's product and workbench code, in its own folder."""
    archive = folder.with_suffix(".tar")
    subprocess.run(
        [
            "git",
            "archive",
            "--format=tar",
            f"--output={archive}",
            commit,
            "src",
            "scripts",
        ],
        cwd=repository,
        check=True,
        capture_output=True,
    )
    with tarfile.open(archive) as tar:
        tar.extractall(folder, filter="data")
    archive.unlink()
    return folder


def _ledgers(
    rebuilt: Path, output: Path, repository: Path, commit: str, scratch: Path
) -> list[str]:
    """Each form of the admission ledger over what the last build prepared: it
    reads only proposals its own build can. Returns the forms that failed."""
    command = [
        sys.executable,
        str(repository / "scripts" / "admission_rule_ledger.py"),
        *("--snapshot", "library", str(rebuilt / "application.sqlite3"), commit),
        *("--source-root", "library", str(scratch / commit)),
        *("--repository", str(repository), "--format", "markdown"),
    ]
    jobs = {
        name: subprocess.Popen([*command, *flags], stdout=subprocess.PIPE, text=True)
        for name, flags in LEDGER_FORMS.items()
    }
    failed: list[str] = []
    for name, job in jobs.items():
        page, _ = job.communicate()
        if job.returncode == 0:
            _write_new(output / f"{name}.md", page)
        else:
            failed.append(name)
    return failed


def run(
    database: Path,
    output: Path,
    revisions: Sequence[str],
    repository: Path,
    ledger: bool,
    options: Sequence[str] = (),
) -> None:
    """Every build's emission, side by side, then the comparison."""
    if len(revisions) < 2:
        raise Refusal("give at least two builds, the earliest first")
    read_only(database).close()
    commits = [_commit(repository, revision) for revision in revisions]
    if len(set(commits)) != len(commits):
        raise Refusal("the same build is given twice")
    try:
        output.mkdir(mode=0o700)
    except FileExistsError:
        raise Refusal("the output folder already exists") from None
    except OSError:
        raise Refusal("the output folder cannot be created") from None
    private = output / "private"
    private.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory() as directory:
        scratch = Path(directory)
        jobs: dict[str, subprocess.Popen[bytes]] = {}
        rebuilt = scratch / "rebuilt"
        for commit in commits:
            tree = _extract(repository, commit, scratch / commit)
            jobs[commit] = subprocess.Popen(
                [
                    sys.executable,
                    "-P",
                    str(Path(__file__).resolve()),
                    "emit",
                    "--database",
                    str(database.resolve()),
                    "--source",
                    str(tree / "src"),
                    "--output",
                    str(private / f"{commit}.json"),
                    *(f"--option={option}" for option in options),
                    *(
                        ("--rebuilt", str(rebuilt))
                        if ledger and commit == commits[-1]
                        else ()
                    ),
                ],
                env={**os.environ, "PYTHONPATH": str(tree / "src")},
            )
        failed = [name for name, job in jobs.items() if job.wait() != 0]
        if ledger and not failed:
            failed = _ledgers(rebuilt, output, repository, commits[-1], scratch)
    if set(failed) & set(commits):
        raise Refusal(f"build {failed[0][:8]} could not replay the copy")
    emissions = [
        {
            **json.loads((private / f"{commit}.json").read_text("utf-8")),
            "commit": commit,
        }
        for commit in commits
    ]
    document, detail = summarise(emissions)
    _write_new(private / "changed.json", _json(detail))
    _write_new(output / "decision-impact.json", _json(document))
    _write_new(output / "decision-impact.md", markdown(document))
    if failed:
        raise Refusal("the replay finished, but an admission ledger did not")


def main(argv: list[str] | None = None, *, stderr: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    whole = commands.add_parser("run", help="compare two or more builds")
    whole.add_argument("--database", required=True, type=Path)
    whole.add_argument("--output", required=True, type=Path)
    whole.add_argument("--build", required=True, action="append", metavar="COMMIT")
    whole.add_argument("--repository", type=Path, default=ROOT)
    whole.add_argument("--ledger", action="store_true")
    whole.add_argument("--option", action="append", default=[], metavar="FIELD=OPTION")
    one = commands.add_parser("emit", help="one build's decisions; run starts this")
    one.add_argument("--database", required=True, type=Path)
    one.add_argument("--output", required=True, type=Path)
    one.add_argument("--source", type=Path)
    one.add_argument("--option", action="append", default=[], metavar="FIELD=OPTION")
    one.add_argument("--rebuilt", type=Path, help="a new folder for the rebuilt copy")
    arguments = parser.parse_args(argv)
    errors = sys.stderr if stderr is None else stderr
    try:
        if any("=" not in option for option in arguments.option):
            raise Refusal("an option is not FIELD=OPTION")
        if arguments.command == "run":
            run(
                arguments.database,
                arguments.output,
                arguments.build,
                arguments.repository,
                arguments.ledger,
                arguments.option,
            )
        else:
            product = Path(mechanical_librarian.__file__).resolve()
            if arguments.source is not None and not product.is_relative_to(
                arguments.source.resolve()
            ):
                raise Refusal("the running product is not the build asked for")
            with tempfile.TemporaryDirectory() as directory:
                scratch = arguments.rebuilt or Path(directory)
                scratch.mkdir(mode=0o700, exist_ok=True)
                options = dict(option.split("=", 1) for option in arguments.option)
                _write_new(
                    arguments.output,
                    _json(emit(arguments.database, scratch, options)),
                )
    except Refusal as refusal:
        errors.write(f"decision-impact-replay: {refusal}\n")
        return 2
    except Exception as error:  # A surprising store: no traceback, no value.
        errors.write(f"decision-impact-replay: failed ({type(error).__name__})\n")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
