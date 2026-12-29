"""A private sheet for the owner-run genre list check (#1347, ADR-0118 decision 10).

A workbench instrument, deliberately not part of the installed product: run it
from the checkout an install was built from, against a COPY of that install's
application database. It opens the copy read-only and writes one
self-contained HTML sheet, so the owner can say, for a seeded sample of works,
whether the genres the library's genre list would write all belong to the
book. ``scripts/genre_list_score.py`` scores the labels the sheet saves
against the check's size and pass mark.

The check is for one library, since each has its own list: ``--library``
names it when the copy holds more than one with works to judge. A work is a
current item of that library, as the correctness sheet reads them
(``correctness_sample._WORKS_SQL``). Its genres are read with the product's
own reading: ``evaluate_report``'s genres result through the library's
current list (``current_genre_list``: the shipped list with the library's own
changes), under the case's policy and with the level fills its stored set
names, as the live path replays a set, then the election Automatic makes on a
genres result (``select_automatic_taxonomy_candidate``, with the level's
evidence for genres the level filled) and its abstention when the work's
evidence keeps no alternative. Beside a recording nobody accepted, genres
are elected only where ``unaccepted_recording_genre_fill`` allows them, as
``_project_at`` gates them; where it does not, Automatic writes nothing
there, so the work is not in the population even when the list would rename
a genre it holds. That value is what each of
the three later choices (Fill only, Tidy and add, Replace) writes from the
sources. Tidy and add also renames genres already on the book: a held name
the list reads as genres other than itself is shown with what it becomes,
read with ``GenreList.read`` alone. How Tidy and add merges those with the
sources' genres is the later release's policy and is not worked out here.

A work is left out, and counted, when the owner keeps Automatic off its
genres (an answer, a pin or an edit held as the owner's, read by
``owner_keeps_automatic_off``), when its sources share no genre and offer two
lists so Automatic abstains, or when its genres cannot be read. A work whose
list reading writes nothing is not in the population.

The sample is drawn from each medium in proportion to its share of the
population (largest remainder), bottom-k within each over the correctness
sheet's keyed hash, then shown in the seeded order: the sample first, then
the reserve. Not sure brings the next work from the reserve. An AI may judge
first: a labels file it wrote is loaded into the sheet, which then asks only
about the works it left unanswered, each with what it found. Those stay in the
sample, since dropping them would leave only the easy works. The draw reads
only the population, the seed, the size and the reserve, never the genres,
so ``genre_list_score.py`` draws it again from the labels file and counts
only the works the sheet asked about. The seed is a fresh random one unless
``--seed`` repeats a sheet: a sheet judged again after the list was
corrected from it would measure the works used to correct it. The sheet
holds titles, authors and genres, so it is written owner-only, never inside
the checkout and never over an existing file. Stdout holds the library's
name and counts only.

Usage:
    uv run python scripts/genre_list_sample.py \\
        --database /copy/application.sqlite3 --output ~/ml-labels/genres.html \\
        [--library NAME] [--origin http://localhost:8080] [--size 100] \\
        [--reserve 30] [--seed N]
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import secrets
import sqlite3
import sys
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TextIO, cast

from mechanical_librarian.adapters.persistence.decisions import (
    owner_keeps_automatic_off,
)
from mechanical_librarian.adapters.persistence.genre_lists import current_genre_list
from mechanical_librarian.adapters.persistence.metadata_policy import (
    SQLiteMetadataPolicyRepository,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.field_value_comparison import (
    audiobook_format_only_genres,
)
from mechanical_librarian.domain.genre_list import GenreList
from mechanical_librarian.domain.identifiers import canonical_json
from mechanical_librarian.domain.metadata_report import (
    AUDIO_FILE_FORMATS,
    MetadataReport,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.owner_settings import (
    LOCAL_SOURCE_LABELS,
    provider_label,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalAlternative,
    ProposalSet,
    ProposalValueKind,
    canonical_target_fields,
    evaluate_report,
    level_fill_evidence,
)
from mechanical_librarian.domain.rich_metadata_preview import (
    select_automatic_taxonomy_candidate,
    unaccepted_recording_genre_fill,
)

# Direct execution puts scripts/ on sys.path; the test import resolves the
# scripts namespace package.
try:
    from scripts import admission_rule_ledger as ledger
    from scripts import correctness_sample as correctness
    from scripts import hardcover_series_sample as series_sample
    from scripts import qualifier_pack
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    import admission_rule_ledger as ledger  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import correctness_sample as correctness  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import hardcover_series_sample as series_sample  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import qualifier_pack  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]

# The check's size and pass mark are the owner's to set (ADR-0118, decision
# 10) and are not chosen yet: 100 books with at most 4 wrong is the
# recommendation on the open card. PENDING the owner's answer.
CHECK_SIZE = 100
MOST_WRONG = 4

LABELS_SCHEMA = "genre-list-check-labels-v1"
LABELS_FILE = "genre-list-check-labels.json"
NOTE_LENGTH = 1000
DEFAULT_RESERVE = 30
# A fresh seed is drawn below this when --seed is not given.
SEED_RANGE = 1_000_000
# The sheet's script holds its seed as a number, which past this rounds: its
# labels file would name another draw.
MOST_SEED = 2**53 - 1
DEFAULT_ORIGIN = "http://localhost:8080"
MEDIA = ("ebook", "audiobook")
# Any generation after every stored one: whether the owner keeps Automatic
# off a work's genres when the later release decides them.
_LATER_GENERATION = 2**31
_DESCRIPTION = (
    "Write a private sheet for checking the genres your library's genre list "
    "would write on a random sample of works. Reads a copy of the application "
    "database and writes only the --output file."
)


@dataclass(frozen=True, slots=True)
class GenreWork:
    """One work the list would write genres on, and what the sheet shows."""

    key: str
    library: str
    item_id: str
    review_case_id: str | None
    medium: str
    title: str
    authors: str
    held: tuple[str, ...]
    written: tuple[str, ...]
    renamed: tuple[tuple[str, tuple[str, ...]], ...]
    sources: tuple[str, ...]
    digest: str


@dataclass(slots=True)
class Library:
    """One library's population the check draws from, and what was left out
    of it."""

    name: str
    works: list[GenreWork] = field(default_factory=list)
    total: int = 0
    left_out: Counter[str] = field(default_factory=Counter)

    def by_medium(self) -> dict[str, list[GenreWork]]:
        return {
            medium: [work for work in self.works if work.medium == medium]
            for medium in MEDIA
        }


def genres_digest(
    written: tuple[str, ...], renamed: tuple[tuple[str, tuple[str, ...]], ...]
) -> str:
    """The fingerprint a label is bound to: what the list would write."""
    return hashlib.sha256(
        canonical_json(
            {
                "renamed": [[name, list(genres)] for name, genres in renamed],
                "written": list(written),
            }
        ).encode("utf-8")
    ).hexdigest()


def _renamed(
    held: tuple[str, ...], reader: GenreList
) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Each genre on the book that the list reads as other genres."""
    renamed = []
    for name in held:
        genres = reader.read(name)
        if genres and genres != (name,):
            renamed.append((name, genres))
    return tuple(renamed)


