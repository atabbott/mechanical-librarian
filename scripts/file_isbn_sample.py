"""A private sample of the ebook ISBNs filled from the file's own statement (#2253).

A workbench instrument, deliberately not part of the installed product: run it
from the checkout an install was built from, against a COPY of that install's
application database. It opens the copy read-only and writes one file, so the
owner can check a seeded random sample of the empty ebook ISBNs the proposal
policy now elects from the file (ADR-0080 amendment) before either case is
qualified for Automatic.

A work is in a case when its current proposal elects the ISBN for
``file_stated_isbn`` (the file and a record of the same book) or
``file_page_isbn`` (the package and the copyright page). The sample is split
evenly between the two cases, the odd one going to the larger, and a case with
fewer works gives all it has. Every row is read inside one read transaction.

The file holds one row per sampled work: its case, title, authors, the elected
ISBN, the witness (the sources the rule counted, or the package and copyright
page), the Library link and an empty answer column. It holds titles and
authors, so it is written owner-only, never inside the checkout and never over
an existing file. Stdout holds counts only: never a title, author, ISBN, item
identifier, link or path.

Usage:
    uv run python scripts/file_isbn_sample.py \\
        --database /copy/application.sqlite3 --output ~/ml-labels/file-isbns.tsv \\
        [--origin http://localhost:8080] [--size 40] [--seed 2253]
"""

from __future__ import annotations

import argparse
import csv
import os
import random
import sqlite3
import sys
from pathlib import Path
from typing import TextIO, cast

from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    field_evidence_providers,
)
from mechanical_librarian.domain.owner_settings import provider_label
from mechanical_librarian.domain.proposal_set import (
    FILE_PAGE_ISBN_REASON,
    FILE_STATED_ISBN_REASON,
    ProposalSet,
    file_stated_isbn_witness,
)

# Direct execution puts scripts/ on sys.path; the test import resolves the
# scripts namespace package.
try:
    from scripts import hardcover_series_sample as series_sample
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    import hardcover_series_sample as series_sample  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SIZE = 40
DEFAULT_SEED = 2253
MAX_SIZE = 1000
_CASES = (
    ("source", FILE_STATED_ISBN_REASON, "File and source"),
    ("page", FILE_PAGE_ISBN_REASON, "Package and copyright page"),
)
_PAGE_WITNESS = "package and copyright page"
_COLUMNS = ("case", "title", "authors", "isbn", "witness", "link", "answer")
_DESCRIPTION = (
    "Write a private random sample of the empty ebook ISBNs filled from the "
    "file's own statement, for you to check. Reads a copy of the application "
    "database and writes only the --output file."
)
_INSIDE_CHECKOUT = (
    "The --output path is inside the checkout. Give a path outside it, such as "
    "one in your home folder."
)
_EXISTS = "A file already exists at the --output path. Give a new path."
# Every current work's review case, report and proposals, in item order.
_ROWS_SQL = (
    "SELECT ml.review_case_id,mr.document,ps.document "
    "FROM current_review_packages ml "
    "JOIN metadata_reports mr ON mr.report_id=ml.report_id "
    "JOIN proposal_sets ps ON ps.proposal_set_id=ml.proposal_set_id "
    "WHERE ml.review_case_id IS NOT NULL "
    "ORDER BY ml.connection_name,ml.library_name,ml.item_id"
)

Row = tuple[str, str, str, str, str]


def _size(value: str) -> int:
    try:
        size = int(value)
    except ValueError:
        size = 0
    if not 1 <= size <= MAX_SIZE:
        raise argparse.ArgumentTypeError("give a whole number from 1 to 1000")
    return size


def _seed(value: str) -> int:
    try:
        return int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("give a whole number") from error


def _target_text(report: MetadataReport) -> tuple[str, str]:
    fields = {field.destination: field for field in report.target.fields}
    title = fields[TargetDestination.TITLE].value
    authors = fields[TargetDestination.AUTHORS].value
    return (
        title if type(title) is str else "",
        "; ".join(cast("tuple[str, ...]", authors)) if type(authors) is tuple else "",
    )


