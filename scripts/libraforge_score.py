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
    names the provider candidates it came from, and each value takes the best
    of its candidates' judgements (``judge``). The book takes its worst
    value's: ``written_right``, ``written_unconfirmed`` (the right book only
    by a loose title or author match, from a source without an ASIN),
    ``written_another_recording`` (the right book under another ASIN, which
    the benchmark counts against the tool) or ``written_wrong`` (another
    book). ``written_from_files`` when no provider states any written value.
``held_*``
    No candidate is applied, and the case is in Attention for a field other
    than the cover (the benchmark scores no covers). Each held field's leading
    alternative is judged as above: ``held_right``, ``held_unconfirmed``,
    ``held_another_recording`` or ``held_wrong``; ``held_without_option`` when
    no held field offers a provider's value.
``nothing_written``
    Prepared, with nothing applied and nothing held.
``not_prepared``
    No current preparation result for the book's item, or no item at that
    path.

These checks are a first pass: the owner checks every wrong, unconfirmed and
another-recording verdict by hand, written or held, from the hand-check list.

Standard output holds aggregates only: counts per verdict, the applied
fields behind each verdict, and the seconds from the first to the last
provider answer. Provider requests per book come from the cold-start report
over the same copies. The hand-check list (``--hand-check``) is a JSON file,
mode 600 outside the checkout (a folder it creates is 700), with each such book's path, the answer and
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
    "written_unconfirmed",
    "written_another_recording",
    "written_wrong",
    "written_from_files",
    "held_right",
    "held_unconfirmed",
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
        "written_unconfirmed",
        "held_wrong",
        "held_another_recording",
        "held_unconfirmed",
    }
)
# Provider identities that carry an Audible ASIN after their prefix.
_ASIN_IDENTITY = re.compile(r"^(?:audible-product|audnexus-book)-([0-9A-Z]{10})$")
_WORD = re.compile(r"[0-9a-z]+")
# Package outcomes with a live review case: a later preparation of a book that
# already had one records the new case as superseding the old.
_LIVE_OUTCOMES = frozenset({"admitted", "superseded"})
# A verdict's rank when one value has several sources (best first); a book
# with several values takes the last-ranked of them.
_RANK = ("right", "unconfirmed", "another_recording", "wrong")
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


def title_match(left: str, right: str) -> str | None:
    """``exact`` for equal folded titles, ``prefix`` when one begins the other
    at a word break ("Dune" and "Dune Messiah"), else ``None``."""
    a, b = _fold(left), _fold(right)
    if not a or not b:
        return None
    shorter, longer = sorted((a, b), key=len)
    if longer == shorter:
        return "exact"
    return "prefix" if longer.startswith(shorter + " ") else None


def author_match(answer: Iterable[str], creators: Iterable[str]) -> str | None:
    """``full`` when an answer author's whole name is credited, ``surname``
    when only a surname is ("J. Smith" against "John Smith"), else ``None``."""
    credited = [_fold(name) for name in creators]
    names = [_fold(author) for author in answer]
    if any(
        name
        and any(name == other or name in other.split(" and ") for other in credited)
        for name in names
    ):
        return "full"
    surnames = {name.rsplit(" ", 1)[-1] for name in names if name}
    if any(other.rsplit(" ", 1)[-1] in surnames for other in credited if other):
        return "surname"
    return None


def judge(candidate: Candidate, answer: Answer) -> str:
    """``right``, ``unconfirmed``, ``another_recording`` or ``wrong``.

    A candidate with the answer's ASIN is right. Otherwise it must be the
    answer's book by title and author, or it is wrong. The right book under
    other ASINs is another recording. A candidate without an ASIN is right
    only on the exact title and a full author name; a looser match (a title
    prefix, a surname) is unconfirmed, because the next book of a series
    passes it.
    """
    if answer.asin in candidate.asins:
        return "right"
    title = (
        None if candidate.title is None else title_match(candidate.title, answer.title)
    )
    author = author_match(answer.authors, candidate.creators)
    if title is None or author is None:
        return "wrong"
    if candidate.asins:
        return "another_recording"
    return "right" if (title, author) == ("exact", "full") else "unconfirmed"


def worst(judgements: Iterable[str]) -> str | None:
    seen = set(judgements)
    return next((value for value in reversed(_RANK) if value in seen), None)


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
        # A recording lookup's candidates can be a value's only evidence.
        entries = [
            entry
            for key in ("candidates", "recording_lookup_candidates")
            if type(provider) is dict and type(found := provider.get(key)) is list
            for entry in found
        ]
        for entry in entries:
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
    """The replacement a held field leads with: the selected one, else the
    first offered.

    An alternative that keeps the current value (``preserves_target``) is not
    a proposed value, as in the review page, so it never leads; a field that
    leads with keeping its value, or offers only that, leads with none.
    """
    results = proposal.get("results")
    for result in results if type(results) is list else []:
        if type(result) is not dict or result.get("destination") != destination:
            continue
        alternatives = result.get("alternatives")
        offered = [
            alternative
            for alternative in (alternatives if type(alternatives) is list else [])
            if type(alternative) is dict
            and type(alternative.get("alternative_id")) is str
        ]
        selected = result.get("selected_alternative_id")
        if type(selected) is str:
            chosen = [a for a in offered if a["alternative_id"] == selected]
        else:
            chosen = [a for a in offered if a.get("assessment") != "preserves_target"]
        if chosen and chosen[0].get("assessment") != "preserves_target":
            return str(chosen[0]["alternative_id"])
        return None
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
    if outcome not in _LIVE_OUTCOMES or case_id is None:
        return BookScore("nothing_written")
    proposal = _document(connection, "proposal", proposal_id)
    owners = claim_owners(_document(connection, "report", report_id))
    alternatives = _alternatives(proposal)
    applied = connection.execute(_APPLIED_SQL, (case_id,)).fetchall()
    if applied:
        if any(tuple(row) not in alternatives for row in applied):
            raise ScoreError(
                "A written value in the application database copy names an "
                "alternative its proposal does not hold."
            )
        cited = [
            supporting(alternatives[(destination, alternative)], owners)
            for destination, alternative in applied
        ]
        # Values no provider states (the book's own tags) say nothing about
        # the match; a book written only from them is counted on its own.
        verdict = worst(
            value
            for group in cited
            if (value := alternative_verdict(group, answer)) is not None
        )
        return BookScore(
            f"written_{verdict or 'from_files'}",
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
    return next((value for value in _RANK if value in judgements), None)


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
        report = json.loads(document)
        providers = report.get("providers") if type(report) is dict else None
        for provider in providers if type(providers) is list else []:
            stamp = provider.get("accessed_at") if type(provider) is dict else None
            try:
                moment = datetime.fromisoformat(stamp) if type(stamp) is str else None
            except ValueError:
                moment = None
            if moment is not None and moment.tzinfo is not None:
                times.append(moment)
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
    """Write the hand-check list owner-only, refusing an existing file.

    A missing folder is created 700; an existing one keeps its modes.
    """
    try:
        if not path.parent.is_dir():
            path.parent.mkdir(parents=True, mode=0o700)
            path.parent.chmod(0o700)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as error:
        raise ScoreError(
            f"The hand-check file cannot be created ({error.strerror})."
        ) from error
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
