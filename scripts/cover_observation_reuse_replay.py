"""Aggregate-only replay of #2277's picture-by-picture cover observations.

A workbench instrument, deliberately not part of the installed product: a
maintainer runs it by hand, offline, against COPIES of a deployment's
``reviewer-answers.sqlite`` and ``application.sqlite3`` that a build before
#2277 left. It opens both read-only and writes to neither. It prints one
``cover-observation-reuse-replay-v1`` JSON document to stdout.

The reviewers are the engines and models the stored comparisons name, each
with the profile this build gives it. An answer kept for a whole set is
attributed to the reviewer whose key, worked out again from the pictures it
names, is the key it was kept under, as the product does (ADR-0112):

- ``pictures_sent_before``: the pictures the attributed answers held, one
  request each, as the build before #2277 sent them;
- ``pictures_sent_after``: the distinct pictures among them for each
  reviewer, each sent once the first time it was seen;
- ``unattributed_rows``: kept cover answers no reviewer's key matches, or
  that do not read as one;
- ``comparisons_checked``: current comparisons holding a current observation
  report from an attributed reviewer;
- ``reports_refused``: those whose report, with each picture's labels taken
  from its answer as this build would take them, the cover policy's own
  observation check refuses, expected to be 0. No other part of the policy
  reads a report: ``tests/unit/test_cover_packets.py`` proves that no label
  moves a decision.

The output is aggregate-only by construction: every string in it is a key
written in this file and every other value a count; anything else raises
before a byte is written.

Usage:
    uv run python scripts/cover_observation_reuse_replay.py \
        --answers /copy/reviewer-answers.sqlite \
        --database /copy/application.sqlite3
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Final, TextIO
from urllib.parse import quote

from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
)
from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)
from mechanical_librarian.application.cover_observation import (
    CURRENT_CONTRACT,
    SCHEMA_VERSION,
    KeptCoverObservations,
    cover_observation_answer_key,
)
from mechanical_librarian.application.cover_policy import _observation_rows
from mechanical_librarian.application.reviewer_answers import ReviewerAnswerTask
from mechanical_librarian.application.reviewer_contracts import (
    lab_profile,
    openrouter_cover_profile,
)

REPLAY_SCHEMA: Final = "cover-observation-reuse-replay-v1"
_VOCABULARY: Final = frozenset(
    {
        "comparisons_checked",
        "reports_refused",
        "pictures_sent_after",
        "pictures_sent_before",
        "schema",
        "unattributed_rows",
        REPLAY_SCHEMA,
    }
)
_REVIEWERS = (
    "SELECT DISTINCT json_extract(document,'$.reviewer_engine'),"
    "json_extract(document,'$.reviewer_model') FROM cover_considerations "
    "WHERE json_type(document,'$.reviewer_engine')='text' "
    "AND json_type(document,'$.reviewer_model')='text'"
)
_CURRENT = (
    "SELECT considerations.document FROM current_cover_considerations current "
    "JOIN cover_considerations considerations USING(consideration_id)"
)

Reviewer = tuple[str, str, bytes]


class Refusal(Exception):
    """The replay stops with a closed message and writes nothing."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _ReadOnly:
    """The kept answers as the product reads them; a refused one is left in
    the copy rather than deleted."""

    def __init__(self, store: SQLiteReviewerAnswerStore) -> None:
        self._store = store

    def get(self, task: ReviewerAnswerTask, key: str) -> str | None:
        return self._store.get(task, key)

    def put(self, task: ReviewerAnswerTask, key: str, document: str) -> None:
        raise AssertionError("the replay keeps nothing")

    def discard(self, task: ReviewerAnswerTask, key: str, document: str) -> None:
        return None

    def kept(self, task: ReviewerAnswerTask) -> Iterator[tuple[int, str, str]]:
        return self._store.kept(task)


