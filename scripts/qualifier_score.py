"""Pure scorers for the model qualifier: cover, description and taste.

A workbench instrument, deliberately not part of the installed product.
Nothing here reads a file or the network: ``scripts/model_qualifier.py``
hands each scorer the owner's frozen answers and the replies the product's
own admission accepted, and records what comes back. Every score is
built from counts; the pass rule is literal (ties pass) and the paired bootstrap
interval is information only. Any margin would be a pass mark, and pass
marks are the owner's.
"""

from __future__ import annotations

import hashlib
import random
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from mechanical_librarian.application.cover_observation import (
    CURRENT_CONTRACT,
    REVISED_CONTRACT,
)
from mechanical_librarian.domain.description_advice import (
    automatic_description_floor_met,
)

# Direct execution puts scripts/ on sys.path; the test import resolves the
# scripts namespace package.
try:
    from scripts.qualifier_pack import normalise_text, term_present
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    from qualifier_pack import (  # type: ignore[import-not-found,no-redef]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]
        normalise_text,
        term_present,
    )

Vocabulary = Literal["current", "revised"]
Verdict = Literal["passed", "failed", "incomplete"]
BOOTSTRAP_RESAMPLES = 10_000

# ---------------------------------------------------------------- cover (S3)

_REVISED_VALUES: dict[str, tuple[str, ...]] = {
    name: tuple(value for value, _meaning in values)
    for name, values in REVISED_CONTRACT.taxonomy
}


def _identity(name: str) -> tuple[str, dict[str, str | None]]:
    return name, {
        value: None if value == "unknown" else value for value in _REVISED_VALUES[name]
    }


# Each scored current dimension: the revised question it reads and how the
# owner's revised answer maps onto the current labels. None is unscored. The
# current `reproduction`, `medium`, `cover_text_language` and
# `thumbnail_legibility` have no revised answer to read (contract S3).
CURRENT_FROM_REVISED: dict[str, tuple[str, dict[str, str | None]]] = {
    "placeholder": (
        "cover_image_kind",
        {
            "designed_placeholder": "present",
            "front_cover": "absent",
            "non_cover_image": None,
            "unknown": None,
        },
    ),
    "overlay_marking": _identity("overlay_marking"),
    "format_branding": _identity("format_branding"),
    "composition": (
        "composition",
        {"minimal": "minimal", "busy": "dense", "moderate": None, "unknown": None},
    ),
    "promotional_text": (
        "promotional_text",
        {
            "absent": "absent",
            "minor": "present",
            "prominent": "present",
            "unknown": None,
        },
    ),
    "tie_in_branding": (
        "tie_in",
        {
            "absent": "absent",
            "adaptation_sticker_or_banner": "present",
            "adaptation_art": "present",
            "franchise_text_only": None,
            "unknown": None,
        },
    ),
    "explicit_imagery": _identity("explicit_imagery"),
    "series_styling": _identity("series_styling"),
}
REVISED_FROM_REVISED: dict[str, tuple[str, dict[str, str | None]]] = {
    name: _identity(name) for name in _REVISED_VALUES
}
# The ordinary value of each scored dimension; any other value the owner gave
# is reported with its hits and misses. Composition has none.
ORDINARY: dict[str, str | None] = {
    "placeholder": "absent",
    "overlay_marking": "absent",
    "format_branding": "absent",
    "composition": None,
    "promotional_text": "absent",
    "tie_in_branding": "absent",
    "explicit_imagery": "absent",
    "series_styling": "standalone",
    "platform_banner": "absent",
    "tie_in": "absent",
    "cover_image_kind": "front_cover",
    "reproduction": "clean",
    "non_english_text": "none",
}


def cover_mapping(
    vocabulary: Vocabulary,
) -> dict[str, tuple[str, dict[str, str | None]]]:
    return CURRENT_FROM_REVISED if vocabulary == "current" else REVISED_FROM_REVISED


def cover_contract_names(vocabulary: Vocabulary) -> tuple[str, ...]:
    contract = CURRENT_CONTRACT if vocabulary == "current" else REVISED_CONTRACT
    return contract.names


def owner_cover_values(
    answer: Mapping[str, str], vocabulary: Vocabulary
) -> dict[str, str | None]:
    """The owner's revised answer for one cover, on the sent vocabulary."""
    return {
        dimension: values[answer[question]]
        for dimension, (question, values) in cover_mapping(vocabulary).items()
    }


