"""Score the owner-run genre list check from the labels its sheet saved (#1347).

A workbench instrument, deliberately not part of the installed product. It
reads the labels file ``scripts/genre_list_sample.py``'s sheet saved and a
COPY of the application database, read-only: the same copy the sheet was made
from. A later copy whose works were added or changed needs a new sheet. The
labels file names the library, the seed, the size and the reserve, and the
scorer draws the sheet's sample again from them over the same reading of the
library (``genre_list_sample.read_library``). The draw reads no genres, so a
list correction leaves it alone; when the population itself moved (works
added, removed, or now with nothing to write), or the file's seed, size or
reserve were edited, the draw differs from the sheet's code and the scorer
refuses, since the labels can no longer be matched to the sheet that asked
them. The two cannot be told apart from the file alone, so one refusal names
both.

Only labels for works the sheet asked about count, in the sheet's order: the
first ``size`` works that are not Not sure, as the sheet brings in a reserve
work in place of one. Labels for other works are reported apart. A label
whose genres the list would now write otherwise is changed since: the work
counts as not asked, the scorer warns that the sheet is out of date, and the
check cannot pass from it. When Not sure used up the reserve, the scorer says
so and asks for a sheet with a larger reserve. An AI may have judged first;
the score says how many of the works counted it judged and how many the owner
did. A work it left unanswered is not judged until the owner answers.

The first ``CHECK_SIZE`` works asked count. The check passes when all of
them are judged with at most ``MOST_WRONG`` wrong and nothing changed since,
fails as soon as more are wrong, cannot pass when the sheet asks fewer works
or a label changed since, and is not finished otherwise. Both numbers are
the owner's and live in ``genre_list_sample``. Output is the library's name,
counts and percentages only. With ``--wrong-list`` it also writes a private
file of the wrong works (title, authors, genres, source names) so the list
can be corrected: owner-only, never inside the checkout and never over an
existing file, each field guarded against being read as a formula.

Usage:
    uv run python scripts/genre_list_score.py \\
        --database /copy/application.sqlite3 \\
        --labels ~/Downloads/genre-list-check-labels.json \\
        [--library NAME] [--wrong-list ~/ml-labels/genres-wrong.tsv]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO, cast

# Direct execution puts scripts/ on sys.path; the test import resolves the
# scripts namespace package.
try:
    from scripts import correctness_sample as correctness
    from scripts import genre_list_sample as sample
    from scripts.qualifier_pack import counted
    from scripts.work_route_measurement import wilson_interval
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    import correctness_sample as correctness  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import genre_list_sample as sample  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    from qualifier_pack import (  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
        counted,
    )
    from work_route_measurement import (  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
        wilson_interval,
    )

_ALLOWED = frozenset(
    {
        ("owner", "right"),
        ("owner", "wrong"),
        ("owner", "not_sure"),
        ("ai", "right"),
        ("ai", "wrong"),
        # An AI leaves a work it cannot settle to the owner. It never answers
        # Not sure, which would bring an easier work into the sample.
        ("ai", None),
    }
)
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_FIELDS = frozenset(
    {"schema_version", "sample_code", "library", "seed", "size", "reserve", "works"}
)
_FORMULA = ("=", "+", "-", "@")
_DESCRIPTION = (
    "Score the genre list check from the labels its sheet saved. Reads the "
    "labels file and a copy of the application database, and writes only the "
    "--wrong-list file when you ask for one."
)
_NO_LABELS = "No file at the --labels path. Give it the file Save labels downloaded."
_NOT_LABELS = (
    "That file is not a labels file the genre list sheet saved, or it is "
    "damaged. Give it the file Save labels downloaded."
)
_MOVED = (
    "This copy does not give this sheet's sample again. Either the labels file "
    "was edited, or the works the list would write genres on changed after the "
    "sheet was made. Score against the copy the sheet was made from, or make a "
    "new sheet."
)
_CHANGED = "The list changed after these books were judged. Make a new sheet."
_NOT_JUDGED = "Genres Tidy and add would remove from a book are not judged."
_WRONG_INSIDE = (
    "The --wrong-list path is inside the checkout. Give a path outside it, "
    "such as one in your home folder."
)
_WRONG_EXISTS = "A file already exists at the --wrong-list path. Give a new path."
_COLUMNS = ("title", "authors", "genres", "renamed", "source names")


@dataclass(frozen=True, slots=True)
class Label:
    key: str
    digest: str
    # None for a work an AI judged first and left to the owner.
    answer: str | None
    by: str


@dataclass(frozen=True, slots=True)
class Labels:
    """A labels file: the sheet it came from and its answers."""

    sample_code: str
    library: str
    seed: int
    size: int
    reserve: int
    works: tuple[Label, ...]


@dataclass(frozen=True, slots=True)
class Score:
    offered: int
    asked: int
    judged: int
    right: int
    wrong: int
    not_sure: int
    changed: int
    outside: int
    past: int
    by_ai: int
    wrong_works: tuple[sample.GenreWork, ...]

    @property
    def lower(self) -> float | None:
        interval = wilson_interval(self.right, self.judged)
        return None if interval is None else interval[0]

    @property
    def verdict(self) -> str:
        if self.wrong > sample.MOST_WRONG:
            return "FAIL"
        if self.changed or self.asked < sample.CHECK_SIZE:
            return "CANNOT PASS"
        return "PASS" if self.judged >= sample.CHECK_SIZE else "NOT FINISHED"


def _label(value: object) -> Label:
    if type(value) is not dict:
        raise ValueError("label")
    given = cast("dict[str, object]", value)
    key, digest, answer = given.get("key"), given.get("digest"), given.get("answer")
    by, note = given.get("by"), given.get("note")
    if (
        set(given) != {"key", "digest", "answer", "by", "note"}
        or type(key) is not str
        or _DIGEST.fullmatch(key) is None
        or type(digest) is not str
        or _DIGEST.fullmatch(digest) is None
        or type(by) is not str
        or not (answer is None or type(answer) is str)
        or (by, answer) not in _ALLOWED
        or type(note) is not str
        or len(note) > sample.NOTE_LENGTH
        # An AI's answer says what it found, so the owner can check it.
        or (by == "ai" and answer is not None and not note.strip(" \t\n\r"))
    ):
        raise ValueError("label")
    return Label(key, digest, answer, by)


def read_labels(path: Path) -> Labels:
    """The labels file, or the refusal for a file it cannot be."""
    if not path.is_file():
        raise SystemExit(_NO_LABELS)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if (
            type(document) is not dict
            or set(document) != _FIELDS
            or document["schema_version"] != sample.LABELS_SCHEMA
            or type(document["sample_code"]) is not str
            or _DIGEST.fullmatch(document["sample_code"]) is None
            or type(document["library"]) is not str
            or type(document["seed"]) is not int
            or type(document["size"]) is not int
            or document["size"] < 1
            or type(document["reserve"]) is not int
            or document["reserve"] < 0
            or type(document["works"]) is not list
        ):
            raise ValueError("labels")
        labels = tuple(_label(value) for value in document["works"])
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise SystemExit(_NOT_LABELS) from error
    if len({label.key for label in labels}) != len(labels):
        raise SystemExit(_NOT_LABELS)
    return Labels(
        document["sample_code"],
        document["library"],
        document["seed"],
        document["size"],
        document["reserve"],
        labels,
    )


def sheet_works(library: sample.Library, labels: Labels) -> list[sample.GenreWork]:
    """The sheet's works drawn again from the labels file's seed, size and
    reserve, or the refusal when the draw no longer is the sheet's."""
    drawn, _, _ = sample.draw_sample(library, labels.seed, labels.size, labels.reserve)
    code = sample.sample_code(
        library.name, labels.seed, labels.size, labels.reserve, drawn
    )
    if code != labels.sample_code:
        raise SystemExit(_MOVED)
    return drawn


