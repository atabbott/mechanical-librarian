"""Replay the written-form rules over one application database (#2250).

A workbench instrument, not part of the installed product. #2250 decides a
title, an author list or a cover automatically when the only thing in the
way is how a title or a name is written: the written-form title elections in
``domain/proposal_set.py`` (``_written_form_title_election``: reasons
``current_title_most_stated``, ``sources_agree_title`` and
``decoration_tidy_<family>``; refusals ``title_edition_named`` and
``title_is_series_name``), the author rule
(``_written_form_contributor_election``: ``contributor_names_written_alike``,
``contributor_name_turned_round``) and the cover title comparison
(``application/cover_policy.py`` ``_title_differs``, which now reads
``titles_written_alike``). This script measures what they do to a real
library, using THIS checkout's code.

It opens the database read-only, writes nothing to it and contacts no
source. For every current case it reads the stored metadata report with the
current report parser; a report on any other schema is counted as not
replayed, never upgraded or guessed at. Each replayed case is evaluated twice
under the resolved policy its stored proposal set names: "after", as this
checkout evaluates it, and "before", with the #2250 seams switched back for
that pass only (the two elections return what they were given, and the cover
title check compares with ``values_match`` as before #2250). Nothing else
differs between the two passes. Covers are replayed from the case's current
stored comparison (its packet, identity rows and policy), so no image is
read: only the measured stage runs again.

It prints one JSON summary to stdout, counts only:

- per field (title, authors, cover) and medium, the fields asking before
  (an unresolved choice; for a cover, a hold because the title names another
  work) and after; the asking fields now decided (``settled``), by reason
  (for a cover, by cause and new outcome); the asking fields now refused
  with a new reason (``refused``); and any field that changed any other way
  (``other``, expected 0);
- for the settled titles and authors, how the decided value compares with
  the owner's answer for the field (``owner_field_answers``) and with
  Automatic's latest decision for it (``automatic_decisions``): agree,
  disagree, rejected or ignored (an answer or decision with no value), or
  none; once exactly and once under the written-form key
  (``domain/written_form.py``). For a settled cover, only whether either
  exists;
- for every changed title or author field the owner answered, whether the
  answer's question (its stored ``offer_digest``) matches the field's offer
  before and after, as the regeneration's question check compares them:
  matching carries the answer, differing sets it aside;
- the new title election run directly, whatever the earlier elections
  decided, on each ebook title Automatic has decided: how often the rules
  speak and agree with Automatic's value under the written-form key;
- ``front_matter_titles``: stored opening-matter title claims whose folded
  text is a front-matter heading (rule 1 is not built here);
- ``fidelity``: how often the "before" pass reproduces the stored proposal
  result or cover stage, which shows whether the store was prepared by a
  build that decides as this checkout did before #2250.

Names leave the script only with ``--detail PATH``: a new owner-only JSON
file (an existing path is refused) listing every changed field with its item,
medium, field, reason, current and new value, the owner's answer and
Automatic's decision, and every disagreement. Keep that file private: the
owner reads it before #2250 merges.

The store must carry this checkout's report schema
(``REPORT_SCHEMA`` in ``domain/metadata_report.py``, ``metadata-report-v96``
since #1347): a build at or after that change wrote it. Reports of an older
schema are not replayed. ``regenerate-derived`` does not rebuild them: it
drops every derived table, ``metadata_reports``, ``review_cases``,
``cover_considerations`` and ``automatic_decisions`` among them, and leaves
preparation to make them again, which reads Audiobookshelf and the providers
(docs/operations/upgrades.md, "Upgrading"). Never run it on the copy. If the
summary counts many reports as ``schema_unsupported``, upgrade the
deployment to a build with the current report schema, let it prepare every
library again, then take a new copy.

The application database is ``/data/application.sqlite3`` inside the
container's ``/data`` volume (docs/operations/backups-and-recovery.md); this
script needs no other file. Run against a copy, taken while the service is
stopped, from a checkout beside ``compose.yaml``:

    docker compose stop mechanical-librarian
    mkdir -p ~/ml-replay
    docker compose cp mechanical-librarian:/data/application.sqlite3 \\
        ~/ml-replay/application.sqlite3
    # If an older Compose refuses to copy from a stopped service:
    # docker cp "$(docker compose ps -aq mechanical-librarian)":/data/application.sqlite3 ~/ml-replay/
    docker compose start mechanical-librarian
    uv run python scripts/written_form_replay.py \\
        --database ~/ml-replay/application.sqlite3 \\
        --detail ~/ml-replay/written-form-detail.json

Exit status 2 means the database is missing, unreadable or not an
application database, or the detail path already exists.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import TextIO, cast
from urllib.parse import quote

from mechanical_librarian.application import cover_policy
from mechanical_librarian.application.cover_consideration import (
    SCHEMA_VERSION as CONSIDERATION_SCHEMA,
)
from mechanical_librarian.application.cover_policy import (
    CoverPolicy,
    adjudicate_cover_policy,
)
from mechanical_librarian.domain import proposal_set
from mechanical_librarian.domain.decision_question import (
    asked_offer_part,
    decision_question,
)
from mechanical_librarian.domain.field_value_comparison import values_match
from mechanical_librarian.domain.metadata_policy import (
    ResolvedMetadataPolicy,
    human_review_destinations,
)
from mechanical_librarian.domain.metadata_report import (
    REPORT_SCHEMA,
    ClaimKind,
    FieldState,
    MetadataReport,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import (
    POLICY_VERSION,
    ProposalOutcome,
    ProposalResult,
    ProposalSet,
    canonical_target_fields,
    evaluate_report,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from mechanical_librarian.domain.written_form import name_key, title_key

SCHEMA = "written-form-replay-v1"
FIELDS = ("title", "authors", "cover")
TEXT_FIELDS = ("title", "authors")
MEDIA = ("ebook", "audiobook")
NOT_REPLAYED = ("schema_unsupported", "replay_failed")
COVER_NOT_REPLAYED = (
    "no_comparison",
    "comparison_of_another_report",
    "comparison_schema_unsupported",
    "comparison_without_previews",
    "replay_failed",
)
VERDICTS = ("agree", "disagree", "without_value", "none")
OFFER_CHECKS = (
    "carried_before_and_after",
    "set_aside_after_only",
    "carried_after_only",
    "set_aside_before_and_after",
    "answer_without_question",
)
# The headings an opening page carries that are never a book's title (#2250,
# rule 1), as `title_key` folds them with punctuation at either end dropped.
# Rule 1 itself is built separately; this only counts how often the stored
# opening-matter title claims are one.
FRONT_MATTER_HEADINGS = frozenset(
    {
        "copyright",
        "contents",
        "table of contents",
        "dedication",
        "acknowledgements",
        "acknowledgments",
    }
)
_DECIDED = frozenset({ProposalOutcome.KEEP, ProposalOutcome.PROPOSE_CHANGE})
_COVER_ASKING = ("hold", "title_names_other_work")
_EDGE_PUNCTUATION = re.compile(r"^\W+|\W+$")
_REQUIRED_TABLES = frozenset(
    {
        "metadata_reports",
        "review_cases",
        "current_review_packages",
        "proposal_sets",
        "metadata_policy_resolutions",
        "owner_field_answers",
        "human_decisions",
        "automatic_decisions",
        "cover_considerations",
        "current_cover_considerations",
    }
)
_CURRENT_CASES_SQL = (
    "SELECT rc.review_case_id, mr.document, ps.document FROM review_cases rc "
    "JOIN metadata_reports mr ON mr.report_id=rc.report_id "
    "LEFT JOIN proposal_sets ps ON ps.proposal_set_id=rc.proposal_set_id "
    "WHERE rc.review_case_id IN (SELECT review_case_id FROM current_review_packages "
    "WHERE review_case_id IS NOT NULL) ORDER BY rc.review_case_id"
)
_OWNER_ANSWERS_SQL = (
    "SELECT a.connection_name, a.library_name, a.item_id, a.destination, "
    "a.outcome, a.value_document, a.offer_digest, h.target_field_document "
    "FROM owner_field_answers a "
    "LEFT JOIN human_decisions h ON h.decision_id=a.answer_id "
    "WHERE a.destination IN ('title','authors','cover')"
)
_AUTOMATIC_DECISIONS_SQL = (
    "SELECT ad.destination, ad.document, ad.policy_generation, ad.occurred_at, "
    "json_extract(mr.document,'$.target.connection'), "
    "json_extract(mr.document,'$.target.library'), "
    "json_extract(mr.document,'$.target.item'), "
    "json_extract(mr.document,'$.target.fields') "
    "FROM automatic_decisions ad "
    "JOIN review_cases rc ON rc.review_case_id=ad.review_case_id "
    "JOIN metadata_reports mr ON mr.report_id=rc.report_id "
    "WHERE ad.destination IN ('title','authors','cover') "
    "ORDER BY ad.policy_generation, ad.occurred_at, ad.rowid"
)
_CONSIDERATION_SQL = (
    "SELECT cc.document FROM current_cover_considerations current "
    "JOIN cover_considerations cc ON cc.consideration_id=current.consideration_id "
    "WHERE current.review_case_id=?"
)

Item = tuple[str, str, str]


class Refusal(Exception):
    """A fixed refusal; the message never carries a path or a value."""


@dataclass(frozen=True, slots=True)
class Answer:
    """One recorded value: the owner's answer or Automatic's decision.

    ``value`` is meaningful only when ``has_value``: a reject, an Ignore or
    a pin of nothing has none.
    """

    outcome: str
    has_value: bool
    value: object
    offer_digest: str | None = None

    def document(self) -> dict[str, object]:
        return {"outcome": self.outcome, "value": self.value}


@dataclass(slots=True)
class Store:
    """The answers and decisions the comparisons read, keyed by field."""

    owner: dict[tuple[str, str, str, str], Answer] = field(default_factory=dict)
    automatic: dict[tuple[str, str, str, str], Answer] = field(default_factory=dict)
    resolutions: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class Replay:
    """Every count over one database, plus the private detail rows."""

    read: int = 0
    not_replayed: Counter[str] = field(default_factory=Counter)
    asking: Counter[tuple[str, str, str]] = field(default_factory=Counter)
    settled: Counter[tuple[str, str, str]] = field(default_factory=Counter)
    refused: Counter[tuple[str, str, str]] = field(default_factory=Counter)
    other: Counter[tuple[str, str]] = field(default_factory=Counter)
    cover_not_replayed: Counter[str] = field(default_factory=Counter)
    owner: Counter[tuple[str, str, str]] = field(default_factory=Counter)
    automatic: Counter[tuple[str, str, str]] = field(default_factory=Counter)
    offers: Counter[tuple[str, str]] = field(default_factory=Counter)
    direct: Counter[tuple[str, str]] = field(default_factory=Counter)
    fidelity: Counter[tuple[str, str]] = field(default_factory=Counter)
    front_matter: Counter[str] = field(default_factory=Counter)
    front_matter_books: set[Item] = field(default_factory=set)
    changed: list[dict[str, object]] = field(default_factory=list)
    disagreements: list[dict[str, object]] = field(default_factory=list)
    front_matter_rows: list[dict[str, object]] = field(default_factory=list)

    @property
    def replayed(self) -> int:
        return self.read - sum(self.not_replayed.values())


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


def parse_report(text: str) -> MetadataReport | None:
    """The report under the current parser; ``None`` for any other schema."""
    document = json.loads(text)
    if not isinstance(document, dict) or document.get("schema_version") != (
        REPORT_SCHEMA
    ):
        return None
    return MetadataReport.from_json(text)


@contextmanager
def _patched(module: object, name: str, value: object) -> Iterator[None]:
    current = getattr(module, name)
    setattr(module, name, value)
    try:
        yield
    finally:
        setattr(module, name, current)


def _unchanged_title(
    report: MetadataReport,
    targets: object,
    result: ProposalResult,
    observations: object,
    keeps_disputed: bool = True,
) -> tuple[ProposalResult, dict[str, str]]:
    return result, {}


def _unchanged_authors(
    report: MetadataReport,
    targets: object,
    destination: TargetDestination,
    result: ProposalResult,
) -> ProposalResult:
    return result


def _still_asks(
    report: MetadataReport, result: ProposalResult, isbn_titles: set[str]
) -> bool:
    return False


def _not_settled(*_: object) -> None:
    return None


def _values_match_title(left: str, right: str) -> bool:
    return values_match(TargetDestination.TITLE, left, right)


@contextmanager
def before_2250(*, titles: bool = True, cover: bool = True) -> Iterator[None]:
    """The #2250 seams switched off, for this single-threaded pass only.

    ``evaluate_report`` and the cover policy look each seam up in its module
    on every call, so replacing it there replays the previous behaviour
    without a product option no product code would use. ``titles`` turns off
    the written-form title and author elections, which return what they
    were given; ``cover`` makes the cover title check compare as before
    #2250, with ``values_match``. A title with nothing else to choose, which
    #2999 keeps, asks again too, as does one that #3076 or #3099 decides.
    Everything is restored before the pass returns, even on failure.
    """
    with (
        _patched(
            proposal_set,
            "_only_the_current_title",
            _still_asks if titles else proposal_set._only_the_current_title,
        ),
        _patched(
            proposal_set,
            "_written_form_title_election",
            _unchanged_title if titles else proposal_set._written_form_title_election,
        ),
        _patched(
            proposal_set,
            "_added_text_title_election",
            _unchanged_title if titles else proposal_set._added_text_title_election,
        ),
        _patched(
            proposal_set,
            "_replaced_file_title_election",
            _not_settled if titles else proposal_set._replaced_file_title_election,
        ),
        _patched(
            proposal_set,
            "_written_form_contributor_election",
            _unchanged_authors
            if titles
            else proposal_set._written_form_contributor_election,
        ),
        _patched(
            cover_policy,
            "titles_written_alike",
            _values_match_title if cover else cover_policy.titles_written_alike,
        ),
    ):
        yield


def _policy(
    proposal_text: str | None, resolutions: Mapping[str, str]
) -> tuple[str | None, dict[str, str] | None, int]:
    """The resolved policy, destinations and epoch the stored set was made
    under, as the proposal stage passes them to ``evaluate_report``."""
    if proposal_text is None:
        return None, None, 0
    raw = json.loads(proposal_text)
    policy_id = raw.get("resolved_policy_id") if type(raw) is dict else None
    epoch = raw.get("derived_epoch", 0) if type(raw) is dict else 0
    if type(policy_id) is not str:
        return None, None, epoch if type(epoch) is int else 0
    document = resolutions.get(policy_id)
    destinations = (
        None
        if document is None
        else human_review_destinations(
            ResolvedMetadataPolicy.from_data(json.loads(document))
        )
    )
    return policy_id, destinations, epoch if type(epoch) is int else 0


def evaluate(
    report: MetadataReport,
    policy: tuple[str | None, dict[str, str] | None, int] = (None, None, 0),
) -> ProposalSet:
    policy_id, destinations, epoch = policy
    return evaluate_report(report, policy_id, destinations, derived_epoch=epoch)


def _result(proposal: ProposalSet, name: str) -> ProposalResult:
    return next(value for value in proposal.results if value.destination.value == name)


def _plain(value: object) -> object:
    """A value as JSON holds it: tuples become lists."""
    return json.loads(json.dumps(value))


def decided_value(report: MetadataReport, result: ProposalResult) -> object:
    """The value a decided result keeps or writes, as JSON holds it."""
    if result.outcome is ProposalOutcome.PROPOSE_CHANGE:
        return _plain(
            next(
                value.value.value
                for value in result.alternatives
                if value.alternative_id == result.selected_alternative_id
            )
        )
    return current_value(report, result.destination.value)


def current_value(report: MetadataReport, name: str) -> object:
    target = canonical_target_fields(report.target.fields)[TargetDestination(name)]
    return _plain(target.value) if target.state is TargetFieldState.VALUE else None


def written_form_key(name: str, value: object) -> object:
    """The written-form key of a title or an author list; the value itself
    when it is neither."""
    if name == "title" and type(value) is str:
        return title_key(value)
    if (
        name == "authors"
        and type(value) is list
        and all(type(item) is str for item in value)
    ):
        return [name_key(cast("str", item)) for item in value]
    return value


def _verdicts(name: str, value: object, answer: Answer | None) -> tuple[str, str]:
    """Exact and written-form verdicts of a decided value against an answer."""
    if answer is None:
        return "none", "none"
    if not answer.has_value:
        return "without_value", "without_value"
    exact = "agree" if answer.value == value else "disagree"
    folded = (
        "agree"
        if written_form_key(name, answer.value) == written_form_key(name, value)
        else "disagree"
    )
    return exact, folded


def _offer(proposal: ProposalSet) -> tuple[dict[str, object], ...]:
    """The live proposals as a case offers them; the case's proposal ids never
    enter a question's offer half."""
    return tuple(
        {
            "destination": value.destination.value,
            "proposal_id": "unbound",
            "result": value.to_data(),
        }
        for value in proposal.results
    )