def _source_names(report: MetadataReport, candidate: ProposalAlternative) -> list[str]:
    """The names the elected genres were read from, each with its source."""
    named: dict[str, tuple[str, str]] = {
        claim.reference: (
            str(claim.canonical),
            LOCAL_SOURCE_LABELS.get(claim.basis, "Book file"),
        )
        for claim in report.local_claims
        if claim.canonical is not None
    }
    for provider in report.providers:
        for found in (*provider.candidates, *provider.identity_refused_candidates):
            for claim in found.claims:
                if claim.value is not None:
                    named[claim.reference] = (
                        str(claim.value),
                        provider_label(provider.authority),
                    )
    lines = []
    for reference in candidate.evidence_references:
        if reference in named:
            name, source = named[reference]
            line = f"{name} ({source})"
            if line not in lines:
                lines.append(line)
    return lines


def _destinations(
    connection: sqlite3.Connection, report: MetadataReport, proposal: ProposalSet
) -> dict[str, str] | None:
    """The case's policy destinations, read by the product's own method."""
    reader = cast("Any", SimpleNamespace(_connection=connection))
    return SQLiteMetadataPolicyRepository._policy_destinations_for(
        reader, report, proposal
    )


def _list_alternatives(
    report: MetadataReport, alternatives: tuple[ProposalAlternative, ...]
) -> tuple[ProposalAlternative, ...]:
    """The lists Automatic elects among, as its election filters them."""
    return tuple(
        alternative
        for alternative in alternatives
        if alternative.value.kind is ProposalValueKind.LIST
        and not (
            report.file.format in AUDIO_FILE_FORMATS
            and audiobook_format_only_genres(alternative.value.value)
        )
    )


