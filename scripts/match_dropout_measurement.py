"""Aggregate-only match-dropout measurement over persisted reports (#1353).

A workbench instrument, deliberately not part of the installed product: run it
from the checkout that wrote the reports, against a COPY of its application
database. It opens that copy read-only, writes nothing and prints one
``match-dropout-measurement-v1`` JSON document to stdout.

It measures how often a source that matched a book stops listing that record
on a later search, and what happened instead. Reports have no time column, so
each file's reports (same item and file identity) are ordered by their latest
provider ``accessed_at``, and each report is paired with the next one. A pair
is left out, and counted under ``pairing.removed``, when:

- ``no_new_answer``: the later report asked no source again (every answer it
  holds is at least as old as the earlier report's newest);
- ``recovery_successor``: the earlier report had a failed provider or lane
  (provider recovery retries it) and the later one is under the minimum gap;
- ``requested_refresh``: any other later report under the minimum gap, which
  is the scheduled re-search interval (7 days);
- ``prior_unmatched``: the earlier report had no exact work match
  (``_supported_work_source``) from any source.

A measured pair whose later report has recovery successors is compared with
the last of them instead (``completed_by_recovery``): it holds the later
search's answers as recovery completed them, so a source that failed and was
then answered counts once, against the earlier search.

For each measured pair and each source the earlier report matched, the later
report's answer from that source is one of:

- ``kept``: the same record is still an exact work match;
- ``replaced``: another record is the exact match instead;
- ``listed_not_admitted``: the record is listed but not admitted;
- ``not_listed``: the source answered without the record (the #1353 case).

These four are the answered pairs; each has a share and a 95% Wilson
interval. Left out of them: ``source_failed`` (the source or one of its lanes
did not answer), ``not_asked`` (absent, disabled, not needed or without
input), ``answer_held`` (the later report holds the same answer, #1064) and
``refused_list_truncated`` (a record the report's bounded list of refused
answers may have dropped). Each answered pair also counts the days between the
two answers and the age of the earlier answer at its own report, so a held
answer older than the gap shows.

Per book, each measured pair counts whether the later search still identified
the book (an exact work match from any source, or an admitted recording) while
losing one source's match, or identified nothing, and then how many of those
had every earlier match not listed. The recording sentinel counts, over pairs
past the time filters whose earlier report carries an admitted ASIN forward
(ADR-0088), whether the later report verified that carry, kept it unverified,
refuted it or no longer carried it.

A search that keeps the current report is not stored (#2684). It may have found
the same again or nothing at all, so on a database written since then the
shares can read too high or too low.

The output holds closed codes, source authorities and counts only: never a
title, author, identifier, path, record id or report id.

Usage:
    uv run python scripts/match_dropout_measurement.py \
        --database /copy/application.sqlite3
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TextIO
from urllib.parse import quote

from mechanical_librarian.adapters.persistence.review_preparation import (
    RESEARCH_INTERVAL_SECONDS,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    _verified_carried_candidates,
    admitted_audiobook_identity,
    admitted_recording_asin,
    carried_asin_claim,
)
from mechanical_librarian.domain.metadata_report import (
    PROVIDER_RECOVERY_ELIGIBLE_STATUSES,
    MetadataReport,
    ProviderObservation,
    ProviderStatus,
    ReportValueError,
)
from mechanical_librarian.domain.proposal_set import _supported_work_source

# Direct execution puts scripts/ on sys.path; the test import resolves the
# scripts namespace package.
try:
    from scripts.work_route_measurement import wilson_interval
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    from work_route_measurement import (  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
        wilson_interval,
    )

MATCH_DROPOUT_MEASUREMENT_SCHEMA = "match-dropout-measurement-v1"
MINIMUM_GAP_SECONDS = RESEARCH_INTERVAL_SECONDS
# Answered outcomes, in report order; their shares sum to one.
OUTCOMES = ("kept", "replaced", "listed_not_admitted", "not_listed")
LEFT_OUT = ("source_failed", "not_asked", "answer_held", "refused_list_truncated")
REMOVALS = (
    "no_new_answer",
    "recovery_successor",
    "requested_refresh",
    "prior_unmatched",
)
CARRY_OUTCOMES = ("verified", "kept_unverified", "refuted", "not_carried")
# Upper bounds in days, then the open bucket; an absent time is "unknown".
AGE_BUCKETS = (
    (1, "under_1"),
    (7, "1_to_7"),
    (30, "7_to_30"),
    (90, "30_to_90"),
    (180, "90_to_180"),
)
AGE_LABELS = (*(label for _, label in AGE_BUCKETS), "over_180", "unknown")
UNATTRIBUTED = "unattributed"
_ANSWERED = frozenset({ProviderStatus.CANDIDATES, ProviderStatus.NO_MATCH})
_NOT_ASKED = frozenset(
    {
        ProviderStatus.DISABLED,
        ProviderStatus.NOT_NEEDED,
        ProviderStatus.INSUFFICIENT_INPUT,
    }
)
_DAY = 86_400

# Every stored report, grouped by file, with whether it is the current one.
_REPORTS_SQL = (
    "SELECT r.connection_name,r.library_name,r.item_id,r.file_identity,r.document,"
    "EXISTS(SELECT 1 FROM current_metadata_reports c WHERE c.report_id=r.report_id) "
    "FROM metadata_reports r "
    "ORDER BY r.connection_name,r.library_name,r.item_id,r.file_identity,r.report_id"
)


@dataclass(slots=True)
class SourceTally:
    """One source's closed outcomes over measured pairs."""

    prior_matches: int = 0
    outcomes: Counter[str] = field(default_factory=Counter)
    answer_interval: Counter[str] = field(default_factory=Counter)
    prior_answer_age: Counter[str] = field(default_factory=Counter)