def _carried(
    digest: str, offer: Sequence[dict[str, object]], name: str, before: ProposalSet
) -> bool:
    """Whether an answer with this offer half still answers the field's
    question over ``offer``, as the question check compares them."""
    question = decision_question(offer, None, name)
    return question is not None and question.offer_part == asked_offer_part(
        digest, offer, name, _offer(before), level_changed=False
    )


def _offer_check(
    before: ProposalSet, after: ProposalSet, name: str, digest: str
) -> str:
    carried_before = _carried(digest, _offer(before), name, before)
    carried_after = _carried(digest, _offer(after), name, before)
    if carried_before and carried_after:
        return "carried_before_and_after"
    if carried_before:
        return "set_aside_after_only"
    if carried_after:
        return "carried_after_only"
    return "set_aside_before_and_after"


def _value_document(document: str | None) -> tuple[bool, object]:
    if document is None:
        return False, None
    value = json.loads(document)
    if type(value) is dict and "value" in value:
        return True, _plain(value["value"])
    return False, None


def _target_value(fields: object, name: str) -> tuple[bool, object]:
    """A recorded target field's value; an empty field holds None."""
    for item in fields if type(fields) is list else ():
        if type(item) is dict and item.get("destination") == name:
            if item.get("state") == "value":
                return True, _plain(item.get("value"))
            if item.get("state") in {"missing", "null", "empty"}:
                return True, None
    return False, None


