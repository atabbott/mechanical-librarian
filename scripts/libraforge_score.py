"""Score a report-only run over the LibraForge benchmark library (#1882).

A workbench instrument, deliberately not part of the installed product. Run it
from the checkout the install was built from, against COPIES of the install's
application and catalogue databases taken after preparation finished, and the
benchmark's book list (``scripts/libraforge_benchmark.py fetch``). It opens the
copies read-only and writes nothing to them. The method is in
``docs/operations/libraforge-benchmark.md``.

Each listed book is matched to its Audiobookshelf item by its folder, which
the catalogue records as the item's path inside the media mount. A book the
benchmark could not confirm (no answer) is ``not_scored``. Every other book
gets one verdict, in this order:

``written_*``
    The current case holds at least one automatic decision of the active
    policy generation that applies a candidate: Mechanical Librarian would
    write it once consent is granted. Each applied alternative's evidence
    names the provider candidates it came from. ``written_right`` when every
    one of them is the answer's recording (its ASIN) or, for a candidate
    without an ASIN, the answer's book; ``written_wrong`` when any is another
    book; otherwise ``written_another_recording``: the right book under
    another ASIN, which the benchmark counts against the tool.
``held_*``
    No candidate is applied, and the case is in Attention for a field other
    than the cover (the benchmark scores no covers). The field's leading
    alternative is judged as above: ``held_right``, ``held_wrong``, or
    ``held_another_recording``; ``held_without_option`` when no held field
    offers a provider's value.
``nothing_written``
    Prepared, with nothing applied and nothing held.
``not_prepared``
    No current preparation result for the book's item, or no item at that
    path.

A candidate's book is the answer's when its title is the answer's title (or
one begins with the other at a word break) and it credits one of the answer's
authors, compared case- and accent-folded. These checks are a first pass:
the owner checks every wrong, another-recording and held-wrong verdict by
hand, from the hand-check list.

Standard output holds aggregates only: counts per verdict, the applied
fields behind each verdict, and the seconds from the first to the last
provider answer. Provider requests per book come from the cold-start report
over the same copies. The hand-check list (``--hand-check``) is a JSON file, mode 600 in a
700 folder outside the checkout, with each such book's path, the answer and
the candidates Mechanical Librarian would write or leads with.

Usage:
    uv run python scripts/libraforge_score.py \\
        --database /copy/application.sqlite3 \\
        --catalogue /copy/catalogue.sqlite3 \\
        --books ~/libraforge/benchmark-books.json \\
        --hand-check ~/libraforge/results/hand-check.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TextIO

from mechanical_librarian.adapters.persistence.review_sql import (
    _active_generation_automatic_sql,
)

# Direct execution puts scripts/ on sys.path; the test import resolves the
# siblings as the scripts namespace package.
try:
    from scripts import cold_start_report, libraforge_benchmark
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    import cold_start_report  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import libraforge_benchmark  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]

SCORE_SCHEMA = "libraforge-score-v1"
VERDICTS = (
    "written_right",
    "written_another_recording",
    "written_wrong",
    "held_right",
    "held_another_recording",
    "held_wrong",
    "held_without_option",
    "nothing_written",
    "not_prepared",
    "not_scored",
)
HAND_CHECKED = frozenset(
    {
        "written_wrong",
        "written_another_recording",
        "held_wrong",
        "held_another_recording",
    }
)
# Provider identities that carry an Audible ASIN after their prefix.
_ASIN_IDENTITY = re.compile(
    r"^(?:audible-product|audnexus-book|audiosilo-book)-([0-9A-Z]{10})$"
)
_WORD = re.compile(r"[0-9a-z]+")
_CATALOGUE_SQL = (
    "SELECT connection,library,item_id,item_path FROM catalogue_entries "
    "WHERE generation=(SELECT generation FROM catalogue_generations WHERE current=1)"
)
_PACKAGES_SQL = (
    "SELECT connection_name,library_name,item_id,outcome,review_case_id,"
    "proposal_set_id,report_id FROM current_review_packages"
)
_APPLIED_SQL = (
    "SELECT decision.destination,json_extract(decision.document,'$.candidate_id') "
    "FROM automatic_decisions decision WHERE decision.review_case_id=? "
    "AND json_extract(decision.document,'$.outcome')='candidate' AND "
    + _active_generation_automatic_sql("decision")
    + " ORDER BY decision.destination"
)
_DOCUMENT_SQL = {
    "proposal": "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
    "report": "SELECT document FROM metadata_reports WHERE report_id=?",
}


class ScoreError(Exception):
    """A refusal with one plain sentence for the person running the tool."""


@dataclass(frozen=True, slots=True)
class Answer:
    asin: str
    title: str
    authors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Candidate:
    """One provider candidate's identity, as far as the score needs it."""

    identity: str
    asins: frozenset[str]
    title: str | None
    creators: tuple[str, ...]