def score(drawn: list[sample.GenreWork], labels: Labels) -> Score:
    """The labels read against the sheet's works, in the sheet's order, and
    what the list would write on each now."""
    answered = [label for label in labels.works if label.answer is not None]
    given = {label.key: label for label in answered}
    asked: list[sample.GenreWork] = []
    not_sure = changed = 0
    for work in drawn:
        label = given.get(work.key)
        if label is not None and label.digest != work.digest:
            changed += 1
        elif label is not None and label.answer == "not_sure":
            not_sure += 1
        elif len(asked) < labels.size:
            asked.append(work)
    counted = asked[: sample.CHECK_SIZE]
    answers = [
        (given[work.key].answer, work)
        for work in counted
        if work.key in given and given[work.key].answer != "not_sure"
    ]
    in_draw = {work.key: work for work in drawn}
    used = {work.key for work in counted}
    wrong = tuple(work for answer, work in answers if answer == "wrong")
    return Score(
        min(labels.size, len(drawn), sample.CHECK_SIZE),
        len(counted),
        len(answers),
        len(answers) - len(wrong),
        len(wrong),
        not_sure,
        changed,
        sum(label.key not in in_draw for label in answered),
        sum(
            label.key in in_draw
            and label.key not in used
            and label.answer != "not_sure"
            and label.digest == in_draw[label.key].digest
            for label in answered
        ),
        sum(given[work.key].by == "ai" for _, work in answers),
        wrong,
    )