def _target_text(report: MetadataReport) -> tuple[str, str]:
    """The title and the authors the book holds, for the sheet."""
    fields = {field.destination: field for field in report.target.fields}
    title = fields[TargetDestination.TITLE].value
    authors = fields[TargetDestination.AUTHORS].value
    return (
        title if type(title) is str else "",
        "; ".join(cast("tuple[str, ...]", authors)) if type(authors) is tuple else "",
    )


def read_work(
    connection: sqlite3.Connection,
    row: tuple[object, ...],
    readers: dict[str, GenreList],
) -> GenreWork | str | None:
    """The work, the reason it is left out, or None when nothing is written."""
    case_id, report_text, proposal_text = row[3], row[4], row[5]
    report = MetadataReport.from_json(cast("str", report_text))
    proposal = (
        ProposalSet.from_json(proposal_text) if type(proposal_text) is str else None
    )
    if type(case_id) is str and owner_keeps_automatic_off(
        connection, case_id, ("genres",), _LATER_GENERATION
    ):
        return "owner"
    targets = canonical_target_fields(report.target.fields)
    target = targets[TargetDestination.GENRES]
    if target.state in {
        TargetFieldState.UNLOADED,
        TargetFieldState.MALFORMED,
        TargetFieldState.OVERSIZED,
    }:
        return "unreadable"
    library = report.target.library
    if library not in readers:
        readers[library] = current_genre_list(connection, library)[1].reader
    reader = readers[library]
    held = (
        tuple(cast("tuple[str, ...]", target.value))
        if target.state is TargetFieldState.VALUE and type(target.value) is tuple
        else ()
    )
    renamed = _renamed(held, reader)
    written: tuple[str, ...] = ()
    sources: list[str] = []
    proposed = evaluate_report(
        report,
        None if proposal is None else proposal.resolved_policy_id,
        None if proposal is None else _destinations(connection, report, proposal),
        derived_epoch=0 if proposal is None else proposal.derived_epoch,
        genre_list=reader,
        level_fills=None if proposal is None else proposal.level_fills,
        # Only the stored digest of the reading differs with this, and the
        # check reads the genres alone.
        reads_held_genres=False,
    )
    result = next(
        value
        for value in proposed.results
        if value.destination is TargetDestination.GENRES
    )
    level = level_fill_evidence(report, proposed, TargetDestination.GENRES)
    # Beside a recording nobody accepted, nothing about genres is Automatic
    # unless the product's own fill rule allows it (#2898), so the work is
    # not in the population, renames included.
    if (
        report.audio is not None
        and not admitted_audiobook_identity(report)
        and unaccepted_recording_genre_fill(report, "replace", result, level) is None
    ):
        return None
    # The option only matters for tags; every genres option elects alike.
    candidate, evidence = select_automatic_taxonomy_candidate(
        report, result, "genres", "replace", level
    )
    if candidate is None and len(_list_alternatives(report, evidence.alternatives)) > 1:
        return "two_lists"
    if candidate is not None and evidence.alternatives:
        written = tuple(cast("tuple[str, ...]", candidate.value.value))
        sources = _source_names(report, candidate)
    if written == held:
        written = ()
    if not written and not renamed:
        return None
    title, authors = _target_text(report)
    return GenreWork(
        correctness.work_key(*cast("tuple[str, str, str]", row[:3])),
        library,
        str(row[2]),
        case_id if type(case_id) is str else None,
        "audiobook" if report.file.format in AUDIO_FILE_FORMATS else "ebook",
        title,
        authors,
        held,
        written,
        renamed,
        tuple(sources),
        genres_digest(written, renamed),
    )