@dataclass(slots=True)
class BookScore:
    verdict: str
    fields: tuple[str, ...] = ()
    candidates: tuple[Candidate, ...] = field(default_factory=tuple)


def _fold(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return " ".join(
        _WORD.findall("".join(c for c in decomposed if not unicodedata.combining(c)))
    )


def same_title(left: str, right: str) -> bool:
    a, b = _fold(left), _fold(right)
    if not a or not b:
        return False
    shorter, longer = sorted((a, b), key=len)
    return longer == shorter or longer.startswith(shorter + " ")


def shares_author(answer: Iterable[str], creators: Iterable[str]) -> bool:
    """Whether any answer author's name is among the candidate's creators."""
    credited = [_fold(name) for name in creators]
    return any(
        name
        and any(name == other or name in other.split(" and ") for other in credited)
        for name in (_fold(author) for author in answer)
    ) or any(
        # The surname alone, for "J. Smith" against "John Smith".
        (surname := _fold(author).rsplit(" ", 1)[-1])
        and any(other.rsplit(" ", 1)[-1] == surname for other in credited)
        for author in answer
    )


def judge(candidate: Candidate, answer: Answer) -> str:
    """``right``, ``another_recording`` or ``wrong`` for one candidate."""
    if answer.asin in candidate.asins:
        return "right"
    same_book = (
        candidate.title is not None
        and same_title(candidate.title, answer.title)
        and shares_author(answer.authors, candidate.creators)
    )
    if not same_book:
        return "wrong"
    return "another_recording" if candidate.asins else "right"


def worst(judgements: Iterable[str]) -> str | None:
    seen = set(judgements)
    for value in ("wrong", "another_recording", "right"):
        if value in seen:
            return value
    return None


def _valid_values(claims: object, kind: str) -> list[str]:
    if type(claims) is not list:
        return []
    return [
        claim["value"]
        for claim in claims
        if type(claim) is dict
        and claim.get("kind") == kind
        and claim.get("state") == "valid"
        and type(claim.get("value")) is str
    ]


def claim_owners(report: Mapping[str, object]) -> dict[str, Candidate]:
    """Each provider claim reference in a report, mapped to its candidate."""
    owners: dict[str, Candidate] = {}
    providers = report.get("providers")
    for provider in providers if type(providers) is list else []:
        candidates = provider.get("candidates") if type(provider) is dict else None
        for entry in candidates if type(candidates) is list else []:
            if type(entry) is not dict or type(entry.get("identity")) is not str:
                continue
            claims = entry.get("claims")
            asins = set(_valid_values(claims, "asin"))
            if (match := _ASIN_IDENTITY.match(entry["identity"])) is not None:
                asins.add(match.group(1))
            titles = _valid_values(claims, "title")
            candidate = Candidate(
                identity=entry["identity"],
                asins=frozenset(asins),
                title=titles[0] if titles else None,
                creators=tuple(_valid_values(claims, "creator")),
            )
            for claim in claims if type(claims) is list else []:
                if type(claim) is dict and type(claim.get("reference")) is str:
                    owners[claim["reference"]] = candidate
    return owners


def _alternatives(
    proposal: Mapping[str, object],
) -> dict[tuple[str, str], dict[str, object]]:
    found: dict[tuple[str, str], dict[str, object]] = {}
    results = proposal.get("results")
    for result in results if type(results) is list else []:
        if type(result) is not dict:
            continue
        alternatives = result.get("alternatives")
        for alternative in alternatives if type(alternatives) is list else []:
            if (
                type(alternative) is dict
                and type(alternative.get("alternative_id")) is str
            ):
                found[
                    (str(result.get("destination")), alternative["alternative_id"])
                ] = alternative
    return found


def leading_alternative(proposal: Mapping[str, object], destination: str) -> str | None:
    """The alternative a held field leads with: the selected one, else the first."""
    results = proposal.get("results")
    for result in results if type(results) is list else []:
        if type(result) is not dict or result.get("destination") != destination:
            continue
        if type(result.get("selected_alternative_id")) is str:
            return result["selected_alternative_id"]
        alternatives = result.get("alternatives")
        if (
            type(alternatives) is list
            and alternatives
            and type(alternatives[0]) is dict
        ):
            identity = alternatives[0].get("alternative_id")
            return identity if type(identity) is str else None
    return None


def supporting(
    alternative: Mapping[str, object] | None, owners: Mapping[str, Candidate]
) -> tuple[Candidate, ...]:
    """The provider candidates whose claims an alternative cites."""
    references = alternative.get("evidence_references") if alternative else None
    found = {
        owners[reference].identity: owners[reference]
        for reference in (references if type(references) is list else [])
        if type(reference) is str and reference in owners
    }
    return tuple(found[key] for key in sorted(found))


def _document(
    connection: sqlite3.Connection, kind: str, identity: object
) -> dict[str, object]:
    row = connection.execute(_DOCUMENT_SQL[kind], (identity,)).fetchone()
    document = json.loads(row[0]) if row else None
    if type(document) is not dict:
        raise ScoreError("The application database copy holds a damaged document.")
    return document


def score_case(
    connection: sqlite3.Connection,
    package: tuple[object, ...],
    held: frozenset[str],
    answer: Answer,
) -> BookScore:
    _, _, _, outcome, case_id, proposal_id, report_id = package
    if outcome != "admitted" or case_id is None:
        return BookScore("nothing_written")
    proposal = _document(connection, "proposal", proposal_id)
    owners = claim_owners(_document(connection, "report", report_id))
    alternatives = _alternatives(proposal)
    applied = connection.execute(_APPLIED_SQL, (case_id,)).fetchall()
    if applied:
        cited = [
            supporting(alternatives.get((destination, alternative)), owners)
            for destination, alternative in applied
        ]
        return BookScore(
            f"written_{worst(alternative_verdict(group, answer) or 'right' for group in cited)}",
            tuple(sorted({destination for destination, _ in applied})),
            _distinct(cited),
        )
    if held:
        led = [
            supporting(alternatives.get((destination, identity)), owners)
            for destination in sorted(held)
            if (identity := leading_alternative(proposal, destination)) is not None
        ]
        verdict = worst(
            value
            for group in led
            if (value := alternative_verdict(group, answer)) is not None
        )
        return BookScore(
            "held_without_option" if verdict is None else f"held_{verdict}",
            tuple(sorted(held)),
            _distinct(led),
        )
    return BookScore("nothing_written")


def alternative_verdict(group: tuple[Candidate, ...], answer: Answer) -> str | None:
    """One value's verdict: the best of the candidates that state it.

    A value the answer's own recording states is that recording's value, even
    when a sibling listing states it too. ``None`` when no provider states it
    (a value from the book's own files).
    """
    judgements = {judge(candidate, answer) for candidate in group}
    for value in ("right", "another_recording", "wrong"):
        if value in judgements:
            return value
    return None


def _distinct(groups: list[tuple[Candidate, ...]]) -> tuple[Candidate, ...]:
    return tuple({c.identity: c for group in groups for c in group}.values())


def _answer(entry: object) -> Answer | None:
    answer = entry.get("answer") if type(entry) is dict else None
    if type(answer) is not dict or type(answer.get("asin")) is not str:
        return None
    authors = answer.get("authors")
    return Answer(
        asin=answer["asin"],
        title=str(answer.get("title") or ""),
        authors=tuple(
            name.strip()
            for name in (authors if type(authors) is str else "").split(",")
            if name.strip()
        ),
    )


def read_answers(
    path: Path, sample: int | None = None, seed: int = 1882
) -> list[tuple[str, Answer | None]]:
    """Each listed book's folder and answer, validated as the generator does.

    ``sample`` and ``seed`` pick the same books ``generate`` did.
    """
    try:
        document = json.loads(path.read_bytes())
    except (OSError, RecursionError, ValueError) as error:
        raise ScoreError("The book list cannot be read.") from error
    try:
        books = libraforge_benchmark.parse_book_list(document)
    except libraforge_benchmark.BenchmarkError as error:
        raise ScoreError(str(error)) from error
    entries = document["books"]
    chosen = libraforge_benchmark.select_books(books, sample, seed)
    return [(book.folder, _answer(entries[book.index])) for book in chosen]


def _open_read_only(path: Path) -> sqlite3.Connection:
    """The cold-start report's read-only opener, with the functions its SQL calls."""
    if not path.is_file():
        raise ScoreError(f"There is no database copy at {path.name}.")
    connection = cold_start_report._open_read_only(path)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _held_fields(connection: sqlite3.Connection) -> dict[object, set[str]]:
    held: dict[object, set[str]] = defaultdict(set)
    for row in connection.execute(cold_start_report._STORED_ATTENTION_FIELD_ROWS_SQL):
        destination, case_id = row[2], row[6]
        if destination != "cover":
            held[case_id].add(str(destination))
    return held


def provider_window_seconds(connection: sqlite3.Connection) -> int | None:
    """Seconds from the first to the last provider answer in current reports.

    Preparation's own scan rows are replaced by later polls, so the answers'
    times are the run's span. Each report's providers state when they answered.
    """
    times: list[datetime] = []
    for (document,) in connection.execute(
        "SELECT report.document FROM current_review_packages package "
        "JOIN metadata_reports report ON report.report_id=package.report_id"
    ):
        providers = json.loads(document).get("providers")
        for provider in providers if type(providers) is list else []:
            stamp = provider.get("accessed_at") if type(provider) is dict else None
            if type(stamp) is str:
                times.append(datetime.fromisoformat(stamp))
    return round((max(times) - min(times)).total_seconds()) if times else None


def score(
    application: sqlite3.Connection,
    catalogue: sqlite3.Connection,
    answers: list[tuple[str, Answer | None]],
) -> tuple[dict[str, object], list[dict[str, object]]]:
    items: dict[str, list[tuple[object, ...]]] = defaultdict(list)
    for connection, library, item, path in catalogue.execute(_CATALOGUE_SQL):
        if type(path) is str:
            items[path].append((connection, library, item))
    packages = {row[:3]: row for row in application.execute(_PACKAGES_SQL)}
    held = _held_fields(application)
    verdicts: Counter[str] = Counter()
    fields: dict[str, Counter[str]] = defaultdict(Counter)
    hand_check: list[dict[str, object]] = []
    for folder, answer in answers:
        if answer is None:
            verdicts["not_scored"] += 1
            continue
        keys = items.get(folder, [])
        package = packages.get(keys[0]) if len(keys) == 1 else None
        result = (
            BookScore("not_prepared")
            if package is None
            else score_case(
                application, package, frozenset(held.get(package[4], ())), answer
            )
        )
        verdicts[result.verdict] += 1
        fields[result.verdict].update(result.fields)
        if result.verdict in HAND_CHECKED:
            hand_check.append(_hand_check_entry(folder, answer, result))
    summary: dict[str, object] = {
        "schema": SCORE_SCHEMA,
        "books": len(answers),
        "verdicts": {name: verdicts.get(name, 0) for name in VERDICTS},
        "fields": {
            name: dict(sorted(counts.items()))
            for name, counts in sorted(fields.items())
        },
        "hand_check": len(hand_check),
        "provider_window_seconds": provider_window_seconds(application),
    }
    return summary, hand_check


def _hand_check_entry(
    folder: str, answer: Answer, result: BookScore
) -> dict[str, object]:
    return {
        "folder": folder,
        "verdict": result.verdict,
        "fields": list(result.fields),
        "answer": {
            "asin": answer.asin,
            "title": answer.title,
            "authors": list(answer.authors),
        },
        "candidates": [
            {
                "identity": candidate.identity,
                "asins": sorted(candidate.asins),
                "title": candidate.title,
                "creators": list(candidate.creators),
            }
            for candidate in result.candidates
        ],
    }


def write_private(path: Path, entries: list[dict[str, object]]) -> None:
    """Write the hand-check list owner-only, refusing an existing file."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(entries, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--catalogue", required=True, type=Path)
    parser.add_argument("--books", required=True, type=Path)
    parser.add_argument("--hand-check", required=True, type=Path)
    parser.add_argument("--sample", type=libraforge_benchmark._positive)
    parser.add_argument("--seed", type=int, default=1882)
    arguments = parser.parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    try:
        hand_check_path = libraforge_benchmark.refuse_inside_checkout(
            arguments.hand_check
        )
        if hand_check_path.exists():
            raise ScoreError("The hand-check file already exists; give a new path.")
        answers = read_answers(arguments.books, arguments.sample, arguments.seed)
        application = _open_read_only(arguments.database)
        catalogue = _open_read_only(arguments.catalogue)
        try:
            summary, hand_check = score(application, catalogue, answers)
        except sqlite3.Error as error:
            raise ScoreError("A database copy cannot be read.") from error
        finally:
            application.close()
            catalogue.close()
        write_private(hand_check_path, hand_check)
    except (ScoreError, libraforge_benchmark.BenchmarkError) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(summary, indent=2, sort_keys=True), file=output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