@dataclass
class CoverTally:
    fields: int = 0
    errors: int = 0
    model_unknown: int = 0
    by_dimension: Counter[str] = field(default_factory=Counter)
    hits: Counter[tuple[str, str]] = field(default_factory=Counter)
    misses: Counter[tuple[str, str]] = field(default_factory=Counter)
    claims: Counter[tuple[str, str]] = field(default_factory=Counter)

    def add(self, other: CoverTally) -> None:
        self.fields += other.fields
        self.errors += other.errors
        self.model_unknown += other.model_unknown
        self.by_dimension.update(other.by_dimension)
        self.hits.update(other.hits)
        self.misses.update(other.misses)
        self.claims.update(other.claims)

    def document(self) -> dict[str, Any]:
        return {
            "errors": self.errors,
            "errors_by_dimension": dict(sorted(self.by_dimension.items())),
            "fields_scored": self.fields,
            "model_unknown": self.model_unknown,
            "claims_the_owner_did_not_make": _nested(self.claims),
            "owner_values": {
                dimension: {
                    value: {
                        "hit": self.hits[(dimension, value)],
                        "miss": self.misses[(dimension, value)],
                    }
                    for value in sorted(
                        {v for d, v in (*self.hits, *self.misses) if d == dimension}
                    )
                }
                for dimension in sorted({d for d, _v in (*self.hits, *self.misses)})
            },
        }


def _nested(counter: Counter[tuple[str, str]]) -> dict[str, dict[str, int]]:
    nested: dict[str, dict[str, int]] = {}
    for (dimension, value), count in sorted(counter.items()):
        nested.setdefault(dimension, {})[value] = count
    return nested


def score_cover_case(
    answers: Mapping[str, Mapping[str, str]],
    observations: Mapping[str, Mapping[str, str]] | None,
    vocabulary: Vocabulary,
) -> CoverTally:
    """One case: the owner's answer per cover against the admitted report.

    `observations` maps each candidate reference to the model's labels, or
    is None when no admitted report exists; then every scored field is an
    error. A model `unknown` against a scored owner value is an error.
    """
    tally = CoverTally()
    for reference, answer in sorted(answers.items()):
        owner = owner_cover_values(answer, vocabulary)
        model = None if observations is None else observations[reference]
        for dimension, expected in owner.items():
            if expected is None:
                continue
            given = None if model is None else model[dimension]
            tally.fields += 1
            ordinary = ORDINARY[dimension]
            if given == "unknown":
                tally.model_unknown += 1
            if given != expected:
                tally.errors += 1
                tally.by_dimension[dimension] += 1
                if given is not None and given not in (ordinary, "unknown"):
                    tally.claims[(dimension, given)] += 1
            if expected != ordinary:
                outcome = tally.hits if given == expected else tally.misses
                outcome[(dimension, expected)] += 1
    return tally


# ---------------------------------------------------------- description (S5)

_WORD = re.compile(r"[^\W\d_]{4,}")


def _words(text: str) -> list[str]:
    return _WORD.findall(normalise_text(text))


@dataclass
class DescriptionTally:
    cases: int = 0
    correct: int = 0
    remove_terms: int = 0
    removed: int = 0
    keep_terms: int = 0
    kept: int = 0
    disposition_agrees: int = 0
    ready: int = 0
    floor_failures: int = 0
    output_words: int = 0
    words_in_no_source: int = 0

    def add(self, other: DescriptionTally) -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def document(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in sorted(self.__dataclass_fields__)}


def score_description_case(
    answer: Mapping[str, Any],
    descriptions: Sequence[str],
    output: Mapping[str, str] | None,
) -> DescriptionTally:
    """One case: the admitted rewrite against the owner's Must go and Must stay.

    `output` is the admitted `DescriptionAdviceOutput` as a dict, or None when
    no reply was admitted; then the case is wrong and no term counts.
    """
    tally = DescriptionTally(
        cases=1, remove_terms=len(answer["remove"]), keep_terms=len(answer["keep"])
    )
    if output is None:
        return tally
    text, disposition = output["description"], output["disposition"]
    tally.removed = sum(not term_present(term, text) for term in answer["remove"])
    tally.kept = sum(term_present(term, text) for term in answer["keep"])
    agrees = answer["disposition"] in ("either", disposition)
    tally.disposition_agrees = int(agrees)
    floor = True
    if disposition == "ready":
        tally.ready = 1
        floor = automatic_description_floor_met(text)
        tally.floor_failures = int(not floor)
    source = {word for description in descriptions for word in _words(description)}
    words = _words(text)
    tally.output_words = len(words)
    tally.words_in_no_source = sum(word not in source for word in words)
    tally.correct = int(
        agrees
        and floor
        and tally.removed == tally.remove_terms
        and tally.kept == tally.keep_terms
    )
    return tally


