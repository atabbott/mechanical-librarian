"""A private sheet for checking a random sample of works by eye (#2778, #746).

A workbench instrument, deliberately not part of the installed product: run it
from the checkout an install was built from, against a COPY of that install's
application database. It opens the copy read-only and writes one
self-contained HTML sheet, so the owner can say for each field of a seeded
sample of works whether the value it holds once Mechanical Librarian's
decisions apply is right. ``scripts/correctness_score.py`` turns the labels
the sheet saves into each field's share right and its 95% range.

A work is a current library item (``current_review_packages`` other than
``report_only``, the cold-start report's work count). Its key is the sha256 of
the canonical JSON ``[connection, library, item]``, which a rescan keeps. Each
field in scope falls in the first group that holds it:

- ``owner``: the owner decision that labels the field on the work's current
  review case (``admission_rule_ledger._owner_decisions``). Never asked.
- ``needs_you``: an open Attention field on stored state (the cold-start
  report's stored-attention read). Never asked; left out of the share.
- ``changed``: the field's latest-generation automatic decision is a
  candidate that fills or replaces the value
  (``settled_library_report._decision_kind``) and the owner does not keep
  Automatic off it or another field of its bundle (``owner_keeps_automatic_off``
  with the next generation, as the review projection reads it).
- ``kept``: that decision keeps the current value, or its candidate is the
  value the field already holds.
- ``none``: everything else.

The value judged for ``changed`` is the value Automatic writes, read with the
review projection's own ``_automatic_decision_value`` (an audiobook's
series candidate writes its first membership, an add keeps the values already
there, an audiobook's tags are a union of its sources). Otherwise it is the
case's report's target value (the package's report without a case). An empty field
is judged too. A ``kept`` or ``none`` field whose target value is unloaded,
malformed or oversized is ``unreadable``: counted, never asked. So is a
``changed`` field whose written value cannot be worked out from the copy.
Narrators are left out on an EPUB, as the product leaves them out. ISBN, ASIN,
cover and explicit are out of scope.

The sample is bottom-k over a keyed hash: works ordered by
sha256(``f"{seed}\\0{key}"``), the first ``--size`` to check and ``--reserve``
more, in order, to replace skipped ones. A later copy drawn with the same seed
keeps the works both copies hold in the same order.

The sheet holds titles and values, so it is written owner-only, never inside
the checkout and never over an existing file. It shows no Mechanical
Librarian link and nothing that says where a value came from. Stdout holds
counts only.

Usage:
    uv run python scripts/correctness_sample.py \\
        --database /copy/application.sqlite3 --output ~/ml-labels/correctness.html \\
        [--audiobookshelf-origin https://abs.example] [--size 50] [--reserve 10] \\
        [--seed 746]
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import sqlite3
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Protocol, TextIO, TypeVar, cast
from urllib.parse import quote

from mechanical_librarian.adapters.persistence.decisions import (
    owner_keeps_automatic_off,
)
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    _automatic_decision_value,
)
from mechanical_librarian.adapters.persistence.genre_lists import proposal_genre_list
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.identifiers import canonical_json
from mechanical_librarian.domain.metadata_report import (
    PREPARED_EBOOK_FORMATS,
    MetadataReport,
    TargetDestination,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalSet,
    canonical_target_fields,
)
from mechanical_librarian.domain.readable_activity import destination_label
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet

# Direct execution puts scripts/ on sys.path; the test import resolves the
# scripts namespace package.
try:
    from scripts import admission_rule_ledger as ledger
    from scripts import cold_start_report as cold_start
    from scripts import hardcover_series_sample as series_sample
    from scripts import qualifier_pack
    from scripts import relaxation_label_sample as relaxation
    from scripts import settled_library_report as settled
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    import admission_rule_ledger as ledger  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import cold_start_report as cold_start  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import hardcover_series_sample as series_sample  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import qualifier_pack  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import relaxation_label_sample as relaxation  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
    import settled_library_report as settled  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]

ROOT = Path(__file__).resolve().parents[1]
LABELS_SCHEMA = "library-correctness-labels-v1"
DEFAULT_SIZE = 50
DEFAULT_RESERVE = 10
DEFAULT_SEED = 746
MAX_RESERVE = 500
_INSIDE_CHECKOUT = (
    "The --output path is inside the checkout. Give a path outside it, such as "
    "one in your home folder."
)
_EXISTS = "A file already exists at the --output path. Give a new path."
FIELDS = (
    "title",
    "subtitle",
    "authors",
    "narrators",
    "series",
    "genres",
    "tags",
    "publisher",
    "publishedYear",
    "publishedDate",
    "language",
    "description",
)
# The groups a field's share is estimated from; owner is right by definition.
SAMPLED = ("changed", "kept", "none")
GROUPS = ("owner", *SAMPLED, "needs_you", "unreadable")
_UNREADABLE_STATES = frozenset(
    {TargetFieldState.UNLOADED, TargetFieldState.MALFORMED, TargetFieldState.OVERSIZED}
)
_DESCRIPTION = (
    "Write a private sheet for checking a random sample of works by eye. Reads "
    "a copy of the application database and writes only the --output file."
)
# Every current work with its case, the case's report (the package's without
# one), the case's proposal set and the case itself, in item order.
_WORKS_SQL = (
    "SELECT ml.connection_name,ml.library_name,ml.item_id,ml.review_case_id,"
    "COALESCE(case_report.document,package_report.document),ps.document,"
    "rc.document "
    "FROM current_review_packages ml "
    "JOIN metadata_reports package_report ON package_report.report_id=ml.report_id "
    "LEFT JOIN review_cases rc ON rc.review_case_id=ml.review_case_id "
    "LEFT JOIN metadata_reports case_report ON case_report.report_id=rc.report_id "
    "LEFT JOIN proposal_sets ps ON ps.proposal_set_id=rc.proposal_set_id "
    "WHERE ml.outcome!='report_only' "
    "ORDER BY ml.connection_name,ml.library_name,ml.item_id"
)
# Each current case's latest-generation automatic decision per field.
_DECISIONS_SQL = (
    "SELECT decision.review_case_id,decision.destination,decision.policy_generation,"
    "json_extract(decision.document,'$.outcome'),"
    "json_extract(decision.document,'$.candidate_id'),"
    "json_extract(decision.document,'$.bundle_id'),decision.document "
    "FROM automatic_decisions decision "
    "JOIN current_review_packages ml ON ml.review_case_id=decision.review_case_id "
    "WHERE " + cold_start.LATEST_AUTOMATIC_DECISION_SQL + " ORDER BY decision.rowid"
)
# Every field of one automatic bundle on the case, whatever each member
# decided, as the review projection reads a bundle.
_BUNDLE_SQL = (
    "SELECT destination FROM automatic_decisions WHERE review_case_id=? "
    "AND json_extract(document,'$.bundle_id')=?"
)
# The outcome sets the case's automatic decisions came from, as the review
# projection reads them for the value each decision writes.
_SOURCES_SQL = (
    "SELECT DISTINCT outcome_set.document, outcome_set.evaluated_at, "
    "outcome_set.outcome_set_id FROM automatic_decisions decision "
    "JOIN shadow_decision_outcomes outcome_set "
    "ON outcome_set.review_case_id=decision.review_case_id "
    "JOIN json_each(outcome_set.document,'$.outcomes') outcome "
    "ON json_extract(outcome.value,'$.outcome_id')="
    "json_extract(decision.document,'$.source_outcome_id') "
    "WHERE decision.review_case_id=? "
    "ORDER BY outcome_set.evaluated_at,outcome_set.outcome_set_id"
)


@dataclass(frozen=True, slots=True)
class Field:
    """One field of one work: its group and, when asked, what the sheet shows."""

    group: str
    lines: tuple[str, ...] = ()
    digest: str | None = None


@dataclass(frozen=True, slots=True)
class Work:
    key: str
    item_id: str
    file_format: str
    fields: Mapping[str, Field]


def work_key(connection_name: str, library: str, item: str) -> str:
    return hashlib.sha256(
        canonical_json([connection_name, library, item]).encode("utf-8")
    ).hexdigest()


def value_digest(destination: str, lines: tuple[str, ...]) -> str:
    return hashlib.sha256(
        canonical_json(
            {
                "destination": destination,
                "empty": not lines,
                "value": list(lines) if lines else None,
            }
        ).encode("utf-8")
    ).hexdigest()


class _PlainText(HTMLParser):
    """A description's text: tags dropped, entities read, blocks on new lines."""

    _BREAKS = frozenset({"br", "p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._BREAKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._BREAKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def _lines(destination: str, value: object) -> tuple[str, ...]:
    """The value as the sheet shows it: one line per list entry or paragraph."""
    if type(value) is str:
        if destination != "description":
            return (value,) if value.strip() else ()
        parser = _PlainText()
        parser.feed(value)
        parser.close()
        return tuple(
            " ".join(line.split())
            for line in "".join(parser.parts).splitlines()
            if line.strip()
        )
    if type(value) in {tuple, list}:
        return tuple(_entry(entry) for entry in cast("tuple[object, ...]", value))
    return ()


def _entry(entry: object) -> str:
    """One list entry; a series membership reads "Name #sequence"."""
    if type(entry) is TargetSeries:
        name, sequence = entry.name, entry.sequence
    elif type(entry) is dict:
        # A decided series value carries each membership as its data.
        name = cast("str", entry["name"])
        sequence = cast("str | None", entry.get("sequence"))
    else:
        return cast("str", entry)
    return f"{name} #{sequence}" if sequence else name


def _shown(destination: str, value: object) -> tuple[tuple[str, ...], str]:
    lines = _lines(destination, value)
    return lines, value_digest(destination, lines)


class _Written:
    """The value each of one case's candidate decisions writes, read as the
    review projection reads it: the decision bound to the outcome set of its
    own policy generation (#1575)."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        case_text: object,
        report: MetadataReport,
        proposal: ProposalSet,
    ) -> None:
        self._connection = connection
        self._case_text = case_text
        self._report = report
        self._proposal = proposal
        self._read: tuple[ReviewCase, dict[tuple[int, str], ShadowOutcomeSet]] | None
        self._read = None

    def value(self, decision_text: object) -> object:
        """The value the decision writes, unwrapped from its ``{"kind",
        "value"}``; ValueError when the copy does not hold what it takes to
        work it out."""
        if self._read is None:
            case = ReviewCase.from_json(cast("str", self._case_text))
            self._read = (
                case,
                {
                    (source.policy_generation, field.outcome_id): source
                    for (document, *_) in self._connection.execute(
                        _SOURCES_SQL, (case.review_case_id,)
                    )
                    for source in (ShadowOutcomeSet.from_json(document),)
                    for field in source.outcomes
                },
            )
        case, sources = self._read
        decision = AutomaticDecision.from_json(cast("str", decision_text))
        value = _automatic_decision_value(
            decision,
            case,
            self._report,
            self._proposal,
            sources[(decision.policy_generation, decision.source_outcome_id)],
            proposal_genre_list(
                self._connection,
                self._proposal.proposal_set_id,
                self._report.target.library,
            )[1],
        )
        if type(value) is not dict or set(value) != {"kind", "value"}:
            raise ValueError("no decided value")
        return value["value"]


def _work_fields(
    connection: sqlite3.Connection,
    row: tuple[object, ...],
    owner: Mapping[str, object],
    attention: frozenset[str],
    decisions: Mapping[str, tuple[int, object, object, object, object]],
) -> tuple[str, dict[str, Field]]:
    """The file format and each field in scope's group and shown value."""
    case_id, report_text, proposal_text = row[3], row[4], row[5]
    report = MetadataReport.from_json(cast("str", report_text))
    targets = canonical_target_fields(report.target.fields)
    proposal = (
        ProposalSet.from_json(proposal_text) if type(proposal_text) is str else None
    )
    written = (
        None if proposal is None else _Written(connection, row[6], report, proposal)
    )
    fields: dict[str, Field] = {}
    for destination in FIELDS:
        if destination == "narrators" and report.file.format in PREPARED_EBOOK_FORMATS:
            continue
        if destination in owner:
            fields[destination] = Field("owner")
            continue
        if destination in attention:
            fields[destination] = Field("needs_you")
            continue
        group = "none"
        decision = decisions.get(destination)
        if decision is not None and written is not None:
            generation, outcome, candidate, bundle, document = decision
            kind = settled._decision_kind(
                destination, outcome, candidate, report_text, proposal_text
            )
            if kind in {"fill", "replace"}:
                members = (
                    {destination}
                    if bundle is None
                    else {
                        str(value)
                        for (value,) in connection.execute(
                            _BUNDLE_SQL, (case_id, bundle)
                        )
                    }
                )
                if not owner_keeps_automatic_off(
                    connection, cast("str", case_id), members, generation + 1
                ):
                    try:
                        value = written.value(document)
                    except (
                        ValueError,
                        KeyError,
                        TypeError,
                        StopIteration,
                        MetadataReportError,
                    ):
                        # The copy cannot say what Automatic writes here.
                        fields[destination] = Field("unreadable")
                        continue
                    lines, digest = _shown(destination, value)
                    fields[destination] = Field("changed", lines, digest)
                    continue
            elif kind in {"keep", "same_as_current"}:
                group = "kept"
        target = targets[TargetDestination(destination)]
        if target.state in _UNREADABLE_STATES:
            fields[destination] = Field("unreadable")
            continue
        lines, digest = _shown(destination, target.value)
        fields[destination] = Field(group, lines, digest)
    return report.file.format, fields


def read_library(connection: sqlite3.Connection) -> list[Work]:
    """Every current work's fields, read inside one read transaction."""
    connection.execute("BEGIN")
    try:
        owner = ledger._owner_decisions(connection) or {}
        attention: dict[str, set[str]] = {}
        for row in connection.execute(cold_start._STORED_ATTENTION_FIELD_ROWS_SQL):
            attention.setdefault(row[6], set()).add(row[2])
        decisions: dict[str, dict[str, tuple[int, object, object, object, object]]] = {}
        for (
            case_id,
            destination,
            generation,
            outcome,
            candidate,
            bundle,
            document,
        ) in connection.execute(_DECISIONS_SQL):
            decisions.setdefault(case_id, {})[destination] = (
                generation,
                outcome,
                candidate,
                bundle,
                document,
            )
        works: list[Work] = []
        for row in connection.execute(_WORKS_SQL).fetchall():
            case_id = row[3]
            file_format, fields = _work_fields(
                connection,
                tuple(row),
                owner.get(case_id, {}) if case_id is not None else {},
                frozenset(attention.get(case_id, ())),
                decisions.get(case_id, {}),
            )
            works.append(Work(work_key(*row[:3]), row[2], file_format, fields))
        return works
    finally:
        connection.execute("ROLLBACK")


class Keyed(Protocol):
    @property
    def key(self) -> str: ...


Drawn = TypeVar("Drawn", bound=Keyed)


def draw(works: list[Drawn], seed: int, count: int) -> list[Drawn]:
    """The first `count` works by sha256 of the seed and key: bottom-k."""

    def rank(work: Drawn) -> str:
        return hashlib.sha256(f"{seed}\0{work.key}".encode()).hexdigest()

    return sorted(works, key=rank)[:count]


def sample_code(seed: int, works: list[Work]) -> str:
    """Binds a labels file to the sheet: the seed, keys and asked digests."""
    return hashlib.sha256(
        canonical_json(
            {
                "seed": seed,
                "works": [
                    [
                        work.key,
                        [
                            field.digest
                            for field in work.fields.values()
                            if field.group in SAMPLED
                        ],
                    ]
                    for work in works
                ],
            }
        ).encode("utf-8")
    ).hexdigest()


def open_copy(database: Path) -> sqlite3.Connection:
    """The copy, read-only, or one of the sibling tools' refusals."""
    if not database.is_file():
        raise SystemExit(series_sample._MISSING)
    wal = database.with_name(database.name + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise SystemExit(relaxation._WAL)
    try:
        connection = cold_start._open_read_only(database)
        connection.execute("PRAGMA query_only=ON")
    except sqlite3.Error as error:
        raise SystemExit(series_sample._UNREADABLE) from error
    return connection


def read_copy(database: Path) -> list[Work]:
    connection = open_copy(database)
    try:
        return read_library(connection)
    except (sqlite3.Error, ValueError, KeyError, StopIteration) as error:
        raise SystemExit(series_sample._UNREADABLE) from error
    finally:
        connection.close()


_STYLE = """
.work{max-width:760px}
.reference{color:var(--muted);margin:0 0 12px}
.value{white-space:pre-wrap;overflow-wrap:anywhere;margin:0 0 4px}
.value.empty{color:var(--muted)}
#paused{font-weight:600}
"""

_SHEET_SCRIPT = r"""
const key = "library-correctness-" + CODE;
const saved = load(key);
const state = saved && saved.answers && saved.status && saved.seconds ? saved
  : {answers: {}, status: {}, seconds: {}, position: 0};
state.paused = false;
const answerNames = {right: "Right", wrong: "Wrong", not_sure: "Not sure"};
const TOTAL = Math.min(SIZE, WORKS.length);
function active() {
  return WORKS.filter(w => state.status[w.key] !== "skipped").slice(0, SIZE);
}
function current() { const list = active(); return list[Math.min(state.position, list.length - 1)]; }
function answered(w) {
  const given = state.answers[w.key] || {};
  return w.fields.every(f => given[f.destination]);
}
function show() {
  const checked = WORKS.filter(w => state.status[w.key] === "checked").length;
  const skipped = WORKS.filter(w => state.status[w.key] === "skipped").length;
  const seconds = WORKS.reduce((sum, w) => sum + (state.seconds[w.key] || 0), 0);
  const minutes = Math.floor(seconds / 60);
  let text = checked + " checked, " + skipped + " skipped, "
    + minutes + (minutes === 1 ? " minute." : " minutes.");
  if (TOTAL && checked >= TOTAL) {
    text += " All " + TOTAL + " works are checked. Press Save labels.";
  }
  const progress = document.getElementById("progress");
  if (progress.textContent !== text) progress.textContent = text;
}
function draw() {
  const main = document.querySelector("main");
  main.textContent = "";
  document.getElementById("pause").textContent = state.paused ? "Resume" : "Pause";
  if (state.paused) {
    const note = document.createElement("p");
    note.id = "paused"; note.textContent = "Paused.";
    main.appendChild(note); show(); return;
  }
  const list = active();
  const w = current();
  if (!w) {
    const note = document.createElement("p");
    note.textContent = "No works are left in reserve.";
    main.appendChild(note); show(); return;
  }
  const card = document.createElement("article");
  card.className = "work"; card.id = "work";
  const heading = document.createElement("h2");
  heading.textContent = "Work " + (list.indexOf(w) + 1) + " of " + TOTAL;
  card.appendChild(heading);
  const reference = document.createElement("p");
  reference.className = "reference";
  reference.textContent = w.format + " ";
  if (w.link) {
    const link = document.createElement("a");
    link.href = w.link; link.target = "_blank"; link.rel = "noreferrer";
    link.textContent = "Open in Audiobookshelf";
    reference.appendChild(link);
  }
  card.appendChild(reference);
  if (!w.fields.length) {
    const note = document.createElement("p");
    note.textContent = "Nothing to check on this work.";
    card.appendChild(note);
  }
  const given = state.answers[w.key] = state.answers[w.key] || {};
  w.fields.forEach(f => {
    const set = document.createElement("fieldset");
    set.dataset.destination = f.destination;
    const legend = document.createElement("legend");
    legend.textContent = f.label;
    set.appendChild(legend);
    if (f.lines.length) {
      f.lines.forEach(line => {
        const p = document.createElement("p");
        p.className = "value"; p.textContent = line; set.appendChild(p);
      });
    } else {
      const p = document.createElement("p");
      p.className = "value empty"; p.textContent = "Empty"; set.appendChild(p);
    }
    Object.keys(answerNames).forEach(value => {
      const label = document.createElement("label");
      const input = document.createElement("input");
      input.type = "radio"; input.name = f.destination; input.value = value;
      input.checked = given[f.destination] === value;
      input.addEventListener("change", () => {
        given[f.destination] = value;
        set.classList.remove("missing");
        persist(key, state);
        if (keeping) say("");
      });
      const span = document.createElement("span");
      span.textContent = answerNames[value];
      label.appendChild(input); label.appendChild(span); set.appendChild(label);
    });
    card.appendChild(set);
  });
  const note = document.createElement("p");
  note.className = "note"; note.setAttribute("aria-live", "polite");
  card.appendChild(note);
  main.appendChild(card);
  show();
}
let last = Date.now();
const TICK = 1;
const LONGEST_GAP = 300;
function tick() {
  const now = Date.now();
  const w = current();
  const done = TOTAL && WORKS.filter(v => state.status[v.key] === "checked").length >= TOTAL;
  if (!state.paused && w && !done) {
    // A longer gap is a computer asleep, not checking: it counts one tick.
    const gap = (now - last) / 1000;
    state.seconds[w.key] = (state.seconds[w.key] || 0) + (gap > LONGEST_GAP ? TICK : gap);
  }
  last = now;
  persist(key, state);
  show();
}
setInterval(tick, TICK * 1000);
document.getElementById("next").addEventListener("click", () => {
  tick();
  const w = current();
  if (!w || state.paused) return;
  if (!answered(w)) {
    const given = state.answers[w.key] || {};
    document.querySelectorAll("#work fieldset").forEach(set => {
      if (!given[set.dataset.destination]) set.classList.add("missing");
    });
    document.querySelector("#work .note").textContent =
      "Answer every field before the next work.";
    return;
  }
  state.status[w.key] = "checked";
  state.position = Math.min(state.position + 1, SIZE - 1);
  persist(key, state); draw();
  window.scrollTo(0, 0);
});
document.getElementById("previous").addEventListener("click", () => {
  tick();
  if (state.paused) return;
  state.position = Math.max(Math.min(state.position, active().length - 1) - 1, 0);
  persist(key, state); draw();
});
document.getElementById("skip").addEventListener("click", () => {
  tick();
  const w = current();
  if (!w || state.paused) return;
  state.status[w.key] = "skipped";
  persist(key, state); draw();
});
document.getElementById("pause").addEventListener("click", () => {
  tick();
  state.paused = !state.paused;
  draw();
});
document.getElementById("save").addEventListener("click", () => {
  tick();
  const works = WORKS.filter(w => state.status[w.key]).map(w => {
    const given = state.answers[w.key] || {};
    const fields = {};
    if (state.status[w.key] === "checked") {
      w.fields.forEach(f => {
        if (given[f.destination]) {
          fields[f.destination] = {digest: f.digest, answer: given[f.destination]};
        }
      });
    }
    return {key: w.key, status: state.status[w.key],
      seconds: Math.round(state.seconds[w.key] || 0), fields};
  });
  download("library-correctness-labels.json",
    {schema_version: SCHEMA, sample_code: CODE, seed: SEED, size: SIZE, works});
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
    if (!value || value.schema_version !== SCHEMA || !Array.isArray(value.works)) {
      say("That file is not a labels file from this sheet. Choose one that "
        + "Save labels downloaded."); return;
    }
    if (value.sample_code !== CODE) {
      say("Those labels belong to another sheet. Load the file saved from this sheet.");
      return;
    }
    const byKey = {};
    WORKS.forEach(w => { byKey[w.key] = w; });
    value.works.forEach(given => {
      const w = given && byKey[given.key];
      if (!w || !["checked", "skipped"].includes(given.status)) return;
      state.status[w.key] = given.status;
      state.seconds[w.key] = typeof given.seconds === "number" ? given.seconds : 0;
      const answers = {};
      w.fields.forEach(f => {
        const label = given.fields && given.fields[f.destination];
        if (label && label.digest === f.digest && answerNames[label.answer]) {
          answers[f.destination] = label.answer;
        }
      });
      state.answers[w.key] = answers;
    });
    const list = active();
    const open = list.findIndex(w => state.status[w.key] !== "checked");
    state.position = open < 0 ? Math.max(list.length - 1, 0) : open;
    persist(key, state); draw();
    say("Loaded the labels in " + file.name + ".");
  };
  reader.readAsText(file);
});
draw();
"""


def _store_script() -> str:
    """The qualifier sheet's keep, save and notice functions, without its
    answers-file loader, which reads another file shape."""
    script = qualifier_pack._STORE_SCRIPT
    if script.count("function loader(") != 1:
        raise RuntimeError("the qualifier sheet script changed shape")
    return script[: script.index("function loader(")]


def render_sheet(works: list[Work], seed: int, size: int, origin: str | None) -> str:
    """A self-contained page: no network; every value set as text."""
    data = [
        {
            "key": work.key,
            "format": work.file_format.upper(),
            "link": None
            if origin is None
            else f"{origin}/item/{quote(work.item_id, safe='')}",
            "fields": [
                {
                    "destination": destination,
                    "label": destination_label(destination),
                    "lines": list(field.lines),
                    "digest": field.digest,
                }
                for destination, field in work.fields.items()
                if field.group in SAMPLED
            ],
        }
        for work in works
    ]
    script = (
        f"const SCHEMA={json.dumps(LABELS_SCHEMA)};"
        f"const CODE={json.dumps(sample_code(seed, works))};"
        f"const SEED={seed};const SIZE={size};"
        f"const WORKS={qualifier_pack._script_json(data)};"
        f"const NOT_KEEPING={json.dumps(qualifier_pack.NOT_KEEPING)};"
        f"{_store_script()}{_SHEET_SCRIPT}"
    )
    title = "Check library correctness"
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"{qualifier_pack._CSP}<title>{html.escape(title)}</title>"
        f"<style>{qualifier_pack._SHEET_STYLE}{_STYLE}</style></head><body>"
        f'<header><h1>{html.escape(title)}</h1><div class="status">'
        '<span id="progress" aria-live="polite"></span>'
        '<button type="button" id="previous" class="quiet">Previous work</button>'
        '<button type="button" id="next">Next work</button>'
        '<button type="button" id="skip" class="quiet">Skip this work</button>'
        '<button type="button" id="pause" class="quiet">Pause</button>'
        '<button type="button" id="save">Save labels</button>'
        '<button type="button" id="load">Load labels file</button>'
        '<input type="file" id="load-file" accept=".json,application/json" hidden>'
        '<span id="saved" aria-live="polite"></span></div>'
        "<p>Say whether each value is right for this book. For genres, tags and "
        "description, Right means acceptable. "
        f"{qualifier_pack._KEEPING}</p>"
        f"</header><main></main><script>{script}</script></body></html>"
    )


def private_target(
    path: Path,
    inside: str = _INSIDE_CHECKOUT,
    exists: str = _EXISTS,
) -> Path:
    """The absolute path for a private file, or the refusal for a path inside
    the checkout or one where a file already is."""
    target = path.expanduser().absolute()
    if target.resolve().is_relative_to(ROOT):
        raise SystemExit(inside)
    if target.exists() or target.is_symlink():
        raise SystemExit(exists)
    return target


def write_private(target: Path, text: str, exists: str = _EXISTS) -> None:
    """Write a new file only the owner's account can read, never over one."""
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as error:
        raise SystemExit(exists) from error
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)


def _seed(value: str) -> int:
    try:
        return int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("give a whole number") from error


def _reserve(value: str) -> int:
    try:
        reserve = int(value)
    except ValueError:
        reserve = -1
    if not 0 <= reserve <= MAX_RESERVE:
        raise argparse.ArgumentTypeError("give a whole number from 0 to 500")
    return reserve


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
    parser.add_argument(
        "--audiobookshelf-origin",
        type=series_sample._origin,
        help="the address you open Audiobookshelf at, for a link to each work",
    )
    parser.add_argument(
        "--size",
        default=DEFAULT_SIZE,
        type=series_sample._limit,
        help=f"how many works to check (default {DEFAULT_SIZE})",
    )
    parser.add_argument(
        "--reserve",
        default=DEFAULT_RESERVE,
        type=_reserve,
        help=f"how many more works replace skipped ones (default {DEFAULT_RESERVE})",
    )
    parser.add_argument(
        "--seed",
        default=DEFAULT_SEED,
        type=_seed,
        help=f"the sample's seed (default {DEFAULT_SEED})",
    )
    arguments = parser.parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    target = private_target(arguments.output)
    works = read_copy(arguments.database)
    sampled = draw(works, arguments.seed, arguments.size + arguments.reserve)
    page = render_sheet(
        sampled, arguments.seed, arguments.size, arguments.audiobookshelf_origin
    )
    write_private(target, page)
    to_check = min(arguments.size, len(sampled))
    unreadable = sum(
        field.group == "unreadable" for work in works for field in work.fields.values()
    )
    output.write(
        f"{qualifier_pack.counted(len(works), 'work')} in this library. "
        f"{len(sampled):,} in the sample: "
        f"{to_check:,} to check and {len(sampled) - to_check:,} in reserve.\n"
        + (
            f"{qualifier_pack.counted(unreadable, 'field')} could not be read "
            "and will be left out.\n"
            if unreadable
            else ""
        )
        + f"Seed {arguments.seed}.\nWrote the sheet.\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
