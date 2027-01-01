"""Replay the one-proven-record fill rule over one application database (#1311).

A workbench instrument, not part of the installed product. ADR-0070's
Amendment 1 lets one record proven to be the book fill an empty series,
description or genre list, where main also asked that no other selected
record leave the book unproved. This script shows what that changes in a
real library: every field the new rule newly fills, and every field where it
stops filling or fills a different value.

Two runs, one comparison. Main's rule and this one cannot both be imported in
one process: they are the same modules at two commits, and the "before" must
be main's own code, never a re-implementation of it here. So ``emit`` runs
from a checkout of either build and writes that build's verdicts to a new
private file, and ``compare``, from this pull request's checkout, reads one
file from each build and prints the aggregates. The script imports nothing
that only one build has (it asks whether ``domain/proven_record.py`` exists
to say which rule its build holds), so the same file runs under both.

``emit`` opens the database read-only, writes nothing to it and contacts no
source. For every current case it reads the stored metadata report with the
running build's report parser; a report on any other schema is counted as
not replayed, never upgraded. Each report goes through the seams the product
uses: ``evaluate_report`` and ``compile_rich_metadata_preview`` under one
measuring policy, which is the built-in policy with Series set to
``source_order``, Description to ``safe_plain_text`` and Genres to
``fill_empty``, each Automatic, so the counts are what the rule would fill
with those fields on, whatever the library's own policy says. Then
``rich_fields_left_to_owner``, the routing a stored outcome reads, says which
projected values Automatic leaves to the owner instead of writing: an
audiobook whose recording identity does not decide, or an AZW3 or MOBI file. The adviser's texts are
``DescriptionAdviceInput.from_report`` with the default cleanup. For each
work and each of ``series``, ``description_fill`` and ``genres`` the file
holds the preview's outcome and reason, the reason the field is left to the
owner if it is, a digest and the value projected, whether the field is empty
now, and each source record that states a value for it (provider, record
title, whether it states the projected value). It also records the build's
rule, derived version and git commit, and the book's title and authors, so
it is as private as the detail file.

``compare`` refuses two files that read different database bytes, a
``--before`` that is not main's rule at derived version 74 (main at
691dddf2) or whose checkout has changed code, or an ``--after`` that is not this checkout's build. It prints
counts only: both builds' derived versions and commits, and whether the
``--after`` checkout has changed code; reports read,
replayed and not replayed; per medium and field, over fields empty now, the
fields newly filled, no longer filled, filled both times with the same
value, filled both times with a different value and still not filled, read
twice: ``automatic`` (written by Automatic, the headline, with the
audiobooks alone again under ``audiobook_automatic`` for F46) and
``projected`` (projected by the preview, written or left to the owner); why
each build left projected values to the owner; any field already set whose
verdict changed (the rule should leave none); each build's refusal reasons
for an empty field it did not fill; and the adviser's texts before and
after. Every string in that output is a key written here, a medium, a field,
a reason code (any other reason is counted as ``unlisted_reason``) or a
commit; anything else raises before a byte is written.

Names leave the script only through the emitted files and ``--detail PATH``:
a new owner-only file (an existing path is refused) holding, for a by-hand
check, up to 40 newly written series, 20 newly written descriptions and 20
newly written genre lists (a seeded random sample, the same every run, with
the totals), and every field Automatic no longer writes, writes with a
different value, or that was already set and changed, uncapped. Keep the
emitted files and the detail file private, and delete them when the check is
done.

The database must be one both builds read: reports at ``metadata-report-v95``.
Every build from derived version 60 (41f4561e) to 74 (main) writes them, so a
copy from any of those builds replays on both without upgrading anything. A
copy from an older build holds older reports, and each emit's summary shows
at once that they were all ``schema_unsupported``. No offline step makes v95
reports from older ones: a regeneration drops every report, and only
preparation, reading each library again, makes them anew. So an older copy
needs the service itself on a current build first, which is the owner's own
call and is never needed just for this replay. Do not start a second
instance on a copied ``/data`` to prepare it: it would use the live write
consents against the same Audiobookshelf.

The application database is ``/data/application.sqlite3`` inside the
container's ``/data`` volume (docs/operations/backups-and-recovery.md). From
a checkout of this pull request beside ``compose.yaml``, with main checked
out at 691dddf2 beside it at ``../ml-main``:

    git worktree add ../ml-main 691dddf2   # or: git -C ../ml-main checkout 691dddf2
    docker compose stop mechanical-librarian
    mkdir -p ~/ml-replay && chmod 700 ~/ml-replay
    docker compose cp mechanical-librarian:/data/application.sqlite3 \\
        ~/ml-replay/application.sqlite3
    docker compose start mechanical-librarian
    (cd ../ml-main && uv sync && uv run python \\
        "$OLDPWD/scripts/empty_field_fill_replay.py" emit \\
        --database ~/ml-replay/application.sqlite3 \\
        --output ~/ml-replay/main.json)
    uv sync
    uv run python scripts/empty_field_fill_replay.py emit \\
        --database ~/ml-replay/application.sqlite3 \\
        --output ~/ml-replay/pr.json
    uv run python scripts/empty_field_fill_replay.py compare \\
        --before ~/ml-replay/main.json --after ~/ml-replay/pr.json \\
        --detail ~/ml-replay/detail.json

Exit status 2 means the database is missing, unreadable or not an
application database, an output or detail path already exists, or the files
do not belong together.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import importlib.util
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, TextIO, cast
from urllib.parse import quote

from mechanical_librarian.domain.description_advice import (
    DescriptionAdviceInput,
    DescriptionPreferences,
)
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    REPORT_SCHEMA,
    ClaimKind,
    FieldState,
    MetadataReport,
    ProviderCandidate,
    ProviderObservation,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import (
    MEDIA_KINDS,
    evaluate_report,
    level_identity_inputs,
)
from mechanical_librarian.domain.rich_metadata_preview import (
    compile_rich_metadata_preview,
)
from mechanical_librarian.domain.shadow_outcome import (
    _REASON_CODES,
    rich_fields_left_to_owner,
)

SCHEMA: Final = "empty-field-fill-replay-v1"
EMISSION_SCHEMA: Final = SCHEMA + "-emission"
DETAIL_SCHEMA: Final = SCHEMA + "-detail"
BEFORE_RULE: Final = "selected_records_prove"
AFTER_RULE: Final = "one_proven_record"
_RULE_MODULE: Final = "mechanical_librarian.domain.proven_record"
FIELDS: Final = ("series", "description_fill", "genres")
CHANGES: Final = (
    "newly_filled",
    "no_longer_filled",
    "filled_same_value",
    "filled_different_value",
    "still_not_filled",
)
NOT_REPLAYED: Final = ("schema_unsupported", "replay_failed")
# What a filled field means: written by Automatic, or projected by the
# preview whether Automatic writes it or leaves it to the owner.
READINGS: Final = ("automatic", "projected")
# Main's build at 691dddf2, the "before" this replay measures against.
MAIN_DERIVED_VERSION: Final = 74
_COMMIT: Final = re.compile(r"^[0-9a-f]{40}$")
_COMMIT_KEYS: Final = frozenset({"commit_before", "commit_after"})
# Newly filled fields sampled for the by-hand check; every other list is
# written whole. The seed makes the sample the same on every run.
SAMPLE_SIZES: Final = {"series": 40, "description_fill": 20, "genres": 20}
SEED: Final = 1311
_FILL_OPTIONS: Final = {
    "series": "source_order",
    "description_fill": "safe_plain_text",
    "genres": "fill_empty",
}
_CLAIM_KINDS: Final = {
    "series": ClaimKind.SERIES,
    "description_fill": ClaimKind.DESCRIPTION,
    "genres": ClaimKind.GENRE,
}
_EMPTY_STATES: Final = frozenset(
    {
        TargetFieldState.MISSING.value,
        TargetFieldState.NULL.value,
        TargetFieldState.EMPTY.value,
    }
)
_REQUIRED_TABLES: Final = frozenset(
    {"metadata_reports", "review_cases", "current_review_packages"}
)
_CURRENT_REPORTS_SQL: Final = (
    "SELECT mr.document FROM review_cases rc "
    "JOIN metadata_reports mr ON mr.report_id=rc.report_id "
    "WHERE rc.review_case_id IN (SELECT review_case_id FROM current_review_packages "
    "WHERE review_case_id IS NOT NULL) ORDER BY rc.review_case_id"
)
_NO_REASON: Final = "no_reason"
_UNLISTED_REASON: Final = "unlisted_reason"
# Every key the aggregate writes; with the closed vocabularies, the only
# strings it may hold.
_KEYS: Final = frozenset(
    {
        "schema",
        "report_schema",
        "derived_version_before",
        "derived_version_after",
        "commit_before",
        "commit_after",
        "source_changed_after",
        "audiobook_automatic",
        "left_to_owner_before",
        "left_to_owner_after",
        *READINGS,
        "reports",
        "read",
        "replayed",
        "not_replayed",
        "before",
        "after",
        "replayed_by_one_build_only",
        "fields",
        "target_held_changed",
        "refusals_before",
        "refusals_after",
        "advice_texts",
        "works_with_texts_before",
        "works_with_texts_after",
        "works_more_texts",
        "works_fewer_texts",
        "detail_written",
    }
)


class Refusal(Exception):
    """A fixed refusal; the message never carries a path or a value."""


def this_rule() -> str:
    """Which fill rule the running build holds."""
    return AFTER_RULE if importlib.util.find_spec(_RULE_MODULE) else BEFORE_RULE


def _reason_codes() -> frozenset[str]:
    codes = set(_REASON_CODES)
    if this_rule() == AFTER_RULE:
        module = importlib.import_module(_RULE_MODULE)
        codes.update(cast("tuple[str, ...]", module.REFUSAL_PRECEDENCE))
    return frozenset(codes | {_NO_REASON, _UNLISTED_REASON})


def vocabulary() -> frozenset[str]:
    """Every string the aggregate may hold."""
    return (
        _KEYS
        | {SCHEMA, REPORT_SCHEMA}
        | set(FIELDS)
        | set(MEDIA_KINDS)
        | set(CHANGES)
        | set(NOT_REPLAYED)
        | _reason_codes()
    )


def require_aggregate(value: object, words: frozenset[str] | None = None) -> None:
    """Raise unless every string is in the closed vocabulary and every other
    leaf a count or a flag."""
    words = vocabulary() if words is None else words
    if isinstance(value, dict):
        for key, item in value.items():
            if key not in words:
                raise Refusal("output holds a string outside the vocabulary")
            if key in _COMMIT_KEYS and (
                item is None or (isinstance(item, str) and _COMMIT.match(item))
            ):
                continue
            require_aggregate(item, words)
    elif isinstance(value, str):
        if value not in words:
            raise Refusal("output holds a string outside the vocabulary")
    elif type(value) is not bool and (type(value) is not int or value < 0):
        raise Refusal("output holds a value that is not a count")


# ------------------------------------------------------------------ emit


@dataclass(slots=True)
class Emission:
    """One build's verdicts over one database."""

    read: int = 0
    not_replayed: Counter[str] = field(default_factory=Counter)
    works: dict[str, dict[str, object]] = field(default_factory=dict)
    _policies: dict[str, ResolvedMetadataPolicy] = field(default_factory=dict)

    def policy(self, library: str) -> ResolvedMetadataPolicy:
        if library not in self._policies:
            builtin = MetadataPolicyProfile.builtin()
            options = dict(builtin.options) | _FILL_OPTIONS
            destinations = dict(builtin.destinations) | dict.fromkeys(
                FIELDS, "automatic"
            )
            self._policies[library] = resolve_policy(
                MetadataPolicyProfile.create(
                    "Empty field fill replay", options, destinations
                ),
                library,
            )
        return self._policies[library]