def read_library(connection: sqlite3.Connection) -> dict[str, Library]:
    """Each library's current works the list would write genres on, in one
    read."""
    connection.execute("BEGIN")
    try:
        owner = ledger._owner_decisions(connection) or {}
        libraries: dict[str, Library] = {}
        readers: dict[str, GenreList] = {}
        for row in connection.execute(correctness._WORKS_SQL).fetchall():
            name = str(row[1])
            library = libraries.setdefault(name, Library(name))
            library.total += 1
            case_id = row[3]
            if case_id is not None and "genres" in owner.get(case_id, {}):
                library.left_out["owner"] += 1
                continue
            read = read_work(connection, tuple(row), readers)
            if type(read) is str:
                library.left_out[read] += 1
            elif read is not None:
                library.works.append(cast("GenreWork", read))
        return libraries
    finally:
        connection.execute("ROLLBACK")


def read_copy(database: Path) -> dict[str, Library]:
    connection = correctness.open_copy(database)
    try:
        return read_library(connection)
    except (
        sqlite3.Error,
        ValueError,
        KeyError,
        StopIteration,
        MetadataReportError,
    ) as error:
        raise SystemExit(series_sample._UNREADABLE) from error
    finally:
        connection.close()


def choose_library(libraries: Mapping[str, Library], name: str | None) -> Library:
    """The library the check is for, or the refusal: ``name`` must be one the
    copy holds, and is needed when more than one has works to judge."""
    if name is not None:
        if name not in libraries:
            raise SystemExit(
                f"This copy holds no library named {name}. " + _names(sorted(libraries))
            )
        return libraries[name]
    judged = sorted(key for key, library in libraries.items() if library.works)
    choices = judged or sorted(libraries)
    if len(choices) == 1:
        return libraries[choices[0]]
    if not choices:
        return Library("")
    raise SystemExit(
        "This copy holds more than one library with works to judge. Name one "
        "with --library. " + _names(choices)
    )


def _names(names: list[str]) -> str:
    if not names:
        return "It holds no library."
    return "Its libraries: " + ", ".join(names) + "."


def shortfall(library: Library, size: int) -> str:
    """The sentence for a library with fewer works to judge than the size."""
    if len(library.works) >= size:
        return ""
    return (
        f"Only {qualifier_pack.counted(len(library.works), 'work')} can be "
        f"judged, fewer than {size:,}. The check cannot pass at this size."
    )


def allocate(counts: Mapping[str, int], total: int) -> dict[str, int]:
    """`total` split across media in proportion to `counts`, by largest
    remainder, none above its count; the earlier medium wins a tie."""
    population = sum(counts.values())
    take = min(total, population)
    if population == 0:
        return {medium: 0 for medium in counts}
    shares = {medium: take * count / population for medium, count in counts.items()}
    allocated = {medium: int(share) for medium, share in shares.items()}
    order = sorted(counts, key=lambda medium: -(shares[medium] - allocated[medium]))
    for medium in order[: take - sum(allocated.values())]:
        allocated[medium] += 1
    return allocated


def draw_sample(
    library: Library, seed: int, size: int, reserve: int
) -> tuple[list[GenreWork], dict[str, int], dict[str, int]]:
    """The works the sheet shows, in order, and each medium's share of the
    sample and of the reserve."""
    by_medium = library.by_medium()
    counts = {medium: len(works) for medium, works in by_medium.items()}
    to_judge = allocate(counts, size)
    left = {medium: counts[medium] - to_judge[medium] for medium in MEDIA}
    in_reserve = allocate(left, reserve)
    ranked = {
        medium: correctness.draw(works, seed, len(works))
        for medium, works in by_medium.items()
    }
    first = [work for medium in MEDIA for work in ranked[medium][: to_judge[medium]]]
    rest = [
        work
        for medium in MEDIA
        for work in ranked[medium][
            to_judge[medium] : to_judge[medium] + in_reserve[medium]
        ]
    ]
    return (
        correctness.draw(first, seed, len(first))
        + correctness.draw(rest, seed, len(rest)),
        to_judge,
        in_reserve,
    )