def owner_answer(row: Sequence[object]) -> Answer:
    """An `owner_field_answers` row: a choice or a typed value carries its
    value; a keep or a pin carries the target the owner saw; a reject none."""
    outcome = cast("str", row[4])
    if outcome in {"accept", "owner_entered"}:
        has_value, value = _value_document(cast("str", row[5]))
    elif outcome in {"keep_current", "pin"} and row[7] is not None:
        target = json.loads(cast("str", row[7]))
        has_value, value = (
            (True, None)
            if target is None
            else _target_value([target], cast("str", row[3]))
        )
    else:
        has_value, value = False, None
    return Answer(outcome, has_value, value, cast("str | None", row[6]))


def _automatic_answer(connection: sqlite3.Connection, row: Sequence[object]) -> Answer:
    """Automatic's decision with the value it kept or chose."""
    document = json.loads(cast("str", row[1]))
    outcome = document["outcome"]
    name = cast("str", row[0])
    if outcome == "keep_current":
        has_value, value = _target_value(json.loads(cast("str", row[7])), name)
        return Answer(outcome, has_value, value)
    if outcome != "candidate":
        return Answer(outcome, False, None)
    stored = connection.execute(
        "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
        (document["proposal_set_id"],),
    ).fetchone()
    if stored is None:
        return Answer(outcome, False, None)
    for result in json.loads(stored[0])["results"]:
        if result["destination"] != name:
            continue
        for alternative in result["alternatives"]:
            if alternative["alternative_id"] == document["candidate_id"]:
                return Answer(outcome, True, _plain(alternative["value"]["value"]))
    return Answer(outcome, False, None)