def open_database(path: Path) -> sqlite3.Connection:
    """The application database, opened read-only, or a refusal."""
    if not path.is_file():
        raise Refusal("database not found")
    absolute = quote(str(path.absolute()), safe="/")
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(f"file:{absolute}?mode=ro", uri=True)
        connection.execute("PRAGMA query_only=ON")
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    except sqlite3.Error:
        if connection is not None:
            connection.close()
        raise Refusal("database unreadable") from None
    if not _REQUIRED_TABLES <= tables:
        connection.close()
        raise Refusal("not an application database")
    return connection


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def parse_report(text: str) -> MetadataReport | None:
    """The report under the running build's parser; ``None`` for any other
    schema."""
    document = json.loads(text)
    if not isinstance(document, dict) or document.get("schema_version") != (
        REPORT_SCHEMA
    ):
        return None
    return MetadataReport.from_json(text)


def _plain(value: object) -> object:
    """A JSON value: tuples as lists, dataclasses as their fields."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _plain(dataclasses.asdict(value))
    if isinstance(value, tuple | list):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, TargetFieldState):
        return value.value
    return value


def _digest(value: object) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def _fold(text: str) -> str:
    return " ".join(text.split()).casefold()


def _value_keys(name: str, value: object) -> set[str]:
    """The folded texts a record's claim must state to state ``value``."""
    if value is None:
        return set()
    if name == "description_fill":
        return {_fold(value)} if isinstance(value, str) else set()
    if not isinstance(value, list):
        return set()
    if name == "series":
        return {
            _fold(item["name"])
            for item in value
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }
    return {_fold(item) for item in value if isinstance(item, str)}


