"""What waiting reviewer questions are estimated to cost, and whether they
fit what is left of the monthly limit (ADR-0120 decisions 11, 12 and 15).

Whole nanodollars, rounded up; no transport and no store. One question's
figure is this installation's own average for its task, service and model
once 20 of its questions are settled with a price, else the release's
measured figure scaled to the model's price. The release measured covers and
descriptions on gpt-6-luna only, so the scale is the larger of the model's
input and output price over that table entry's, one question a work stands
for each task, and taste tasks have no release figure (the settled interim
rules of OWNER-1, contract section 3).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from typing import Final

from mechanical_librarian.application.reviewer_contracts import LAB_OUTPUT_TOKENS
from mechanical_librarian.application.reviewer_model_families import (
    family_entry,
    model_entry,
)
from mechanical_librarian.application.reviewer_spending import (
    CataloguePrices,
    image_tokens,
    lab_worst_case,
    nanodollars,
    openrouter_image_tokens,
    openrouter_worst_case,
)
from mechanical_librarian.domain.reviewer_access import ReviewerEngine, ReviewerTask
from mechanical_librarian.domain.reviewer_cost import ReviewerCostEstimate

# Settled questions with a price before the installation's own average
# stands (decision 11).
SETTLED_FLOOR: Final = 20
# The release's measured rows name these tasks.
_MEASURED: Final[dict[ReviewerTask, str]] = {
    "cover_observation": "cover",
    "description_rewrite": "description",
}
_MILLION: Final = Decimal(1_000_000)
# The stand-in question before any is opened: a 16 KiB packet with as much
# again for the instruction and schema, and three pictures (270 over 100
# works, rounded up), each at the most its rule allows.
STAND_IN_PROMPT: Final = 32_768
STAND_IN_IMAGES: Final = 3


@dataclass(frozen=True, slots=True)
class ModelPrices:
    """A model's input and output price in dollars per million tokens: the
    family table's for a lab, the selection's saved catalogue prices for
    OpenRouter."""

    input: Decimal
    output: Decimal


def lab_prices(engine: ReviewerEngine, model: str) -> ModelPrices | None:
    """The family table's prices of a lab model; None for any other."""
    entry = None if engine == "openrouter" else model_entry(engine, model)
    if entry is None:
        return None
    return ModelPrices(Decimal(entry.prices.input), Decimal(entry.prices.output))


def catalogue(prompt: str | None, completion: str | None) -> ModelPrices | None:
    """An OpenRouter selection's saved prices per token, per million; None
    when either is not listed."""
    if prompt is None or completion is None:
        return None
    return ModelPrices(Decimal(prompt) * _MILLION, Decimal(completion) * _MILLION)


def release_figure(
    task: ReviewerTask, evidence: Iterable[ReviewerCostEstimate]
) -> Decimal | None:
    """The release's measured cost of one question of ``task`` in dollars;
    None for a task it did not measure."""
    measured = _MEASURED.get(task)
    return next(
        (
            Decimal(row.total_cost_usd) / row.requests_attempted
            for row in evidence
            if row.task == measured
        ),
        None,
    )


def per_question(
    task: ReviewerTask,
    prices: ModelPrices | None,
    settled: tuple[int, int] | None,
    evidence: Iterable[ReviewerCostEstimate],
) -> int | None:
    """One question's estimate: the installation's average once enough are
    settled, else the release figure scaled to ``prices``, else None."""
    if settled is not None and settled[1] >= SETTLED_FLOOR:
        return -(-settled[0] // settled[1])
    figure = release_figure(task, evidence)
    if figure is None or prices is None:
        return None
    base = family_entry("gpt_luna").prices
    scale = max(
        prices.input / Decimal(base.input), prices.output / Decimal(base.output)
    )
    return nanodollars((figure * scale).quantize(Decimal("1e-12"), ROUND_CEILING))


def stand_in(
    task: ReviewerTask, engine: ReviewerEngine, model: str, prices: ModelPrices | None
) -> int | None:
    """The most the stand-in question may cost on this model; None with no
    usable price."""
    output = LAB_OUTPUT_TOKENS[task]
    entry = None if engine == "openrouter" else model_entry(engine, model)
    if entry is not None:
        return lab_worst_case(
            entry,
            STAND_IN_PROMPT,
            STAND_IN_IMAGES * image_tokens(entry.image_tokens, b""),
            output,
        )
    if prices is None:
        return None
    return openrouter_worst_case(
        CataloguePrices(
            2 * prices.input / _MILLION, 2 * prices.output / _MILLION, None, None
        ),
        STAND_IN_PROMPT,
        STAND_IN_IMAGES * openrouter_image_tokens(model, b""),
        STAND_IN_IMAGES,
        output,
    )


def questions_per_work(last_read: tuple[int, int] | None) -> Decimal:
    """The questions one work needs at a click: the last read's, at most one
    a task, else the release's measured one."""
    if last_read is None or last_read[1] == 0:
        return Decimal(1)
    return min(Decimal(1), Decimal(last_read[0]) / last_read[1])


@dataclass(frozen=True, slots=True)
class Waiting:
    """One task's waiting questions, the estimate of each, and the most the
    dearest of them may cost."""

    questions: int
    per_question: int | None
    dearest: int | None


def estimate(waiting: Iterable[Waiting]) -> int | None:
    """What the questions are estimated to cost together; None when a task
    with questions has no figure."""
    total = 0
    for value in waiting:
        if value.questions == 0:
            continue
        if value.per_question is None:
            return None
        total += value.questions * value.per_question
    return total


def fits(waiting: Iterable[Waiting], left: int) -> bool:
    """Whether the questions fit what is left: their estimate, and the worst
    case of the dearest of them, are each no more than ``left``."""
    values = [value for value in waiting if value.questions > 0]
    total = estimate(values)
    if total is None or any(value.dearest is None for value in values):
        return False
    return total <= left and all(
        value.dearest is not None and value.dearest <= left for value in values
    )


__all__ = [
    "SETTLED_FLOOR",
    "STAND_IN_IMAGES",
    "STAND_IN_PROMPT",
    "ModelPrices",
    "Waiting",
    "catalogue",
    "estimate",
    "fits",
    "lab_prices",
    "per_question",
    "questions_per_work",
    "release_figure",
    "stand_in",
]