def read_store(connection: sqlite3.Connection) -> Store:
    """Owner answers, Automatic's latest decision per field and the policies."""
    store = Store()
    for row in connection.execute(_OWNER_ANSWERS_SQL):
        key = cast("tuple[str, str, str, str]", tuple(row[:4]))
        store.owner[key] = owner_answer(row)
    # Ordered by generation, time and insertion, so the latest wins.
    for row in connection.execute(_AUTOMATIC_DECISIONS_SQL).fetchall():
        key = cast("tuple[str, str, str, str]", (row[4], row[5], row[6], row[0]))
        store.automatic[key] = _automatic_answer(connection, row)
    store.resolutions = {
        cast("str", row[0]): cast("str", row[1])
        for row in connection.execute(
            "SELECT resolved_policy_id, document FROM metadata_policy_resolutions"
        )
    }
    return store


def _front_matter(report: MetadataReport, replay: Replay) -> None:
    item = _item(report)
    for claim in report.local_claims:
        text = claim.canonical if type(claim.canonical) is str else claim.observed
        if (
            claim.kind is not ClaimKind.TITLE
            or claim.basis != "opening_matter"
            or claim.state is not FieldState.VALID
        ):
            continue
        heading = _EDGE_PUNCTUATION.sub("", title_key(text))
        if heading in FRONT_MATTER_HEADINGS:
            replay.front_matter[heading] += 1
            replay.front_matter_books.add(item)
            replay.front_matter_rows.append(
                {**_item_document(item), "claim": text, "heading": heading}
            )


