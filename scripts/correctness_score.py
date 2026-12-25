"""Each field's share right, from the labels the correctness sheet saved (#2778).

A workbench instrument, deliberately not part of the installed product. It
reads the labels file ``scripts/correctness_sample.py``'s sheet saved and a
COPY of the application database (the one the sheet was drawn from or a later
one), read-only, and prints for each field in scope its share right with a 95%
range, then the time the round took. The groups and values are read by
``correctness_sample.read_library``, so a label counts only while it still
describes the copy.

A field's population is every work whose field is decided by the owner,
changed, kept or not decided; needs-you and unreadable fields are counted
apart. A label counts when its work is in the copy and was checked, its field
is in a sampled group now and its digest matches the value the field holds
now. A label whose digest does not match is lapsed: the value changed since
the owner checked it. Not sure is counted and left out of the share.

The estimate is post-stratified (``strat_wilson_neff`` in the research
simulation): the owner's share is known exactly, each other group adds its
weight times its share right, and a group with no label adds half its weight
with the widest variance. The range is the Wilson interval
(``work_route_measurement.wilson_interval``) at the effective sample size the
stratified variance implies, capped at 50 times the labelled works. Output is
counts and percentages only, never a title, value, item or path.

Usage:
    uv run python scripts/correctness_score.py \\
        --labels ~/Downloads/library-correctness-labels.json \\
        --database /copy/application.sqlite3 [--format text|json]
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO, cast

from mechanical_librarian.domain.readable_activity import destination_label

# Direct execution puts scripts/ on sys.path; the test import resolves the
# scripts namespace package.
try:
    from scripts import correctness_sample as sample
    from scripts.qualifier_pack import counted
    from scripts.work_route_measurement import wilson_interval
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    import correctness_sample as sample  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    from qualifier_pack import (  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
        counted,
    )
    from work_route_measurement import (  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
        wilson_interval,
    )

# Fewer checked works than this leave a range too wide to steer anything.
FEW = 20
_ANSWERS = frozenset({"right", "wrong", "not_sure"})
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_GROUP_LABELS = {
    "changed": "Changed by Automatic",
    "kept": "Kept by Automatic",
    "none": "Not decided",
}
_DESCRIPTION = (
    "Print each field's share right and its 95% range from the labels the "
    "correctness sheet saved. Reads the labels file and a copy of the "
    "application database and writes nothing."
)
_NO_LABELS = "No file at the --labels path. Give it the file Save labels downloaded."
_NOT_LABELS = (
    "That file is not a labels file the correctness sheet saved, or it is "
    "damaged. Give it the file Save labels downloaded."
)


@dataclass(frozen=True, slots=True)
class Label:
    digest: str
    answer: str


@dataclass(frozen=True, slots=True)
class LabelledWork:
    key: str
    status: str
    seconds: float
    fields: Mapping[str, Label]


@dataclass(slots=True)
class Tally:
    """One field: its population by group and what the labels say of it."""

    population: Counter[str] = field(default_factory=Counter)
    checked: Counter[str] = field(default_factory=Counter)
    wrong: Counter[str] = field(default_factory=Counter)
    owner_sampled: int = 0
    not_sure: int = 0
    lapsed: int = 0


@dataclass(frozen=True, slots=True)
class Estimate:
    share: float
    effective: float
    range: tuple[float, float] | None


def _label(value: object) -> Label:
    if type(value) is not dict:
        raise ValueError("label")
    given = cast("dict[str, object]", value)
    digest, answer = given.get("digest"), given.get("answer")
    if (
        set(given) != {"digest", "answer"}
        or type(digest) is not str
        or _DIGEST.fullmatch(digest) is None
        or type(answer) is not str
        or answer not in _ANSWERS
    ):
        raise ValueError("label")
    return Label(digest, answer)


def _work(value: object) -> LabelledWork:
    if type(value) is not dict:
        raise ValueError("work")
    given = cast("dict[str, object]", value)
    key, status, seconds, fields = (
        given.get("key"),
        given.get("status"),
        given.get("seconds"),
        given.get("fields"),
    )
    if (
        set(given) != {"key", "status", "seconds", "fields"}
        or type(key) is not str
        or _DIGEST.fullmatch(key) is None
        or type(status) is not str
        or status not in {"checked", "skipped"}
        or type(seconds) not in {int, float}
        or not 0 <= cast("float", seconds) < 10**7
        or type(fields) is not dict
        or not set(cast("dict[str, object]", fields)) <= set(sample.FIELDS)
        or (status == "skipped" and fields)
    ):
        raise ValueError("work")
    return LabelledWork(
        key,
        status,
        float(cast("float", seconds)),
        {
            name: _label(label)
            for name, label in cast("dict[str, object]", fields).items()
        },
    )


def read_labels(path: Path) -> list[LabelledWork]:
    """The labels file's works, or the refusal for a file it cannot be."""
    if not path.is_file():
        raise SystemExit(_NO_LABELS)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if (
            type(document) is not dict
            or set(document)
            != {"schema_version", "sample_code", "seed", "size", "works"}
            or document["schema_version"] != sample.LABELS_SCHEMA
            or type(document["sample_code"]) is not str
            or _DIGEST.fullmatch(document["sample_code"]) is None
            or type(document["seed"]) is not int
            or type(document["size"]) is not int
            or type(document["works"]) is not list
        ):
            raise ValueError("labels")
        works = [_work(value) for value in document["works"]]
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise SystemExit(_NOT_LABELS) from error
    if len({work.key for work in works}) != len(works):
        raise SystemExit(_NOT_LABELS)
    return works