# ---------------------------------------------------------------- taste (S4)


@dataclass
class TasteTally:
    picks: int = 0
    correct: int = 0
    switches: int = 0
    correct_switches: int = 0
    wrong_switches: int = 0
    abstentions: int = 0
    keep_cases: int = 0
    kept_when_keep: int = 0
    no_verdict: int = 0

    def add(self, other: TasteTally) -> None:
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(self, name) + getattr(other, name))

    def document(self) -> dict[str, int]:
        return {name: getattr(self, name) for name in sorted(self.__dataclass_fields__)}


def score_taste_pick(
    images: Sequence[Mapping[str, Any]],
    owner_art: str,
    verdict: Mapping[str, Any] | None,
) -> TasteTally:
    """One held-out pick under one profile, at art level (contract S4).

    `verdict` holds the admitted decision and, for `choose`, the index of the
    chosen image in `images`; None when no verdict was admitted. Keeping the
    current cover or abstaining is right when the owner's art is the current
    art; abstaining with no current cover is wrong.
    """
    current = images[0]["art"] if images and images[0]["current"] else None
    keep = owner_art == current
    tally = TasteTally(picks=1, keep_cases=int(keep))
    if verdict is None:
        tally.no_verdict = 1
        return tally
    decision = verdict["decision"]
    if decision == "choose":
        right = images[verdict["candidate"]]["art"] == owner_art
        tally.switches = 1
        tally.correct_switches = int(right)
        tally.wrong_switches = int(not right)
    else:
        right = keep
        tally.abstentions = int(decision == "abstain")
        tally.kept_when_keep = int(keep)
    tally.correct = int(right)
    return tally


# ------------------------------------------------------ noise and verdict (S6)


@dataclass(frozen=True)
class Cluster:
    """One case: the candidate's and the reference's score and its weight."""

    candidate: int
    reference: int
    weight: int = 1


def difference(clusters: Sequence[Cluster], *, percent: bool) -> float:
    """Candidate minus reference: a count, or percentage points of the weight."""
    gap = sum(c.candidate - c.reference for c in clusters)
    if not percent:
        return float(gap)
    weight = sum(c.weight for c in clusters)
    return 100.0 * gap / weight if weight else 0.0


def paired_interval(
    clusters: Sequence[Cluster],
    seed: str,
    *,
    percent: bool,
    resamples: int = BOOTSTRAP_RESAMPLES,
) -> tuple[float, float]:
    """A 95% percentile interval of the paired difference over cases.

    Cases are resampled with replacement, so every field or profile of one
    case moves together. The seed makes `score` reproduce the interval.
    """
    if not clusters:
        return 0.0, 0.0
    chooser = random.Random(int(hashlib.sha256(seed.encode("utf-8")).hexdigest(), 16))
    count = len(clusters)
    gaps = [c.candidate - c.reference for c in clusters]
    weights = [c.weight for c in clusters]
    values = []
    for _ in range(resamples):
        picks = chooser.choices(range(count), k=count)
        gap = sum(gaps[index] for index in picks)
        if percent:
            weight = sum(weights[index] for index in picks)
            values.append(100.0 * gap / weight if weight else 0.0)
        else:
            values.append(float(gap))
    values.sort()
    lower = values[int(0.025 * resamples)]
    upper = values[max(0, -(-975 * resamples // 1000) - 1)]
    return lower, upper


def task_verdict(
    *,
    candidate_rejected: bool,
    complete: bool,
    candidate: float,
    reference: float,
    lower_is_better: bool,
) -> Verdict:
    """Passed only when complete with no rejected reply and a score at least
    the reference's; ties pass. No margin: that would be a pass mark."""
    if candidate_rejected:
        return "failed"
    if not complete:
        return "incomplete"
    at_least = candidate <= reference if lower_is_better else candidate >= reference
    return "passed" if at_least else "failed"