def _records(
    report: MetadataReport, name: str, value: object
) -> list[dict[str, object]]:
    """Each live record stating a value for the field, and whether it states
    the projected one."""
    kind = _CLAIM_KINDS[name]
    keys = _value_keys(name, value)
    found: list[dict[str, object]] = []
    provider: ProviderObservation
    candidate: ProviderCandidate
    for provider in report.providers:
        for candidate in provider.candidates:
            stated = {
                _fold(claim.value)
                for claim in candidate.claims
                if claim.kind is kind
                and claim.state is FieldState.VALID
                and type(claim.value) is str
            }
            if stated:
                found.append(
                    {
                        "provider": provider.provider,
                        "title": level_identity_inputs(report, candidate).record_title,
                        "states_value": bool(stated & keys),
                    }
                )
    return found


def _target_value(report: MetadataReport, destination: TargetDestination) -> object:
    return _plain(
        next(
            target.value
            for target in report.target.fields
            if target.destination is destination
        )
    )


def _advice_texts(report: MetadataReport) -> int:
    try:
        advice = DescriptionAdviceInput.from_report(report, DescriptionPreferences())
    except ValueError:  # No text, or an audiobook the recording does not admit.
        return 0
    return len(advice.descriptions)


def _work(report: MetadataReport, emission: Emission) -> dict[str, object]:
    policy = emission.policy(report.target.library)
    proposal = evaluate_report(report, policy.resolved_id, dict(policy.destinations))
    # Both read genres through the shipped list (#1347).
    preview = compile_rich_metadata_preview(
        policy, report, proposal, starter_genre_list()
    )
    left = rich_fields_left_to_owner(preview, policy, report, proposal)
    fields: dict[str, object] = {}
    for preview_field in preview.fields:
        if preview_field.field not in FIELDS:
            continue
        projected = preview_field.outcome == "projected"
        value = _plain(preview_field.desired_value) if projected else None
        fields[preview_field.field] = {
            "outcome": preview_field.outcome,
            "reason": preview_field.reason,
            "left_to_owner": left.get(preview_field.field) if projected else None,
            "target_empty": preview_field.target_state in _EMPTY_STATES,
            "digest": _digest(value) if projected else None,
            "value": value,
            "records": _records(report, preview_field.field, value),
        }
    return {
        "medium": proposal.media_kind,
        "title": _target_value(report, TargetDestination.TITLE),
        "authors": _target_value(report, TargetDestination.AUTHORS),
        "advice_texts": _advice_texts(report),
        "fields": fields,
    }