def tally(
    library: list[sample.Work], labels: list[LabelledWork]
) -> tuple[dict[str, Tally], int]:
    """Each field's tally, and how many checked works the copy no longer holds."""
    tallies = {name: Tally() for name in sample.FIELDS}
    for work in library:
        for name, held in work.fields.items():
            tallies[name].population[held.group] += 1
    current = {work.key: work for work in library}
    gone = 0
    for labelled in labels:
        if labelled.status != "checked":
            continue
        found = current.get(labelled.key)
        if found is None:
            gone += 1
            continue
        for name, held in found.fields.items():
            one = tallies[name]
            label = labelled.fields.get(name)
            if held.group == "owner":
                one.owner_sampled += 1
            elif held.group not in sample.SAMPLED or label is None:
                continue
            elif label.digest != held.digest:
                one.lapsed += 1
            elif label.answer == "not_sure":
                one.not_sure += 1
            else:
                one.checked[held.group] += 1
                one.wrong[held.group] += label.answer == "wrong"
    return tallies, gone


def estimate(one: Tally) -> Estimate | None:
    """The post-stratified share right and its Wilson range at effective n."""
    total = one.population["owner"] + sum(
        one.population[group] for group in sample.SAMPLED
    )
    labelled = one.owner_sampled + sum(one.checked.values())
    if total == 0 or labelled == 0:
        return None
    share = one.population["owner"] / total
    variance = 0.0
    for group in sample.SAMPLED:
        size, weight = one.population[group], one.population[group] / total
        checked = one.checked[group]
        if size == 0:
            continue
        if checked == 0:
            share += weight * 0.5
            variance += weight**2 * 0.25
            continue
        right = (checked - one.wrong[group]) / checked
        share += weight * right
        variance += (
            weight**2 * right * (1 - right) / max(checked - 1, 1) * (1 - checked / size)
        )
    clamped = min(max(share, 1e-9), 1 - 1e-9)
    effective = (
        float(labelled)
        if variance <= 0
        else min(clamped * (1 - clamped) / variance, 50.0 * labelled)
    )
    return Estimate(share, effective, wilson_interval(clamped * effective, effective))


def _timing(labels: list[LabelledWork]) -> dict[str, object]:
    checked = [work.seconds for work in labels if work.status == "checked"]
    median = statistics.median(checked) if checked else None
    return {
        "works_checked": len(checked),
        "works_skipped": len(labels) - len(checked),
        "total_seconds": round(sum(work.seconds for work in labels)),
        "median_seconds": None if median is None else round(median),
        "mean_seconds": round(statistics.fmean(checked)) if checked else None,
        "seconds_for_50": None if median is None else round(median * 50),
        "seconds_for_100": None if median is None else round(median * 100),
    }


def score(library: list[sample.Work], labels: list[LabelledWork]) -> dict[str, object]:
    """Every aggregate both formats print."""
    tallies, gone = tally(library, labels)
    fields: list[dict[str, object]] = []
    for name, one in tallies.items():
        if not one.population.total():
            continue
        result = estimate(one)
        groups = {
            group: {
                "in_library": one.population[group],
                "checked": one.checked[group],
                "wrong": one.wrong[group],
                "expected_wrong": round(
                    one.population[group] * one.wrong[group] / one.checked[group]
                )
                if one.checked[group]
                else None,
            }
            for group in sample.SAMPLED
        }
        fields.append(
            {
                "field": name,
                "share": None if result is None else result.share,
                "range": None
                if result is None or result.range is None
                else list(result.range),
                "effective_works": None if result is None else result.effective,
                "checked": sum(one.checked.values()),
                "not_sure": one.not_sure,
                "lapsed": one.lapsed,
                "owner": one.population["owner"],
                "needs_you": one.population["needs_you"],
                "unreadable": one.population["unreadable"],
                "groups": groups,
            }
        )
    fields.sort(
        key=lambda value: (
            value["range"] is None,
            cast("list[float]", value["range"])[0] if value["range"] else 0.0,
        )
    )
    return {
        "works_checked": sum(1 for work in labels if work.status == "checked") - gone,
        "works_gone": gone,
        "fields": fields,
        "timing": _timing(labels),
    }


