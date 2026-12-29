"""The check of a new taste profile against the owner's picks (#1418)."""

from __future__ import annotations

import hashlib

import pytest

from mechanical_librarian.application.cover_taste_check import (
    TASTE_CHECK_PICKS,
    TasteCheckPick,
    taste_check_outcome,
    taste_check_picks,
)
from mechanical_librarian.application.cover_taste_inputs import (
    TasteCandidateSource,
    TasteDecisionSource,
)
from mechanical_librarian.application.cover_taste_judge_contract import TasteVerdict
from tests.support.cover_taste import canonical, stored_preview

_PAYLOADS = {
    hashlib.sha256(payload).hexdigest(): payload
    for payload in (stored_preview(number) for number in range(1, 4))
}
_STORED = tuple(_PAYLOADS)


def _cover(name: str, index: int, art: str, current: bool) -> TasteCandidateSource:
    digest = _STORED[index]
    return TasteCandidateSource(
        reference=name,
        preview_sha256=digest,
        transport_sha256=canonical(_PAYLOADS[digest]).digest,
        width=600,
        height=900,
        current=current,
        rank=None,
        ordinal=index,
        wrong_shape=False,
        art=art,
    )


def _decision(number: int, *covers: TasteCandidateSource) -> TasteDecisionSource:
    return TasteDecisionSource(f"selection-{number}", "ebook", "chosen", covers)


def _picks(count: int) -> tuple[TasteCheckPick, ...]:
    covers = (_cover("current", 0, "a", True), _cover("chosen", 1, "b", False))
    return taste_check_picks(
        [_decision(number, *covers) for number in range(count)], _PAYLOADS.__getitem__
    )


def test_each_pick_is_the_owners_cover_beside_another_art() -> None:
    copy = _cover("copy", 2, "b", True)
    other = _cover("other", 0, "a", False)
    chosen = _cover("chosen", 1, "b", False)
    [pick] = taste_check_picks(
        [_decision(1, chosen, copy, other), _decision(2, chosen, copy)],
        _PAYLOADS.__getitem__,
    )
    assert [image.reference for image in pick.images] == ["chosen", "other"]
    assert len(_picks(25)) == TASTE_CHECK_PICKS
    # A preview that is no longer the recorded one leaves its pick out.
    assert taste_check_picks([_decision(1, chosen, other)], lambda _: b"gone") == ()


@pytest.mark.parametrize(
    ("right", "wrong", "abstained", "silent", "outcome"),
    (
        (12, 0, 0, 0, "agrees"),
        # A difference in taste is no reason to refuse a profile.
        (5, 7, 0, 0, "agrees"),
        (4, 8, 0, 0, "against"),
        (0, 12, 0, 0, "against"),
        # Too few decided picks say nothing against it.
        (0, 5, 7, 0, "agrees"),
        (0, 6, 6, 0, "against"),
        (8, 0, 0, 4, "agrees"),
        (7, 0, 0, 5, "unanswered"),
    ),
)
def test_only_a_profile_against_most_picks_is_refused(
    right: int, wrong: int, abstained: int, silent: int, outcome: str
) -> None:
    verdicts = [
        *[TasteVerdict("choose", "chosen", 90, (1,))] * right,
        *[TasteVerdict("keep_current", None, 90, (1,))] * wrong,
        *[TasteVerdict("abstain", None, 90, (1,))] * abstained,
        *[None] * silent,
    ]
    assert taste_check_outcome(_picks(12), verdicts) == outcome


def test_a_build_with_nothing_to_compare_is_not_refused() -> None:
    assert taste_check_outcome((), ()) == "agrees"