def emit_report(text: str, emission: Emission) -> None:
    """Read one current case's stored report into the emission."""
    emission.read += 1
    try:
        report = parse_report(text)
        if report is None:
            emission.not_replayed["schema_unsupported"] += 1
            return
        work = _work(report, emission)
    except Exception:
        emission.not_replayed["replay_failed"] += 1
        return
    target = report.target
    emission.works[json.dumps([target.connection, target.library, target.item])] = work


def build_commit() -> tuple[str | None, bool]:
    """The git commit of the checkout the running package comes from, and
    whether that checkout has changes; ``None`` outside a git checkout."""
    import mechanical_librarian

    folder = Path(mechanical_librarian.__file__).parent
    try:
        commit = subprocess.run(
            ["git", "-C", str(folder), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        changed = subprocess.run(
            ["git", "-C", str(folder), "status", "--porcelain", "--", "."],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None, False
    return (commit, bool(changed)) if _COMMIT.match(commit) else (None, False)


def emit(database: Path) -> dict[str, object]:
    """This build's emission over one database."""
    from mechanical_librarian.adapters.persistence import schema

    connection = open_database(database)
    try:
        digest = _file_digest(database)
        try:
            rows = connection.execute(_CURRENT_REPORTS_SQL).fetchall()
        except sqlite3.Error:
            raise Refusal("not an application database") from None
    finally:
        connection.close()
    commit, changed = build_commit()
    emission = Emission()
    for (text,) in rows:
        emit_report(cast("str", text), emission)
    return {
        "schema": EMISSION_SCHEMA,
        "rule": this_rule(),
        "report_schema": REPORT_SCHEMA,
        "derived_version": schema.DERIVED_VERSION,
        "commit": commit,
        "source_changed": changed,
        "database_sha256": digest,
        "reports": {
            "read": emission.read,
            "not_replayed": {
                reason: emission.not_replayed[reason] for reason in NOT_REPLAYED
            },
        },
        "works": emission.works,
    }


# --------------------------------------------------------------- compare


def _load(path: Path) -> dict[str, object]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Refusal("an emission file is unreadable") from None
    if not isinstance(document, dict) or document.get("schema") != EMISSION_SCHEMA:
        raise Refusal("an emission file is not this script's")
    return document


def _filled(value: Mapping[str, object], reading: str) -> bool:
    """Whether a field is filled: projected, and for ``automatic`` also not
    left to the owner by the product's routing (``rich_fields_left_to_owner``)."""
    return value["outcome"] == "projected" and (
        reading == "projected" or value["left_to_owner"] is None
    )


def _change(
    before: Mapping[str, object], after: Mapping[str, object], reading: str
) -> str:
    filled_before, filled_after = _filled(before, reading), _filled(after, reading)
    if filled_before and filled_after:
        same = before["digest"] == after["digest"]
        return "filled_same_value" if same else "filled_different_value"
    if filled_after:
        return "newly_filled"
    return "no_longer_filled" if filled_before else "still_not_filled"


def _reason(value: object, codes: frozenset[str]) -> str:
    if value is None:
        return _NO_REASON
    return value if isinstance(value, str) and value in codes else _UNLISTED_REASON


def _entry(
    work: Mapping[str, object],
    name: str,
    before: Mapping[str, object],
    after: Mapping[str, object],
) -> dict[str, object]:
    return {
        "medium": work["medium"],
        "title": work["title"],
        "authors": work["authors"],
        "field": name,
        "before": before["value"],
        "after": after["value"],
        "before_outcome": before["outcome"],
        "before_reason": before["reason"],
        "before_left_to_owner": before["left_to_owner"],
        "after_outcome": after["outcome"],
        "after_reason": after["reason"],
        "after_left_to_owner": after["left_to_owner"],
        "records_before": before["records"],
        "records_after": after["records"],
    }


def sample(entries: list[dict[str, object]], size: int) -> dict[str, object]:
    """Up to ``size`` entries, a seeded random choice past it, with the total."""
    chosen = (
        entries if len(entries) <= size else random.Random(SEED).sample(entries, size)  # noqa: S311 - a sample
    )
    return {"total": len(entries), "sample": chosen}


def _counters() -> dict[str, dict[str, Counter[str]]]:
    return {medium: {name: Counter() for name in FIELDS} for medium in MEDIA_KINDS}


_SIDES: Final = ("before", "after")
# The detail's lists, read as Automatic writes; only the first is sampled.
_DETAIL_CHANGES: Final = (
    "newly_filled",
    "no_longer_filled",
    "filled_different_value",
    "target_held_changed",
)


@dataclass(slots=True)
class Comparison:
    fields: dict[str, dict[str, dict[str, Counter[str]]]] = field(
        default_factory=lambda: {reading: _counters() for reading in READINGS}
    )
    held: dict[str, Counter[str]] = field(
        default_factory=lambda: {medium: Counter() for medium in MEDIA_KINDS}
    )
    refusals: dict[str, dict[str, dict[str, Counter[str]]]] = field(
        default_factory=lambda: {side: _counters() for side in _SIDES}
    )
    left: dict[str, dict[str, dict[str, Counter[str]]]] = field(
        default_factory=lambda: {side: _counters() for side in _SIDES}
    )
    advice: dict[str, Counter[str]] = field(
        default_factory=lambda: {medium: Counter() for medium in MEDIA_KINDS}
    )
    entries: dict[str, dict[str, list[dict[str, object]]]] = field(
        default_factory=lambda: {
            change: {name: [] for name in FIELDS} for change in _DETAIL_CHANGES
        }
    )


def _compare_work(
    before: Mapping[str, object],
    after: Mapping[str, object],
    comparison: Comparison,
    codes: frozenset[str],
) -> None:
    medium = cast("str", after["medium"])
    if medium not in MEDIA_KINDS or before["medium"] != medium:
        raise Refusal("the files disagree about a work")
    before_fields = cast("Mapping[str, Mapping[str, object]]", before["fields"])
    after_fields = cast("Mapping[str, Mapping[str, object]]", after["fields"])
    for name in FIELDS:
        then, now = before_fields[name], after_fields[name]
        if not now["target_empty"]:
            if (then["outcome"], then["digest"], then["left_to_owner"]) != (
                now["outcome"],
                now["digest"],
                now["left_to_owner"],
            ):
                comparison.held[medium][name] += 1
                comparison.entries["target_held_changed"][name].append(
                    _entry(after, name, then, now)
                )
            continue
        for reading in READINGS:
            change = _change(then, now, reading)
            comparison.fields[reading][medium][name][change] += 1
            if reading == "automatic" and change in comparison.entries:
                comparison.entries[change][name].append(_entry(after, name, then, now))
        for side, value in (("before", then), ("after", now)):
            if value["outcome"] == "abstain":
                reason = _reason(value["reason"], codes)
                comparison.refusals[side][medium][name][reason] += 1
            elif value["outcome"] == "projected" and value["left_to_owner"]:
                reason = _reason(value["left_to_owner"], codes)
                comparison.left[side][medium][name][reason] += 1
    texts_before = cast("int", before["advice_texts"])
    texts_after = cast("int", after["advice_texts"])
    advice = comparison.advice[medium]
    advice["before"] += texts_before
    advice["after"] += texts_after
    advice["works_with_texts_before"] += texts_before > 0
    advice["works_with_texts_after"] += texts_after > 0
    advice["works_more_texts"] += texts_after > texts_before
    advice["works_fewer_texts"] += texts_after < texts_before


def _require_builds(before: Mapping[str, object], after: Mapping[str, object]) -> None:
    from mechanical_librarian.adapters.persistence import schema

    if this_rule() != AFTER_RULE:
        raise Refusal("compare runs from the pull request's checkout")
    if before.get("rule") != BEFORE_RULE or after.get("rule") != AFTER_RULE:
        raise Refusal(
            "--before must come from main's build and --after from this one's"
        )
    if before.get("derived_version") != MAIN_DERIVED_VERSION:
        raise Refusal(
            f"--before is not from main's build at derived version "
            f"{MAIN_DERIVED_VERSION}"
        )
    if before.get("source_changed") is not False:
        raise Refusal("--before comes from a main checkout with changed code")
    if (
        after.get("derived_version") != schema.DERIVED_VERSION
        or after.get("commit") != build_commit()[0]
    ):
        raise Refusal("--after is not from this checkout's build")
    if before.get("database_sha256") != after.get("database_sha256"):
        raise Refusal("the files read different databases")
    if before.get("report_schema") != after.get("report_schema"):
        raise Refusal("the builds read different report schemas")


def _by_field(
    counts: Mapping[str, Mapping[str, Counter[str]]],
) -> dict[str, dict[str, dict[str, int]]]:
    return {
        medium: {name: dict(sorted(counts[medium][name].items())) for name in FIELDS}
        for medium in MEDIA_KINDS
    }


def compare(
    before: Mapping[str, object], after: Mapping[str, object]
) -> tuple[dict[str, object], Comparison]:
    """The aggregate document and the private entries behind it."""
    _require_builds(before, after)
    codes = _reason_codes()
    works_before = cast("Mapping[str, Mapping[str, object]]", before["works"])
    works_after = cast("Mapping[str, Mapping[str, object]]", after["works"])
    comparison = Comparison()
    for key in sorted(works_before.keys() & works_after.keys()):
        _compare_work(works_before[key], works_after[key], comparison, codes)
    reports_before = cast("Mapping[str, object]", before["reports"])
    reports_after = cast("Mapping[str, object]", after["reports"])

    def changes(reading: str, medium: str, name: str) -> dict[str, int]:
        counts = comparison.fields[reading][medium][name]
        return {change: counts[change] for change in CHANGES}

    document: dict[str, object] = {
        "schema": SCHEMA,
        "report_schema": after["report_schema"],
        "derived_version_before": before["derived_version"],
        "derived_version_after": after["derived_version"],
        "commit_before": before.get("commit"),
        "commit_after": after.get("commit"),
        "source_changed_after": after.get("source_changed") is True,
        "reports": {
            "read": reports_after["read"],
            "replayed": len(works_before.keys() & works_after.keys()),
            "not_replayed": {
                "before": reports_before["not_replayed"],
                "after": reports_after["not_replayed"],
            },
            "replayed_by_one_build_only": len(works_before.keys() ^ works_after.keys()),
        },
        # The headline: what Automatic writes, audiobooks apart (F46).
        "audiobook_automatic": {
            name: changes("automatic", "audiobook", name) for name in FIELDS
        },
        "fields": {
            medium: {
                name: {reading: changes(reading, medium, name) for reading in READINGS}
                for name in FIELDS
            }
            | {
                "target_held_changed": {
                    name: comparison.held[medium][name] for name in FIELDS
                }
            }
            for medium in MEDIA_KINDS
        },
        **{
            f"left_to_owner_{side}": _by_field(comparison.left[side]) for side in _SIDES
        },
        **{f"refusals_{side}": _by_field(comparison.refusals[side]) for side in _SIDES},
        "advice_texts": {
            medium: {
                key: comparison.advice[medium][key]
                for key in (
                    "before",
                    "after",
                    "works_with_texts_before",
                    "works_with_texts_after",
                    "works_more_texts",
                    "works_fewer_texts",
                )
            }
            for medium in MEDIA_KINDS
        },
    }
    return document, comparison


def detail_document(comparison: Comparison) -> dict[str, object]:
    """The private detail: newly written fields sampled, every other change whole."""
    newly = comparison.entries["newly_filled"]
    return {
        "schema": DETAIL_SCHEMA,
        "seed": SEED,
        "newly_filled": {
            name: sample(newly[name], SAMPLE_SIZES[name]) for name in FIELDS
        },
        **{
            change: {
                name: {
                    "total": len(comparison.entries[change][name]),
                    "entries": comparison.entries[change][name],
                }
                for name in FIELDS
            }
            for change in _DETAIL_CHANGES[1:]
        },
    }


# ------------------------------------------------------------------ files


def _refuse_existing(path: Path, label: str) -> None:
    if path.exists() or path.is_symlink():
        raise Refusal(f"{label} path already exists")


def write_private(path: Path, document: object, label: str) -> None:
    """Create an owner-only file; an existing path is never replaced."""
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise Refusal(f"{label} path already exists") from None
    except OSError:
        raise Refusal(f"{label} path cannot be created") from None
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(document, indent=1, ensure_ascii=False) + "\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Measure what one proven record filling an empty series, "
            "description or genre list changes in a copy of the Mechanical "
            "Librarian application database. 'emit' reads the copy without "
            "changing it and writes this build's verdicts to a new private "
            "file; run it from main's checkout and from the pull request's. "
            "'compare' reads both files and prints counts only. Nothing is "
            "sent anywhere."
        ),
        epilog="See this script's module docstring for the steps.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    emit_command = commands.add_parser("emit", help="write this build's verdicts")
    emit_command.add_argument(
        "--database",
        required=True,
        type=Path,
        help="a copy of application.sqlite3; opened read-only",
    )
    emit_command.add_argument(
        "--output",
        required=True,
        type=Path,
        help="a new private file for the verdicts; must not exist yet",
    )
    compare_command = commands.add_parser(
        "compare", help="count what changed between main's build and this one"
    )
    compare_command.add_argument("--before", required=True, type=Path)
    compare_command.add_argument("--after", required=True, type=Path)
    compare_command.add_argument(
        "--detail",
        type=Path,
        help=(
            "also write a private file naming a sample of the newly filled "
            "fields and the fields no longer filled or filled differently, "
            "for a by-hand check; the file must not exist yet"
        ),
    )
    return parser


def _run(arguments: argparse.Namespace, output: TextIO) -> None:
    if arguments.command == "emit":
        target = cast("Path", arguments.output)
        _refuse_existing(target, "output")
        emitted = emit(cast("Path", arguments.database))
        write_private(target, emitted, "output")
        reports = cast("dict[str, object]", emitted["reports"])
        summary: dict[str, object] = {
            "schema": SCHEMA,
            "report_schema": REPORT_SCHEMA,
            "reports": {
                "read": reports["read"],
                "replayed": len(cast("dict[str, object]", emitted["works"])),
                "not_replayed": {"after": reports["not_replayed"]}
                if this_rule() == AFTER_RULE
                else {"before": reports["not_replayed"]},
            },
        }
        require_aggregate(summary)
        output.write(json.dumps(summary, indent=1) + "\n")
        return
    detail = cast("Path | None", arguments.detail)
    if detail is not None:
        _refuse_existing(detail, "detail")
    document, comparison = compare(
        _load(cast("Path", arguments.before)), _load(cast("Path", arguments.after))
    )
    document["detail_written"] = detail is not None
    require_aggregate(document)
    if detail is not None:
        write_private(detail, detail_document(comparison), "detail")
    output.write(json.dumps(document, indent=1) + "\n")


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    arguments = _parser().parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    try:
        _run(arguments, output)
    except Refusal as refusal:
        errors.write(f"empty-field-fill-replay: {refusal}\n")
        return 2
    except Exception:  # A surprising file: no traceback, no value.
        errors.write("empty-field-fill-replay: replay failed\n")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