def _percent(value: float) -> str:
    return f"{value * 100:.1f}%"


def _duration(seconds: int) -> str:
    """Hours and minutes from an hour up, minutes and seconds below it."""

    def unit(count: int, name: str) -> str:
        return f"{count} {name}{'' if count == 1 else 's'}"

    if seconds >= 3600:
        minutes = round(seconds / 60)
        hours, minutes = divmod(minutes, 60)
        return unit(hours, "hour") + (f" {unit(minutes, 'minute')}" if minutes else "")
    minutes, rest = divmod(seconds, 60)
    if not minutes:
        return unit(rest, "second")
    return unit(minutes, "minute") + (f" {unit(rest, 'second')}" if rest else "")


def _field_lines(value: Mapping[str, object]) -> list[str]:
    name = destination_label(cast("str", value["field"]))
    share, interval = value["share"], value["range"]
    if share is None or interval is None:
        headline = f"{name}: no checked works yet."
    else:
        low, high = cast("list[float]", interval)
        headline = (
            f"{name}: {_percent(cast('float', share))} right, "
            f"95% range {_percent(low)} to {_percent(high)}."
        )
    lines = [
        headline,
        f"  {counted(cast('int', value['checked']), 'work')} checked for it. "
        f"Not sure: {value['not_sure']}. "
        f"Changed since you checked it: {value['lapsed']}.",
    ]
    for group, counts in cast("dict[str, dict[str, object]]", value["groups"]).items():
        if not counts["in_library"]:
            continue
        line = (
            f"  {_GROUP_LABELS[group]}: {counts['in_library']:,} in the library, "
            f"{counts['checked']} checked, {counts['wrong']} wrong"
        )
        if counts["expected_wrong"] is not None:
            line += f", about {counts['expected_wrong']:,} wrong in the library"
        lines.append(line + ".")
    if value["owner"]:
        lines.append(f"  Decided by you: {value['owner']:,} in the library.")
    for key, label in (("needs_you", "Needs you"), ("unreadable", "Unreadable")):
        if value[key]:
            lines.append(f"  {label}: {value[key]:,} in the library, left out.")
    if share is not None and cast("int", value["checked"]) < FEW:
        lines.append(
            f"  Fewer than {FEW} works checked: the range is too wide to steer anything."
        )
    return lines


def render(result: Mapping[str, object]) -> str:
    lines = [
        f"Library correctness from "
        f"{counted(cast('int', result['works_checked']), 'checked work')}."
    ]
    gone = cast("int", result["works_gone"])
    if gone:
        verb = "is" if gone == 1 else "are"
        lines.append(
            f"{counted(gone, 'checked work')} {verb} no longer in this library "
            f"and {verb} left out."
        )
    for value in cast("list[dict[str, object]]", result["fields"]):
        lines += ["", *_field_lines(value)]
    timing = cast("dict[str, int | None]", result["timing"])
    lines.append("")
    if timing["median_seconds"] is None:
        lines.append("No works are checked yet.")
    else:
        known = cast("dict[str, int]", timing)
        lines += [
            f"Time: {counted(known['works_checked'], 'work')} checked and "
            f"{known['works_skipped']} skipped in {_duration(known['total_seconds'])}.",
            f"A checked work took {_duration(known['median_seconds'])} at the median "
            f"and {_duration(known['mean_seconds'])} on average.",
            "At the median, 50 works take about "
            f"{_duration(known['seconds_for_50'])} and 100 works "
            f"about {_duration(known['seconds_for_100'])}.",
        ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description=_DESCRIPTION)
    parser.add_argument(
        "--labels",
        required=True,
        type=Path,
        help="the file Save labels downloaded",
    )
    parser.add_argument(
        "--database", required=True, type=Path, help="a copy of application.sqlite3"
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    arguments = parser.parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    labels = read_labels(arguments.labels)
    result = score(sample.read_copy(arguments.database), labels)
    output.write(
        json.dumps(result, indent=2, sort_keys=True) + "\n"
        if arguments.format == "json"
        else render(result)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
