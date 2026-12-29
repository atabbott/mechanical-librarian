"""Check a new taste profile against the owner's own picks before it is kept.

A profile is what one model wrote from covers, so before it can suggest or
switch anything the taste judge reads its new rules on some of the picks it was
written from: the cover the owner chose beside one they passed over. Tastes are
broad, so a profile need not agree with every pick. It is refused only when it
goes against most of those it decides (ADR-0095, #1418).
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from mechanical_librarian.application.cover_taste_inputs import (
    TasteDecisionSource,
    seal_taste_previews,
    taste_previews,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeImage,
    TasteVerdict,
    admit_taste_judge_request,
)
from mechanical_librarian.domain.cover_taste import TasteProfile

# Picks asked about, answers needed for the check to count, and decided picks
# below which a profile cannot be said to go against the owner.
TASTE_CHECK_PICKS: Final = 12
TASTE_CHECK_ANSWERS: Final = 8
TASTE_CHECK_DECIDED: Final = 6

TasteCheckOutcome = Literal["agrees", "against", "unanswered"]


@dataclass(frozen=True, slots=True)
class TasteCheckPick:
    """One pick as the judge sees it, and the cover the owner chose."""

    medium: Literal["ebook", "audiobook"]
    images: tuple[TasteJudgeImage, ...]
    chosen: str

    def request(self, profile: TasteProfile) -> AdmittedTasteJudgeRequest:
        # The profile has no version until it is kept; the first stands in.
        return admit_taste_judge_request(self.medium, 1, profile, self.images)

    def agrees(self, verdict: TasteVerdict) -> bool | None:
        """Whether the verdict ends on the owner's cover; None if it abstains."""
        if verdict.decision == "abstain":
            return None
        if verdict.decision == "choose":
            return verdict.candidate == self.chosen
        return any(
            image.current and image.reference == self.chosen for image in self.images
        )


def taste_check_picks(
    decisions: Sequence[TasteDecisionSource], read_preview: Callable[[str], bytes]
) -> tuple[TasteCheckPick, ...]:
    """Up to `TASTE_CHECK_PICKS` picks in a stable order that favours none,
    each the chosen cover and the first other art the build would send."""
    picks: list[TasteCheckPick] = []
    for decision in sorted(
        decisions,
        key=lambda item: hashlib.sha256(item.selection_id.encode("utf-8")).hexdigest(),
    ):
        if len(picks) == TASTE_CHECK_PICKS:
            break
        chosen, *others = taste_previews(decision)
        passed = next((other for other in others if other.art != chosen.art), None)
        if passed is None:
            continue
        pair = [chosen, passed]
        sealed = seal_taste_previews(pair, read_preview)
        if sealed is None:
            continue
        picks.append(
            TasteCheckPick(
                decision.medium,
                tuple(
                    TasteJudgeImage(
                        cover.reference,
                        cover.current,
                        cover.width,
                        cover.height,
                        cover.transport_sha256,
                        png,
                    )
                    for cover, (png, _jpeg) in zip(pair, sealed, strict=True)
                ),
                chosen.reference,
            )
        )
    return tuple(picks)


def taste_check_outcome(
    picks: Sequence[TasteCheckPick], verdicts: Sequence[TasteVerdict | None]
) -> TasteCheckOutcome:
    """What the verdicts say, one per pick asked about and None where no
    readable answer came."""
    answers = [
        pick.agrees(verdict)
        for pick, verdict in zip(picks, verdicts, strict=True)
        if verdict is not None
    ]
    if len(answers) < min(TASTE_CHECK_ANSWERS, len(picks)):
        return "unanswered"
    decided = [answer for answer in answers if answer is not None]
    if len(decided) < TASTE_CHECK_DECIDED:
        return "agrees"
    return "against" if 3 * decided.count(False) >= 2 * len(decided) else "agrees"


__all__ = [
    "TASTE_CHECK_ANSWERS",
    "TASTE_CHECK_PICKS",
    "TasteCheckOutcome",
    "TasteCheckPick",
    "taste_check_outcome",
    "taste_check_picks",
]