def _item(report: MetadataReport) -> Item:
    return (report.target.connection, report.target.library, report.target.item)


def _item_document(item: Item) -> dict[str, object]:
    return {"connection": item[0], "library": item[1], "item": item[2]}


def _outcome_document(result: ProposalResult) -> dict[str, object]:
    return {"outcome": result.outcome.value, "reasons": list(result.reasons)}


def _change(before: ProposalResult, after: ProposalResult) -> tuple[str, str] | None:
    """How a field changed: settled, refused or other, with its reason."""
    if before.to_data() == after.to_data():
        return None
    asking = before.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    if asking and after.outcome in _DECIDED:
        return "settled", "+".join(after.reasons)
    if asking and after.outcome is ProposalOutcome.UNRESOLVED_CHOICE:
        added = sorted(set(after.reasons) - set(before.reasons))
        if added and set(before.reasons) <= set(after.reasons):
            return "refused", "+".join(added)
    return "other", f"{before.outcome.value}->{after.outcome.value}"


def _compare(
    replay: Replay,
    row: dict[str, object],
    kind: str,
    counts: Counter[tuple[str, str, str]],
    answer: Answer | None,
    name: str,
    value: object,
) -> None:
    exact, folded = _verdicts(name, value, answer)
    counts[(name, "exact", exact)] += 1
    counts[(name, "written_form", folded)] += 1
    row[f"{kind}_verdict"] = {"exact": exact, "written_form": folded}
    if "disagree" in (exact, folded):
        replay.disagreements.append({"with": kind, **row})


def _text_fields(
    replay: Replay,
    store: Store,
    review_case_id: str,
    report: MetadataReport,
    before: ProposalSet,
    after: ProposalSet,
    stored: Mapping[str, object] | None,
) -> None:
    item = _item(report)
    media = after.media_kind
    for name in TEXT_FIELDS:
        then, now = _result(before, name), _result(after, name)
        if stored is not None:
            replay.fidelity[
                (name, "same" if stored.get(name) == then.to_data() else "differs")
            ] += 1
        else:
            replay.fidelity[(name, "unavailable")] += 1
        for moment, result in (("before", then), ("after", now)):
            if result.outcome is ProposalOutcome.UNRESOLVED_CHOICE:
                replay.asking[(name, media, moment)] += 1
        change = _change(then, now)
        if change is None:
            continue
        kind, reason = change
        owner = store.owner.get((*item, name))
        automatic = store.automatic.get((*item, name))
        row: dict[str, object] = {
            **_item_document(item),
            "review_case_id": review_case_id,
            "media": media,
            "field": name,
            "change": kind,
            "reason": reason,
            "before": _outcome_document(then),
            "after": _outcome_document(now),
            "current_value": current_value(report, name),
            "new_value": decided_value(report, now)
            if now.outcome in _DECIDED
            else None,
            "owner_answer": None if owner is None else owner.document(),
            "automatic_decision": None if automatic is None else automatic.document(),
        }
        if kind == "other":
            replay.other[(name, media)] += 1
        else:
            (replay.settled if kind == "settled" else replay.refused)[
                (name, media, reason)
            ] += 1
        if kind == "settled":
            value = row["new_value"]
            _compare(replay, row, "owner", replay.owner, owner, name, value)
            _compare(replay, row, "automatic", replay.automatic, automatic, name, value)
        if owner is not None:
            check = (
                "answer_without_question"
                if owner.offer_digest is None
                else _offer_check(before, after, name, owner.offer_digest)
            )
            replay.offers[(name, check)] += 1
            row["offer_check"] = check
        replay.changed.append(row)