def read_cases(connection: sqlite3.Connection) -> dict[str, list[Row]]:
    """Per case, each elected work as (case id, title, authors, ISBN, witness)."""
    connection.execute("BEGIN")
    try:
        rows = connection.execute(_ROWS_SQL).fetchall()
    finally:
        connection.execute("ROLLBACK")
    by_reason = {reason: case for case, reason, _label in _CASES}
    cases: dict[str, list[Row]] = {case: [] for case, _reason, _label in _CASES}
    for case_id, report_text, proposal_text in rows:
        report = MetadataReport.from_json(report_text)
        result = next(
            value
            for value in ProposalSet.from_json(proposal_text).results
            if value.destination is TargetDestination.ISBN
        )
        case = by_reason.get(result.reasons[0]) if len(result.reasons) == 1 else None
        if case is None:
            continue
        alternative = next(
            value
            for value in result.alternatives
            if value.alternative_id == result.selected_alternative_id
        )
        witness = file_stated_isbn_witness(report, alternative)
        if witness is None:
            raise ValueError("an elected ISBN no longer meets its rule")
        authorities = {
            provider.provider: provider.authority
            for provider in field_evidence_providers(report)
        }
        title, authors = _target_text(report)
        cases[case].append(
            (
                cast("str", case_id),
                title,
                authors,
                cast("str", alternative.value.value),
                " and ".join(
                    provider_label(authorities.get(name)) for name in witness[1]
                )
                if witness[1]
                else _PAGE_WITNESS,
            )
        )
    return cases


def sample(cases: dict[str, list[Row]], size: int, seed: int) -> dict[str, list[Row]]:
    """An even, seeded split; the odd one goes to the larger case."""
    shares = {case: size // 2 for case in cases}
    larger = max(cases, key=lambda case: (len(cases[case]), case == "source"))
    shares[larger] += size % 2
    draw = random.Random(seed)
    return {
        case: sorted(draw.sample(rows, min(shares[case], len(rows))), key=rows.index)
        for case, rows in cases.items()
    }


def _write(path: Path, sampled: dict[str, list[Row]], origin: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t", lineterminator="\n")
        writer.writerow(_COLUMNS)
        for case, _reason, _label in _CASES:
            for case_id, title, authors, isbn, witness in sampled[case]:
                writer.writerow(
                    (
                        case,
                        title,
                        authors,
                        isbn,
                        witness,
                        f"{origin}/library?lens=all&preview={case_id}&field=isbn",
                        "",
                    )
                )


def main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description=_DESCRIPTION)
    parser.add_argument(
        "--database", required=True, type=Path, help="a copy of application.sqlite3"
    )
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="a new file outside the checkout for the sample (owner-only)",
    )
    parser.add_argument(
        "--origin",
        default=series_sample.DEFAULT_ORIGIN,
        type=series_sample._origin,
        help=(
            "the address you open Mechanical Librarian at "
            "(default http://localhost:8080)"
        ),
    )
    parser.add_argument(
        "--size",
        default=DEFAULT_SIZE,
        type=_size,
        help=f"how many works to sample in all (default {DEFAULT_SIZE})",
    )
    parser.add_argument(
        "--seed",
        default=DEFAULT_SEED,
        type=_seed,
        help=f"the sample's seed (default {DEFAULT_SEED})",
    )
    arguments = parser.parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    database: Path = arguments.database
    target: Path = arguments.output.expanduser().absolute()
    if target.resolve().is_relative_to(ROOT):
        raise SystemExit(_INSIDE_CHECKOUT)
    if target.exists() or target.is_symlink():
        raise SystemExit(_EXISTS)
    if not database.is_file():
        raise SystemExit(series_sample._MISSING)
    try:
        connection = series_sample._open_read_only(database)
    except sqlite3.Error as error:
        raise SystemExit(series_sample._UNREADABLE) from error
    try:
        cases = read_cases(connection)
    except (sqlite3.Error, ValueError, KeyError) as error:
        raise SystemExit(series_sample._UNREADABLE) from error
    finally:
        connection.close()
    sampled = sample(cases, arguments.size, arguments.seed)
    try:
        _write(target, sampled, arguments.origin)
    except FileExistsError as error:
        raise SystemExit(_EXISTS) from error
    output.write(
        "".join(
            f"{label}: {len(cases[case])} in this library, "
            f"{len(sampled[case])} in the sample.\n"
            for case, _reason, label in _CASES
        )
        + f"Seed {arguments.seed}.\nWrote the sample file.\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