def render(library: str, labels: Labels, result: Score) -> str:
    lines = [
        f"Genre list check of library {library}. Seed {labels.seed}, "
        f"size {labels.size}.",
        f"Judged: {result.judged}. Right: {result.right}. Wrong: {result.wrong}. "
        f"Not sure: {result.not_sure}. Changed since you judged it: "
        f"{result.changed}.",
    ]
    if result.by_ai:
        lines.append(
            f"Judged by you: {result.judged - result.by_ai}. "
            f"Judged by AI: {result.by_ai}."
        )
    if result.outside:
        lines.append(
            f"{counted(result.outside, 'labelled work')} not in this sample, "
            "not counted."
        )
    if result.past:
        lines.append(
            f"{counted(result.past, 'labelled work')} past the works the check "
            "counts, not counted."
        )
    if result.changed:
        lines.append(_CHANGED)
    if result.offered < sample.CHECK_SIZE:
        lines.append(
            f"This sheet asks about {counted(result.offered, 'work')}, fewer than "
            f"{sample.CHECK_SIZE}. The check cannot pass at this size."
        )
    elif result.asked < sample.CHECK_SIZE and result.not_sure:
        lines.append(
            f"Too many works were marked Not sure, so fewer than "
            f"{sample.CHECK_SIZE} are left to judge. Make a sheet with a larger "
            "reserve."
        )
    lower = result.lower
    if lower is None:
        lines.append("No works are judged yet.")
    else:
        lines.append(
            f"Right: {result.right / result.judged * 100:.1f}%, "
            f"Wilson 95% lower limit {lower * 100:.1f}%."
        )
    lines += [
        _NOT_JUDGED,
        f"Pass mark: {sample.CHECK_SIZE} works judged with at most "
        f"{sample.MOST_WRONG} wrong.",
        result.verdict,
    ]
    return "\n".join(lines) + "\n"


def _cell(value: str) -> str:
    """A field a spreadsheet reads as text, never as a formula."""
    return "'" + value if value.startswith(_FORMULA) else value


def wrong_list(works: tuple[sample.GenreWork, ...]) -> str:
    """The wrong works as a tab-separated file, for correcting the list."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, delimiter="\t", lineterminator="\n")
    writer.writerow(_COLUMNS)
    for work in works:
        writer.writerow(
            tuple(
                _cell(value)
                for value in (
                    work.title,
                    work.authors,
                    "; ".join(work.written),
                    "; ".join(
                        f"{name} becomes {', '.join(genres)}"
                        for name, genres in work.renamed
                    ),
                    "; ".join(work.sources),
                )
            )
        )
    return buffer.getvalue()


def main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description=_DESCRIPTION)
    parser.add_argument(
        "--database", required=True, type=Path, help="a copy of application.sqlite3"
    )
    parser.add_argument(
        "--labels", required=True, type=Path, help="the file Save labels downloaded"
    )
    sample._library_argument(parser)
    parser.add_argument(
        "--wrong-list",
        type=Path,
        help="a new file outside the checkout listing the wrong works (owner-only)",
    )
    arguments = parser.parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    target = (
        None
        if arguments.wrong_list is None
        else correctness.private_target(
            arguments.wrong_list, _WRONG_INSIDE, _WRONG_EXISTS
        )
    )
    labels = read_labels(arguments.labels)
    if arguments.library not in {None, labels.library}:
        raise SystemExit(
            f"Those labels are for library {labels.library}, not "
            f"{arguments.library}. Give the labels saved from that library's sheet."
        )
    library = sample.choose_library(
        sample.read_copy(arguments.database), labels.library
    )
    result = score(sheet_works(library, labels), labels)
    output.write(render(library.name, labels, result))
    if target is not None:
        correctness.write_private(target, wrong_list(result.wrong_works), _WRONG_EXISTS)
        output.write(
            f"Wrote {counted(len(result.wrong_works), 'wrong work')} to the list.\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