def direct_title_verdict(
    report: MetadataReport,
) -> tuple[str, str | None]:
    """The written-form title rules on this report, whatever the earlier
    elections decided: the rule that speaks and the title key it elects, or
    why none speaks and None.

    The guards the election keeps outside its gate still apply: an ebook
    with a current title, and no variance but how the title is written. The
    guard over a title only the book states reads the unresolved result's
    alternatives, which a decided title no longer has, so it is not applied.
    """
    if report.audio is not None:
        return "audiobook", None
    targets = canonical_target_fields(report.target.fields)
    target = targets[TargetDestination.TITLE]
    if target.state is not TargetFieldState.VALUE or type(target.value) is not str:
        return "no_current_title", None
    names_series = proposal_set._book_series_names(report, targets)
    titles = proposal_set._written_titles(report, targets)
    current_key = title_key(target.value)
    if proposal_set._one_source_disagrees(report, targets, target.value, titles):
        return proposal_set.CURRENT_TITLE_MOST_STATED_REASON, current_key
    if proposal_set._written_form_material_variance(report, names_series):
        return "material_variance", None
    if proposal_set._current_title_kept(current_key, titles, names_series):
        return proposal_set.CURRENT_TITLE_MOST_STATED_REASON, current_key
    series_kept = proposal_set._written_series_kept(report, targets, names_series)
    choice = proposal_set._written_title_choice(
        target.value, titles, names_series, series_kept
    )
    if choice is None:
        return "silent", None
    key, reason = choice
    if key and not proposal_set._opening_titles_agree(
        report, key, names_series, series_kept
    ):
        return "opening_title_differs", None
    return reason, key or None


def _direct(replay: Replay, store: Store, report: MetadataReport, media: str) -> None:
    if media != "ebook":
        return
    item = _item(report)
    automatic = store.automatic.get((*item, "title"))
    if automatic is None or not automatic.has_value or type(automatic.value) is not str:
        return
    rule, key = direct_title_verdict(report)
    if key is None:
        replay.direct[("silent", rule)] += 1
        return
    verdict = "agree" if key == title_key(automatic.value) else "disagree"
    replay.direct[(verdict, rule)] += 1
    if verdict == "disagree":
        replay.disagreements.append(
            {
                "with": "automatic_title_direct",
                **_item_document(item),
                "media": media,
                "field": "title",
                "reason": rule,
                "current_value": current_value(report, "title"),
                "rules_title_key": key,
                "automatic_decision": automatic.document(),
            }
        )


def _no_preview(_artifact: str, _variant: str) -> bytes:
    raise ValueError("the replay reads no preview")


