"""Owner-run model qualifier: build, label and seal a private case pack.

A workbench instrument, deliberately not part of the installed product. Every
command here works offline on paths the owner passes and sends nothing to any
model. ``docs/operations/model-qualifier.md`` is the guide; the pack format is
in ``scripts/qualifier_pack.py``.

Usage:
    uv run python scripts/model_qualifier.py pack covers --packets FILE \\
        --previews DIR --labels FILE --out PACK [--cases 60]
    uv run python scripts/model_qualifier.py pack taste --cases FILE \\
        --previews DIR --out PACK [--calibration 25]
    uv run python scripts/model_qualifier.py pack descriptions \\
        --database /copy/application.sqlite3 --out PACK [--cases 50] \\
        [--cleanup marketing,sales,praise]
    uv run python scripts/model_qualifier.py label covers|descriptions --pack PACK
    uv run python scripts/model_qualifier.py answers covers|descriptions \\
        --pack PACK --file ~/Downloads/cover-answers.json
    uv run python scripts/model_qualifier.py pack seal --pack PACK
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

# Direct execution puts scripts/ on sys.path; the test import resolves the
# scripts namespace package.
try:
    from scripts import qualifier_pack as pack
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    import qualifier_pack as pack  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]

# What each drop reason means to the owner, in the order printed.
_DROPPED = {
    "missing_preview": "missing a preview",
    "packet_refused": "refused by the cover packet check",
    "unreadable": "not in the shape the builder reads",
    "no_other_art": "with no other art to suggest",
    "pick_beyond_cap": "with the pick beyond the 12 covers a suggestion can show",
    "no_description": "with no description the adviser could use",
    "duplicate": "the same as another case",
}


def _dropped_line(dropped: dict[str, int]) -> str | None:
    parts = [
        f"{dropped[reason]} {text}"
        for reason, text in _DROPPED.items()
        if dropped.get(reason)
    ]
    return "Left out: " + ", ".join(parts) + "." if parts else None


def _report(lines: Sequence[str | None], out: TextIO) -> None:
    out.write("".join(f"{line}\n" for line in lines if line))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    packs = commands.add_parser("pack").add_subparsers(dest="kind", required=True)
    covers = packs.add_parser("covers")
    covers.add_argument("--packets", required=True, type=Path)
    covers.add_argument("--previews", required=True, type=Path)
    covers.add_argument("--labels", required=True, type=Path)
    covers.add_argument("--out", required=True, type=Path)
    covers.add_argument("--cases", type=int, default=pack.DEFAULT_COVER_CASES)
    taste = packs.add_parser("taste")
    taste.add_argument("--cases", required=True, type=Path)
    taste.add_argument("--previews", required=True, type=Path)
    taste.add_argument("--out", required=True, type=Path)
    taste.add_argument("--calibration", type=int, default=pack.DEFAULT_CALIBRATION)
    descriptions = packs.add_parser("descriptions")
    descriptions.add_argument("--database", required=True, type=Path)
    descriptions.add_argument("--out", required=True, type=Path)
    descriptions.add_argument(
        "--cases", type=int, default=pack.DEFAULT_DESCRIPTION_CASES
    )
    descriptions.add_argument("--cleanup", default="marketing,sales,praise")
    sealer = packs.add_parser("seal")
    sealer.add_argument("--pack", required=True, type=Path)
    for name in ("label", "answers"):
        kinds = commands.add_parser(name).add_subparsers(dest="kind", required=True)
        for kind in ("covers", "descriptions"):
            command = kinds.add_parser(kind)
            command.add_argument("--pack", required=True, type=Path)
            if name == "answers":
                command.add_argument("--file", required=True, type=Path)
    return parser


def _pack(arguments: argparse.Namespace, out: TextIO) -> None:
    if arguments.kind == "seal":
        out.write(pack.pack_line(pack.seal(arguments.pack)) + "\n")
        return
    if arguments.kind == "covers":
        summary = pack.build_covers(
            arguments.packets,
            arguments.previews,
            arguments.labels,
            arguments.out,
            arguments.cases,
        )
        kept = (
            f"Kept {summary.kept} cover cases with {summary.detail['images']} "
            "covers to check."
        )
    elif arguments.kind == "taste":
        summary = pack.build_taste(
            arguments.cases, arguments.previews, arguments.out, arguments.calibration
        )
        kept = (
            f"Kept {summary.detail['calibration']} calibration picks and "
            f"{summary.detail['held_out']} held-out picks."
        )
    else:
        summary = pack.build_descriptions(
            arguments.database,
            arguments.out,
            arguments.cases,
            pack.parse_cleanup(arguments.cleanup),
        )
        kept = (
            f"Kept {summary.kept} description cases, "
            f"{summary.detail['several_sources']} with two or more sources."
        )
    unused = summary.detail.get("not_selected", 0)
    _report(
        (
            kept,
            _dropped_line(dict(summary.dropped)),
            f"{unused} more could be used. Raise --cases to include them."
            if unused
            else None,
        ),
        out,
    )


def main(argv: Sequence[str] | None = None, *, out: TextIO = sys.stdout) -> int:
    arguments = _parser().parse_args(argv)
    if arguments.command == "pack":
        _pack(arguments, out)
    elif arguments.command == "label":
        sheet = (
            pack.label_covers(arguments.pack)
            if arguments.kind == "covers"
            else pack.label_descriptions(arguments.pack)
        )
        out.write(f"Labelling sheet: {sheet}\n")
    else:
        if arguments.kind == "covers":
            answered, total = pack.import_cover_answers(arguments.pack, arguments.file)
        else:
            answered, total = pack.import_description_answers(
                arguments.pack, arguments.file
            )
        noun = "covers" if arguments.kind == "covers" else "descriptions"
        out.write(f"Saved answers for {answered} of {total} {noun}.\n")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except pack.PackRefused as refusal:
        print(str(refusal), file=sys.stderr)
        raise SystemExit(2) from None