@dataclass(slots=True)
class Measurement:
    """Every closed outcome the document needs, read from one store."""

    reports: int = 0
    files: int = 0
    current_reports: int = 0
    reports_without_time: int = 0
    consecutive_pairs: int = 0
    removed: Counter[str] = field(default_factory=Counter)
    measured: int = 0
    completed_by_recovery: int = 0
    sources: dict[str, SourceTally] = field(default_factory=dict)
    books: Counter[str] = field(default_factory=Counter)
    carry: Counter[str] = field(default_factory=Counter)


def _open_read_only(path: Path) -> sqlite3.Connection:
    absolute = str(path.absolute())
    return sqlite3.connect(f"file:{quote(absolute, safe='/')}?mode=ro", uri=True)


def _instant(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value[:-1] + "+00:00")


def report_time(report: MetadataReport) -> datetime | None:
    """The report's newest provider answer: when it last asked anyone."""
    times = [
        instant
        for provider in report.providers
        if (instant := _instant(provider.accessed_at)) is not None
    ]
    return max(times) if times else None


def _age(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    days = seconds / _DAY
    for bound, label in AGE_BUCKETS:
        if days < bound:
            return label
    return "over_180"


def _authority(provider: ProviderObservation) -> str:
    return provider.authority or UNATTRIBUTED


def matched_records(report: MetadataReport) -> dict[str, frozenset[str]]:
    """Per provider name, the records that are this report's exact work matches."""
    matched: dict[str, frozenset[str]] = {}
    for provider in report.providers:
        found = frozenset(
            candidate.identity
            for candidate in provider.candidates
            if _supported_work_source(report, provider, candidate)
        )
        if found:
            matched[provider.provider] = found
    return matched


def _listed(provider: ProviderObservation) -> frozenset[str]:
    """Every record this answer lists, admitted or refused."""
    return frozenset(
        {
            *(
                candidate.identity
                for group in (
                    provider.candidates,
                    provider.identity_refused_candidates,
                    provider.refused_products,
                    provider.recording_lookup_candidates,
                    provider.audio_editions,
                )
                for candidate in group
            ),
            *(
                member.edition_identity
                for lane in provider.lanes
                for member in lane.candidates
            ),
        }
    )


def _failed(provider: ProviderObservation) -> bool:
    return provider.status not in _ANSWERED or any(
        lane.status not in _ANSWERED | _NOT_ASKED for lane in provider.lanes
    )


def source_outcome(
    prior: ProviderObservation,
    records: frozenset[str],
    later: ProviderObservation | None,
    supported: frozenset[str],
) -> str:
    """What the later answer from one source did with the records it matched.

    `supported` is that answer's own exact work matches in the later report.
    """
    if later is None or later.status in _NOT_ASKED:
        return "not_asked"
    if later.accessed_at is not None and later.accessed_at == prior.accessed_at:
        return "answer_held"
    if supported & records:
        return "kept"
    if _failed(later):
        return "source_failed"
    if supported:
        return "replaced"
    if _listed(later) & records:
        return "listed_not_admitted"
    if later.identity_refused_truncated:
        return "refused_list_truncated"
    return "not_listed"


def carry_outcome(prior: MetadataReport, later: MetadataReport) -> str | None:
    """The later report's handling of the ASIN the earlier one carries, if any."""
    asin = admitted_recording_asin(prior)
    if asin is None:
        return None
    claim = carried_asin_claim(later.local_claims)
    if claim is None or claim.canonical != asin:
        return "not_carried"
    if _verified_carried_candidates(later):
        return "verified"
    if admitted_recording_asin(later) == asin:
        return "kept_unverified"
    return "refuted"


def _identified(report: MetadataReport, matched: dict[str, frozenset[str]]) -> bool:
    return bool(matched) or (
        report.audio is not None and admitted_audiobook_identity(report)
    )


def _report_failed(report: MetadataReport) -> bool:
    """Whether a provider or lane of this report could not answer, as
    provider recovery counts it."""
    return any(
        provider.status in PROVIDER_RECOVERY_ELIGIBLE_STATUSES
        or any(
            lane.status in PROVIDER_RECOVERY_ELIGIBLE_STATUSES
            for lane in provider.lanes
        )
        for provider in report.providers
    )


def _recovery_successor(
    prior: MetadataReport, prior_time: datetime, later_time: datetime
) -> bool:
    """Whether the later report is provider recovery retrying the earlier one."""
    seconds = (later_time - prior_time).total_seconds()
    return 0 < seconds < MINIMUM_GAP_SECONDS and _report_failed(prior)


def _measure_pair(
    measurement: Measurement,
    prior: MetadataReport,
    prior_time: datetime,
    later: MetadataReport,
    later_time: datetime,
    completed: MetadataReport | None = None,
) -> None:
    """Count one consecutive pair.

    `completed` is the later report's last recovery successor, if it has one:
    the later search's answers as recovery completed them, so a source that
    failed and was then answered by recovery is compared once, here.
    """
    measurement.consecutive_pairs += 1
    if later_time <= prior_time:
        measurement.removed["no_new_answer"] += 1
        return
    if (later_time - prior_time).total_seconds() < MINIMUM_GAP_SECONDS:
        reason = "recovery_successor" if _report_failed(prior) else "requested_refresh"
        measurement.removed[reason] += 1
        return
    if completed is not None:
        later = completed
    carried = carry_outcome(prior, later)
    if carried is not None:
        measurement.carry[carried] += 1
    matched = matched_records(prior)
    if not matched:
        measurement.removed["prior_unmatched"] += 1
        return
    measurement.measured += 1
    measurement.completed_by_recovery += completed is not None
    earlier = {provider.provider: provider for provider in prior.providers}
    answers = {provider.provider: provider for provider in later.providers}
    later_matched = matched_records(later)
    outcomes: list[str] = []
    for name, records in sorted(matched.items()):
        source = earlier[name]
        tally = measurement.sources.setdefault(_authority(source), SourceTally())
        tally.prior_matches += 1
        answer = answers.get(name)
        outcome = source_outcome(
            source, records, answer, later_matched.get(name, frozenset())
        )
        tally.outcomes[outcome] += 1
        outcomes.append(outcome)
        if outcome not in OUTCOMES or answer is None:
            continue
        before, after = _instant(source.accessed_at), _instant(answer.accessed_at)
        tally.answer_interval[
            _age(
                None
                if before is None or after is None
                else (after - before).total_seconds()
            )
        ] += 1
        tally.prior_answer_age[
            _age(None if before is None else (prior_time - before).total_seconds())
        ] += 1
    lost = [
        value for value in outcomes if value in {"listed_not_admitted", "not_listed"}
    ]
    books = measurement.books
    books["searches"] += 1
    if _identified(later, later_matched):
        books["identified"] += 1
        if lost:
            books["identified_lost_source"] += 1
            books["identified_lost_source_not_listed"] += "not_listed" in lost
    else:
        books["identified_nothing"] += 1
        books["identified_nothing_every_match_not_listed"] += all(
            value == "not_listed" for value in outcomes
        )
        books["identified_nothing_source_failed"] += "source_failed" in outcomes


def _files(
    connection: sqlite3.Connection,
) -> Iterator[list[tuple[MetadataReport, bool]]]:
    """Each file's reports in turn, so only one file's reports are held."""
    key: tuple[object, ...] | None = None
    group: list[tuple[MetadataReport, bool]] = []
    for *identity, document, current in connection.execute(_REPORTS_SQL):
        if tuple(identity) != key:
            if group:
                yield group
            key, group = tuple(identity), []
        if not isinstance(document, str):
            raise ReportValueError("metadata report is unreadable")
        group.append((MetadataReport.from_json(document), bool(current)))
    if group:
        yield group


def measure(connection: sqlite3.Connection) -> Measurement:
    """Read every closed outcome inside one deferred read transaction."""
    measurement = Measurement()
    connection.execute("BEGIN")
    try:
        for group in _files(connection):
            measurement.files += 1
            timed: list[tuple[datetime, str, MetadataReport]] = []
            for report, current in group:
                measurement.reports += 1
                measurement.current_reports += current
                instant = report_time(report)
                if instant is None:
                    measurement.reports_without_time += 1
                else:
                    timed.append((instant, report.report_id, report))
            timed.sort(key=lambda value: (value[0], value[1]))
            for index, (prior_time, _, prior) in enumerate(timed[:-1]):
                later_time, _, later = timed[index + 1]
                last = index + 1
                while last + 1 < len(timed) and _recovery_successor(
                    timed[last][2], timed[last][0], timed[last + 1][0]
                ):
                    last += 1
                _measure_pair(
                    measurement,
                    prior,
                    prior_time,
                    later,
                    later_time,
                    None if last == index + 1 else timed[last][2],
                )
    finally:
        connection.execute("COMMIT")
    return measurement


def _rate(count: int, total: int) -> dict[str, object]:
    interval = wilson_interval(count, total)
    return {
        "count": count,
        "share": None if not total else round(count / total, 4),
        "wilson_low": None if interval is None else round(interval[0], 4),
        "wilson_high": None if interval is None else round(interval[1], 4),
    }


def _source(tally: SourceTally) -> dict[str, object]:
    answered = sum(tally.outcomes[name] for name in OUTCOMES)
    return {
        "prior_matches": tally.prior_matches,
        "answered": answered,
        "outcomes": {name: _rate(tally.outcomes[name], answered) for name in OUTCOMES},
        "left_out": {name: tally.outcomes[name] for name in LEFT_OUT},
        "answer_interval_days": {
            label: tally.answer_interval[label] for label in AGE_LABELS
        },
        "prior_answer_age_days": {
            label: tally.prior_answer_age[label] for label in AGE_LABELS
        },
    }


def assemble_report(measurement: Measurement) -> dict[str, object]:
    """Build the aggregate-only document from closed outcomes alone."""
    books = measurement.books
    return {
        "schema": MATCH_DROPOUT_MEASUREMENT_SCHEMA,
        "minimum_gap_days": MINIMUM_GAP_SECONDS // _DAY,
        "pairing": {
            "reports": measurement.reports,
            "current_reports": measurement.current_reports,
            "files": measurement.files,
            "reports_without_time": measurement.reports_without_time,
            "consecutive_pairs": measurement.consecutive_pairs,
            "removed": {name: measurement.removed[name] for name in REMOVALS},
            "measured": measurement.measured,
            "completed_by_recovery": measurement.completed_by_recovery,
        },
        "sources": {
            authority: _source(tally)
            for authority, tally in sorted(measurement.sources.items())
        },
        "books": {
            "searches": books["searches"],
            "identified": books["identified"],
            "identified_lost_source": books["identified_lost_source"],
            "identified_lost_source_not_listed": books[
                "identified_lost_source_not_listed"
            ],
            "identified_nothing": books["identified_nothing"],
            "identified_nothing_every_match_not_listed": books[
                "identified_nothing_every_match_not_listed"
            ],
            "identified_nothing_source_failed": books[
                "identified_nothing_source_failed"
            ],
        },
        "recording_carry": {
            "pairs": sum(measurement.carry.values()),
            **{name: measurement.carry[name] for name in CARRY_OUTCOMES},
        },
    }


def main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    arguments = parser.parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    if not arguments.database.is_file():
        raise SystemExit("--database names no application database")
    connection = _open_read_only(arguments.database)
    try:
        measurement = measure(connection)
    except (sqlite3.Error, ValueError) as error:
        raise SystemExit(
            "--database is not an application store this checkout can read"
        ) from error
    finally:
        connection.close()
    output.write(
        json.dumps(assemble_report(measurement), sort_keys=True, indent=1) + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