def sample_code(
    library: str, seed: int, size: int, reserve: int, works: list[GenreWork]
) -> str:
    """Binds a labels file to the sheet's draw: the library, the seed, the
    size, the reserve and the works in order, never their genres."""
    return hashlib.sha256(
        canonical_json(
            {
                "library": library,
                "reserve": reserve,
                "seed": seed,
                "size": size,
                "works": [work.key for work in works],
            }
        ).encode("utf-8")
    ).hexdigest()


_STYLE = """
.work{max-width:760px}
.reference{color:var(--muted);margin:0 0 12px}
.work h2:focus{outline:none}
.work h2:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
.work h3{margin:12px 0 4px}
.work ul{margin:0 0 8px;padding-left:1.2rem}
.work li{overflow-wrap:anywhere;margin:2px 0}
.empty,.secondary{color:var(--muted)}
.byline{margin:0 0 4px;overflow-wrap:anywhere}
fieldset.question{margin-top:16px}
fieldset.question p{margin:0 0 4px;color:var(--muted)}
.shortfall,.found{font-weight:600}
"""

_SHEET_SCRIPT = r"""
const key = "genre-list-check-" + CODE;
const saved = load(key);
const state = saved && saved.answers ? saved : {answers: {}, position: 0};
const answerNames = {right: "Right", wrong: "Wrong", not_sure: "Not sure"};
const TOTAL = Math.min(SIZE, WORKS.length);
// An answer is kept with the genres it was given for. A sheet made again
// after the list changed has the same code, so an answer whose genres the
// list now writes otherwise is dropped, as Load drops it.
function entry(w) {
  const given = state.answers[w.key];
  return given && given.digest === w.digest ? given : undefined;
}
function answer(w) {
  const given = entry(w); return given && given.answer ? given.answer : undefined;
}
// An AI that judged first leaves a work it could not settle unanswered, so
// the work stays in the sample and comes to the owner. It answers with a note
// of what it found and never says Not sure, which would bring in a work from
// the reserve. The scorer refuses the same entries.
function readable(one) {
  return !!one && typeof one === "object" && typeof one.key === "string"
    && typeof one.digest === "string" && typeof one.note === "string"
    && Array.from(one.note).length <= NOTE_LENGTH
    && (one.by === "owner" ? Object.hasOwn(answerNames, one.answer)
      : one.by === "ai" && (one.answer === null
        || ((one.answer === "right" || one.answer === "wrong")
          && /[^ \t\n\r]/.test(one.note))));
}
function byAI(w) { const given = entry(w); return !!given && given.by === "ai"; }
function keep(given) {
  const byKey = {};
  WORKS.forEach(w => { byKey[w.key] = w; });
  state.answers = {};
  let dropped = 0;
  given.forEach(one => {
    const w = byKey[one.key];
    if (!w) return;
    if (one.digest === w.digest) {
      state.answers[w.key] = {answer: one.answer, digest: w.digest, by: one.by,
        note: one.note};
    } else if (one.answer !== null) dropped += 1;
  });
  return dropped;
}
function droppedText(count) {
  return count === 0 ? "" : "The genres of " + count + (count === 1 ? " work" : " works")
    + " changed since you judged them. Judge them again.";
}
function opening() {
  const open = active().findIndex(w => !answer(w));
  state.position = open < 0 ? Math.max(active().length - 1, 0) : open;
}
const kept = state.answers;
const droppedOnOpen = keep(Object.keys(kept)
  .map(workKey => ({key: workKey, ...kept[workKey]})).filter(readable));
if (droppedOnOpen) { opening(); persist(key, state); }
function active() {
  return WORKS.filter(w => answer(w) !== "not_sure").slice(0, SIZE);
}
function current() {
  const list = active(); return list[Math.min(state.position, list.length - 1)];
}
function judged() {
  return active().filter(w => answer(w)).length;
}
function show() {
  const count = judged();
  const unsure = WORKS.filter(w => answer(w) === "not_sure").length;
  const ai = active().filter(w => answer(w) && byAI(w)).length;
  let text = count + " of " + TOTAL + " judged" + (ai ? " (" + ai + " by AI)" : "")
    + ", " + unsure + " not sure.";
  if (TOTAL && count >= TOTAL) {
    text += " All " + TOTAL + " works are judged. Press Save labels.";
  }
  const progress = document.getElementById("progress");
  if (progress.textContent !== text) progress.textContent = text;
}
function list(card, heading, values, empty, className) {
  const title = document.createElement("h3");
  title.textContent = heading; card.appendChild(title);
  if (!values.length) {
    const p = document.createElement("p");
    p.className = "empty"; p.textContent = empty; card.appendChild(p); return;
  }
  const ul = document.createElement("ul");
  if (className) ul.className = className;
  values.forEach(value => {
    const li = document.createElement("li"); li.textContent = value; ul.appendChild(li);
  });
  card.appendChild(ul);
}
function draw(focus) {
  const main = document.querySelector("main");
  main.textContent = "";
  const all = active();
  const w = current();
  if (!w) {
    const note = document.createElement("p");
    note.textContent = "No works are left in reserve.";
    main.appendChild(note); show(); return;
  }
  const card = document.createElement("article");
  card.className = "work"; card.id = "work";
  const heading = document.createElement("h2");
  heading.tabIndex = -1;
  heading.textContent = "Work " + (all.indexOf(w) + 1) + " of " + TOTAL;
  card.appendChild(heading);
  const reference = document.createElement("p");
  reference.className = "reference";
  reference.textContent = w.medium + " ";
  if (w.link) {
    const link = document.createElement("a");
    link.href = w.link; link.target = "_blank"; link.rel = "noreferrer";
    link.textContent = "Open in Mechanical Librarian";
    reference.appendChild(link);
  }
  card.appendChild(reference);
  const title = document.createElement("p");
  title.className = "byline";
  const strong = document.createElement("strong");
  strong.textContent = w.title || "Untitled";
  title.appendChild(strong);
  if (w.authors) title.appendChild(document.createTextNode(" by " + w.authors));
  card.appendChild(title);
  list(card, "Genres it would write", w.written,
    "None from the sources.");
  if (w.renamed.length) {
    list(card, "Genres on the book it would rename",
      w.renamed.map(r => r[0] + " becomes " + r[1].join(", ")), "", "");
  }
  list(card, "Genres on the book now", w.held, "None.");
  if (w.sources.length) {
    list(card, "Read from these source names", w.sources, "", "secondary");
  }
  if (byAI(w)) {
    const found = document.createElement("p");
    found.className = "found";
    found.textContent = answer(w)
      ? "AI judged this from public sources. Change it if you disagree."
      : "AI could not settle this one.";
    card.appendChild(found);
  }
  if (entry(w) && entry(w).note) {
    list(card, "What AI found", [entry(w).note], "", "secondary");
  }
  const set = document.createElement("fieldset");
  set.className = "question";
  const legend = document.createElement("legend");
  legend.textContent = "Do all the genres it would write belong to this book?";
  set.appendChild(legend);
  const hint = document.createElement("p");
  hint.textContent = "Right when every one belongs. Wrong when any does not. "
    + "A missing genre is not wrong. Not sure brings in another work.";
  set.appendChild(hint);
  Object.keys(answerNames).forEach(value => {
    const label = document.createElement("label");
    const input = document.createElement("input");
    input.type = "radio"; input.name = "answer"; input.value = value;
    input.checked = answer(w) === value;
    input.addEventListener("change", () => {
      state.answers[w.key] = {answer: value, digest: w.digest, by: "owner",
        note: entry(w) ? entry(w).note : ""};
      set.classList.remove("missing");
      persist(key, state);
      if (keeping) say("");
      if (value === "not_sure") { draw(true); return; }
      show();
    });
    const span = document.createElement("span");
    span.textContent = answerNames[value];
    label.appendChild(input); label.appendChild(span); set.appendChild(label);
  });
  card.appendChild(set);
  const note = document.createElement("p");
  note.className = "note"; note.setAttribute("aria-live", "polite");
  card.appendChild(note);
  main.appendChild(card);
  show();
  if (focus) heading.focus();
}
document.getElementById("next").addEventListener("click", () => {
  const w = current();
  if (!w) return;
  if (!answer(w)) {
    document.querySelector("#work fieldset").classList.add("missing");
    document.querySelector("#work .note").textContent =
      "Answer the question before the next work.";
    return;
  }
  // Next passes the works AI judged; Previous still shows them.
  const all = active();
  let next = state.position + 1;
  while (next < all.length - 1 && answer(all[next]) && byAI(all[next])) next += 1;
  state.position = Math.min(next, SIZE - 1);
  persist(key, state); draw(true);
  window.scrollTo(0, 0);
});
document.getElementById("previous").addEventListener("click", () => {
  state.position = Math.max(Math.min(state.position, active().length - 1) - 1, 0);
  persist(key, state); draw(true);
});
document.getElementById("save").addEventListener("click", () => {
  const works = WORKS.filter(entry).map(w => (
    {key: w.key, digest: w.digest, answer: entry(w).answer, by: entry(w).by,
      note: entry(w).note}));
  download(LABELS_FILE, {schema_version: SCHEMA, sample_code: CODE,
    library: LIBRARY, seed: SEED, size: SIZE, reserve: RESERVE, works});
  say("Saved to your downloads.");
});
const input = document.getElementById("load-file");
document.getElementById("load").addEventListener("click", () => input.click());
input.addEventListener("change", () => {
  const file = input.files && input.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = () => {
    input.value = "";
    let value = null;
    try { value = JSON.parse(reader.result); } catch (error) {}
    if (!value || value.schema_version !== SCHEMA || !Array.isArray(value.works)
      || !value.works.every(readable)
      || new Set(value.works.map(w => w.key)).size !== value.works.length) {
      say("That file is not a labels file from this sheet. Choose one that "
        + "Save labels downloaded."); return;
    }
    if (value.sample_code !== CODE) {
      say("Those labels belong to another sheet. Load the file saved from this sheet.");
      return;
    }
    const dropped = keep(value.works);
    opening();
    persist(key, state); draw(true);
    say(["Loaded the labels in " + file.name + ".", droppedText(dropped)]
      .filter(Boolean).join(" "));
  };
  reader.readAsText(file);
});
draw(false);
if (droppedOnOpen) say(droppedText(droppedOnOpen));
"""