def _read_only(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise Refusal("database unreadable")
    absolute = quote(os.fsencode(path.absolute()), safe="/")
    try:
        return sqlite3.connect(f"file:{absolute}?mode=ro", uri=True)
    except sqlite3.Error:
        raise Refusal("database unreadable") from None


def reviewers(connection: sqlite3.Connection) -> list[Reviewer]:
    """Each engine and model a comparison names, with this build's profile."""
    found = []
    for engine, model in connection.execute(_REVIEWERS):
        try:
            profile = (
                openrouter_cover_profile(model)
                if engine == "openrouter"
                else lab_profile(engine, model, "cover_observation")
            )
        except ValueError:
            continue
        found.append((engine, model, profile))
    return sorted(found)


def _pictures(document: str) -> tuple[str, ...] | None:
    try:
        observations = json.loads(document)["observations"]
        pictures = tuple(item["candidate_reference"] for item in observations)
    except (KeyError, TypeError, ValueError):
        return None
    if any(type(picture) is not str for picture in pictures):
        return None
    return pictures


def sent(answers: sqlite3.Connection, known: list[Reviewer]) -> tuple[int, int, int]:
    """The pictures attributed answers held, the distinct pictures across
    them, and the kept cover answers attributed to no reviewer."""
    before = 0
    after: set[tuple[Reviewer, str]] = set()
    attributed = 0
    for _stored_at_us, key, document in SQLiteReviewerAnswerStore(answers).kept(
        "cover_observation"
    ):
        pictures = _pictures(document)
        reviewer = (
            None
            if pictures is None
            else next(
                (
                    value
                    for value in known
                    if key == cover_observation_answer_key(pictures, *value)
                ),
                None,
            )
        )
        if reviewer is None or pictures is None:
            continue
        attributed += 1
        before += len(pictures)
        after.update((reviewer, picture) for picture in pictures)
    (rows,) = answers.execute(
        "SELECT count(*) FROM reviewer_answers WHERE task='cover_observation'"
    ).fetchone()
    return before, len(after), rows - attributed


def decisions(
    database: sqlite3.Connection,
    kept: KeptCoverObservations,
    known: list[Reviewer],
) -> tuple[int, int]:
    """The current comparisons checked, and those whose report with each
    picture's labels as this build takes them the policy refuses."""
    by_name = {(engine, model): profile for engine, model, profile in known}
    checked = changed = 0
    for (row,) in database.execute(_CURRENT):
        value = json.loads(row)
        profile = by_name.get(
            (value.get("reviewer_engine"), value.get("reviewer_model"))
        )
        if profile is None or type(value.get("observation_document")) is not str:
            continue
        report = json.loads(value["observation_document"])
        if report.get("schema_version") != SCHEMA_VERSION:
            continue
        packet = json.loads(value["packet_document"])
        candidates = packet["candidates"]
        digest_of = {
            candidate["reference"]: candidate["transport_sha256"]
            for candidate in candidates
        }
        found = kept.find(
            tuple(digest_of.values()),
            value["reviewer_engine"],
            value["reviewer_model"],
            profile,
            CURRENT_CONTRACT,
        )
        for observation in report["observations"]:
            labels = found.get(digest_of[observation["candidate_reference"]])
            if labels is not None:
                observation.update(
                    {name: labels[0][name] for name in CURRENT_CONTRACT.names}
                )
        checked += 1
        try:
            _observation_rows(
                canonical_json(report),
                packet["packet_reference"],
                candidates,
                tuple(digest_of),
                profile,
            )
        except ValueError:
            changed += 1
    return checked, changed


def replay(
    answers: sqlite3.Connection, database: sqlite3.Connection
) -> dict[str, object]:
    try:
        known = reviewers(database)
        before, after, unattributed = sent(answers, known)
        checked, changed = decisions(
            database,
            KeptCoverObservations(_ReadOnly(SQLiteReviewerAnswerStore(answers))),
            known,
        )
    except sqlite3.Error:
        raise Refusal("database unreadable") from None
    document: dict[str, object] = {
        "schema": REPLAY_SCHEMA,
        "pictures_sent_before": before,
        "pictures_sent_after": after,
        "unattributed_rows": unattributed,
        "comparisons_checked": checked,
        "reports_refused": changed,
    }
    require_aggregate(document)
    return document


def require_aggregate(value: object) -> None:
    """Raise unless every string is in the closed vocabulary and every other
    leaf a count."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key not in _VOCABULARY:
                raise Refusal("output holds a string outside the vocabulary")
            require_aggregate(item)
    elif isinstance(value, str):
        if value not in _VOCABULARY:
            raise Refusal("output holds a string outside the vocabulary")
    elif type(value) is not int or value < 0:
        raise Refusal("output holds a value that is not a count")


def run(answers: Path, database: Path) -> dict[str, object]:
    answers_connection = _read_only(answers)
    try:
        database_connection = _read_only(database)
        try:
            return replay(answers_connection, database_connection)
        finally:
            database_connection.close()
    finally:
        answers_connection.close()


def main(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--answers", required=True, type=Path)
    parser.add_argument("--database", required=True, type=Path)
    arguments = parser.parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    try:
        document = run(arguments.answers, arguments.database)
    except Refusal as refusal:
        errors.write(f"cover-observation-reuse-replay: {refusal.message}\n")
        return 2
    except Exception:  # A surprising store: no traceback, no value.
        errors.write("cover-observation-reuse-replay: replay failed\n")
        return 2
    output.write(json.dumps(document, indent=1, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