def cover_stage(
    report_text: str, consideration: Mapping[str, object]
) -> dict[str, object]:
    """The measured cover stage, run again over a stored comparison.

    Identity classification and the packet's image binding read preview
    bytes; the comparison already holds what they returned, so they are
    replaced, for this call only, by the stored identity rows. Reviewer
    observations never change the stage, so none is passed.
    """
    identity = cast("str", consideration["identity_document"])
    policy = {
        key: value
        for key, value in json.loads(
            cast("str", consideration["policy_document"])
        ).items()
        if key != "schema_version"
    }

    def classified(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(document=identity)

    def bound(*_args: object) -> None:
        return None

    with (
        _patched(cover_policy, "classify_cover_identity", classified),
        _patched(cover_policy, "bind_cover_packet", bound),
    ):
        document = adjudicate_cover_policy(
            report_text,
            cast("str", consideration["packet_document"]),
            (),
            None,
            CoverPolicy(**policy),
            read_preview=_no_preview,
            provider_fetching=cast("bool", consideration["provider_fetching"]),
            work_identity_level=WorkIdentityLevel(
                cast("str", consideration["work_identity_level"])
            ),
        ).document
    return cast("dict[str, object]", json.loads(document)["stage"])


def _asking(stage: Mapping[str, object]) -> bool:
    return (stage["outcome"], stage["reason"]) == _COVER_ASKING


def _consideration(
    connection: sqlite3.Connection, review_case_id: str, report: MetadataReport
) -> tuple[dict[str, object] | None, str | None]:
    row = connection.execute(_CONSIDERATION_SQL, (review_case_id,)).fetchone()
    if row is None:
        return None, "no_comparison"
    value = cast("dict[str, object]", json.loads(row[0]))
    if value.get("schema_version") != CONSIDERATION_SCHEMA:
        return None, "comparison_schema_unsupported"
    if value.get("report_id") != report.report_id:
        return None, "comparison_of_another_report"
    if value.get("packet_document") is None:
        return None, "comparison_without_previews"
    return value, None


def _cover(
    connection: sqlite3.Connection,
    replay: Replay,
    store: Store,
    review_case_id: str,
    report: MetadataReport,
    report_text: str,
    media: str,
) -> None:
    consideration, reason = _consideration(connection, review_case_id, report)
    if consideration is None:
        replay.cover_not_replayed[cast("str", reason)] += 1
        return
    try:
        after = cover_stage(report_text, consideration)
        with before_2250():
            before = cover_stage(report_text, consideration)
        with before_2250(titles=False):
            titles_only = cover_stage(report_text, consideration)
    except Exception:
        replay.cover_not_replayed["replay_failed"] += 1
        return
    stored = consideration.get("policy_report_document")
    replay.fidelity[
        (
            "cover",
            "unavailable"
            if type(stored) is not str
            else "same"
            if json.loads(stored).get("stage") == before
            else "differs",
        )
    ] += 1
    for moment, stage in (("before", before), ("after", after)):
        if _asking(stage):
            replay.asking[("cover", media, moment)] += 1
    if before == after:
        return
    item = _item(report)
    if _asking(before) and not _asking(after):
        cause = "title_decided" if not _asking(titles_only) else "title_written_alike"
        kind, reason = "settled", f"{cause}:{after['outcome']}"
        replay.settled[("cover", media, reason)] += 1
    else:
        kind, reason = "other", f"{before['outcome']}->{after['outcome']}"
        replay.other[("cover", media)] += 1
    owner = store.owner.get((*item, "cover"))
    automatic = store.automatic.get((*item, "cover"))
    if kind == "settled":
        replay.owner[
            ("cover", "recorded", "none" if owner is None else "answered")
        ] += 1
        replay.automatic[
            ("cover", "recorded", "none" if automatic is None else "decided")
        ] += 1
    replay.changed.append(
        {
            **_item_document(item),
            "review_case_id": review_case_id,
            "media": media,
            "field": "cover",
            "change": kind,
            "reason": reason,
            "before": {"outcome": before["outcome"], "reason": before["reason"]},
            "after": {"outcome": after["outcome"], "reason": after["reason"]},
            "current_value": None,
            "new_value": after["choice"],
            "owner_answer": None if owner is None else {"outcome": owner.outcome},
            "automatic_decision": None
            if automatic is None
            else {"outcome": automatic.outcome},
        }
    )


def replay_case(
    connection: sqlite3.Connection,
    replay: Replay,
    store: Store,
    review_case_id: str,
    report_text: str,
    proposal_text: str | None,
) -> None:
    """Replay one current case's stored report into the running counts."""
    replay.read += 1
    try:
        report = parse_report(report_text)
        if report is None:
            replay.not_replayed["schema_unsupported"] += 1
            return
        policy = _policy(proposal_text, store.resolutions)
        after = evaluate(report, policy)
        with before_2250():
            before = evaluate(report, policy)
    except Exception:
        replay.not_replayed["replay_failed"] += 1
        return
    stored = (
        None
        if proposal_text is None
        else {
            cast("str", value["destination"]): value
            for value in json.loads(proposal_text)["results"]
        }
    )
    _text_fields(replay, store, review_case_id, report, before, after, stored)
    _direct(replay, store, report, after.media_kind)
    _front_matter(report, replay)
    _cover(
        connection, replay, store, review_case_id, report, report_text, after.media_kind
    )


def replay_database(connection: sqlite3.Connection) -> Replay:
    replay = Replay()
    try:
        store = read_store(connection)
        rows = connection.execute(_CURRENT_CASES_SQL).fetchall()
    except (sqlite3.Error, json.JSONDecodeError, KeyError, TypeError):
        raise Refusal("not an application database") from None
    for review_case_id, report_text, proposal_text in rows:
        replay_case(
            connection,
            replay,
            store,
            cast("str", review_case_id),
            cast("str", report_text),
            cast("str | None", proposal_text),
        )
    return replay


def _by(counts: Counter[tuple[str, str, str]], name: str, media: str) -> dict[str, int]:
    return {
        reason: count
        for (field_name, medium, reason), count in sorted(counts.items())
        if (field_name, medium) == (name, media)
    }


def _field(replay: Replay, name: str, media: str) -> dict[str, object]:
    settled = _by(replay.settled, name, media)
    return {
        "asking_before": replay.asking[(name, media, "before")],
        "asking_after": replay.asking[(name, media, "after")],
        "settled": {"total": sum(settled.values()), "reasons": settled},
        "refused": _by(replay.refused, name, media),
        "other": replay.other[(name, media)],
    }


def _comparison(counts: Counter[tuple[str, str, str]], name: str) -> dict[str, object]:
    if name == "cover":
        return {
            key: count
            for (field_name, _, key), count in sorted(counts.items())
            if field_name == "cover"
        }
    return {
        form: {verdict: counts[(name, form, verdict)] for verdict in VERDICTS}
        for form in ("exact", "written_form")
    }


def _direct_summary(replay: Replay) -> dict[str, object]:
    rules = sorted({rule for (verdict, rule) in replay.direct if verdict != "silent"})
    return {
        "decided_by_automatic": sum(replay.direct.values()),
        "spoken": sum(
            count
            for (verdict, _), count in replay.direct.items()
            if verdict != "silent"
        ),
        "agree": sum(
            count for (verdict, _), count in replay.direct.items() if verdict == "agree"
        ),
        "disagree": sum(
            count
            for (verdict, _), count in replay.direct.items()
            if verdict == "disagree"
        ),
        "by_rule": {
            rule: {
                verdict: replay.direct[(verdict, rule)]
                for verdict in ("agree", "disagree")
            }
            for rule in rules
        },
        "silent": {
            rule: count
            for (verdict, rule), count in sorted(replay.direct.items())
            if verdict == "silent"
        },
    }


def summary(replay: Replay, *, detail_written: bool) -> dict[str, object]:
    """The aggregate document: counts only, never a name or identifier."""
    return {
        "schema": SCHEMA,
        "report_schema": REPORT_SCHEMA,
        "proposal_policy": POLICY_VERSION,
        "reports": {
            "read": replay.read,
            "replayed": replay.replayed,
            "not_replayed": {
                reason: replay.not_replayed[reason] for reason in NOT_REPLAYED
            },
        },
        "fields": {
            name: {media: _field(replay, name, media) for media in MEDIA}
            for name in FIELDS
        },
        "covers_not_replayed": {
            reason: replay.cover_not_replayed[reason] for reason in COVER_NOT_REPLAYED
        },
        "owner_answers": {name: _comparison(replay.owner, name) for name in FIELDS},
        "automatic_decisions": {
            name: _comparison(replay.automatic, name) for name in FIELDS
        },
        "answer_questions": {
            name: {
                **{check: replay.offers[(name, check)] for check in OFFER_CHECKS},
            }
            for name in TEXT_FIELDS
        },
        "automatic_titles_direct": _direct_summary(replay),
        "front_matter_titles": {
            "claims": sum(replay.front_matter.values()),
            "books": len(replay.front_matter_books),
            "headings": {
                heading: replay.front_matter[heading]
                for heading in sorted(FRONT_MATTER_HEADINGS)
            },
        },
        "fidelity": {
            name: {
                state: replay.fidelity[(name, state)]
                for state in ("same", "differs", "unavailable")
            }
            for name in FIELDS
        },
        "detail_written": detail_written,
    }


def write_detail(path: Path, replay: Replay) -> None:
    """Create the private detail file; an existing path is never replaced."""
    document = {
        "schema": SCHEMA + "-detail",
        "changed": replay.changed,
        "disagreements": replay.disagreements,
        "front_matter_titles": replay.front_matter_rows,
    }
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise Refusal("detail path already exists") from None
    except OSError:
        raise Refusal("detail path cannot be created") from None
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(document, indent=2, ensure_ascii=False) + "\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read a copy of the Mechanical Librarian application database "
            "without changing it, and count the titles, authors and covers "
            "the written-form rules (#2250) decide that asked before, by "
            "rule, and how the decided values compare with the owner's "
            "answers and Automatic's decisions. Prints counts only. Nothing "
            "is sent anywhere."
        ),
        epilog=(
            "Stop the service and copy /data/application.sqlite3 out of the "
            "container first; see this script's module docstring. Never run "
            "regenerate-derived on the copy: it drops the stored reports."
        ),
    )
    parser.add_argument(
        "--database",
        required=True,
        type=Path,
        help="a copy of application.sqlite3; opened read-only",
    )
    parser.add_argument(
        "--detail",
        type=Path,
        help=(
            "also write a private JSON file listing every changed field with "
            "its current and new value, the owner's answer and Automatic's "
            "decision, and every disagreement, for the owner to read; the "
            "file must not exist yet"
        ),
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    arguments = _parser().parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    detail = cast("Path | None", arguments.detail)
    try:
        if detail is not None and (detail.exists() or detail.is_symlink()):
            raise Refusal("detail path already exists")
        connection = open_database(cast("Path", arguments.database))
        try:
            replay = replay_database(connection)
        finally:
            connection.close()
        if detail is not None:
            write_detail(detail, replay)
    except Refusal as refusal:
        errors.write(f"written_form_replay: {refusal}\n")
        return 2
    output.write(
        json.dumps(summary(replay, detail_written=detail is not None), indent=2) + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