def render_sheet(
    library: Library,
    works: list[GenreWork],
    seed: int,
    size: int,
    reserve: int,
    origin: str,
) -> str:
    """A self-contained page: no network; every value set as text."""
    data = [
        {
            "key": work.key,
            "medium": "Audiobook" if work.medium == "audiobook" else "Ebook",
            "title": work.title,
            "authors": work.authors,
            "held": list(work.held),
            "written": list(work.written),
            "renamed": [[name, list(genres)] for name, genres in work.renamed],
            "sources": list(work.sources),
            "digest": work.digest,
            "link": None
            if work.review_case_id is None
            else f"{origin}/library?lens=all&preview={work.review_case_id}"
            "&field=genres",
        }
        for work in works
    ]
    code = sample_code(library.name, seed, size, reserve, works)
    script = (
        f"const NOTE_LENGTH={NOTE_LENGTH};"
        f"const SCHEMA={json.dumps(LABELS_SCHEMA)};"
        f"const LABELS_FILE={json.dumps(LABELS_FILE)};"
        f"const CODE={json.dumps(code)};"
        f"const LIBRARY={qualifier_pack._script_json(library.name)};"
        f"const SEED={seed};const SIZE={size};const RESERVE={reserve};"
        f"const WORKS={qualifier_pack._script_json(data)};"
        f"const NOT_KEEPING={json.dumps(qualifier_pack.NOT_KEEPING)};"
        f"{correctness._store_script()}{_SHEET_SCRIPT}"
    )
    title = "Check the genre list"
    short = shortfall(library, size)
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"{qualifier_pack._CSP}<title>{html.escape(title)}</title>"
        f"<style>{qualifier_pack._SHEET_STYLE}{_STYLE}</style></head><body>"
        f'<header><h1>{html.escape(title)}</h1><div class="status">'
        '<span id="progress" aria-live="polite"></span>'
        '<button type="button" id="previous" class="quiet">Previous work</button>'
        '<button type="button" id="next">Next work</button>'
        '<button type="button" id="save">Save labels</button>'
        '<button type="button" id="load">Load labels file</button>'
        '<input type="file" id="load-file" accept=".json,application/json" hidden>'
        '<span id="saved" aria-live="polite"></span></div>'
        "<p>Say whether the genres the genre list would write belong to this "
        "book. Right when every one of them belongs, Wrong when any does not. "
        f"A missing genre is not wrong. {qualifier_pack._KEEPING}</p>"
        f'<p class="reference">Library: {html.escape(library.name)}. '
        f"Seed {seed}.</p>"
        + (f'<p class="shortfall">{html.escape(short)}</p>' if short else "")
        + f"</header><main></main><script>{script}</script></body></html>"
    )


def _counts(allocated: Mapping[str, int]) -> str:
    return (
        f"{qualifier_pack.counted(allocated['ebook'], 'ebook')} and "
        f"{qualifier_pack.counted(allocated['audiobook'], 'audiobook')}"
    )


def _library_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--library",
        help="the library to check, needed when the copy holds more than one "
        "with works to judge",
    )


def _seed(value: str) -> int:
    seed = correctness._seed(value)
    if abs(seed) > MOST_SEED:
        raise argparse.ArgumentTypeError(
            f"give a whole number from -{MOST_SEED} to {MOST_SEED}"
        )
    return seed


def main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(description=_DESCRIPTION)
    parser.add_argument(
        "--database", required=True, type=Path, help="a copy of application.sqlite3"
    )
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="a new file outside the checkout for the sheet (owner-only)",
    )
    _library_argument(parser)
    parser.add_argument(
        "--origin",
        default=DEFAULT_ORIGIN,
        type=series_sample._origin,
        help=f"the address you open Mechanical Librarian at (default {DEFAULT_ORIGIN})",
    )
    parser.add_argument(
        "--size",
        default=CHECK_SIZE,
        type=series_sample._limit,
        help=f"how many works to judge (default {CHECK_SIZE})",
    )
    parser.add_argument(
        "--reserve",
        default=DEFAULT_RESERVE,
        type=correctness._reserve,
        help=f"how many more works replace ones you are not sure of "
        f"(default {DEFAULT_RESERVE})",
    )
    parser.add_argument(
        "--seed",
        type=_seed,
        help="the seed of a sheet to make again (default a new random one). "
        "Never use it after you change the list",
    )
    arguments = parser.parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    seed = secrets.randbelow(SEED_RANGE) if arguments.seed is None else arguments.seed
    target = correctness.private_target(arguments.output)
    library = choose_library(read_copy(arguments.database), arguments.library)
    sampled, to_judge, in_reserve = draw_sample(
        library, seed, arguments.size, arguments.reserve
    )
    correctness.write_private(
        target,
        render_sheet(
            library, sampled, seed, arguments.size, arguments.reserve, arguments.origin
        ),
    )
    population = {medium: len(works) for medium, works in library.by_medium().items()}
    left_out = library.left_out
    short = shortfall(library, arguments.size)
    output.write(
        f"Library {library.name}: "
        f"{qualifier_pack.counted(library.total, 'work')}. "
        f"The genre list would write genres on "
        f"{qualifier_pack.counted(len(library.works), 'work')}: "
        f"{_counts(population)}.\n"
        f"Left out: {left_out['owner']:,} whose genres you decided, "
        f"{left_out['two_lists']:,} whose sources share no genre, "
        f"{left_out['unreadable']:,} whose genres could not be read.\n"
        f"{sum(to_judge.values()):,} to judge ({_counts(to_judge)}) and "
        f"{sum(in_reserve.values()):,} in reserve ({_counts(in_reserve)}).\n"
        + (f"{short}\n" if short else "")
        + f"Seed {seed}, size {arguments.size}, reserve {arguments.reserve}.\n"
        "Wrote the sheet.\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
