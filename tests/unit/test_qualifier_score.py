"""The model qualifier's pure scorers, on invented answers and replies.

Nothing here reads a file or the network: each scorer gets the owner's
frozen answer and an admitted reply as plain data.
"""

from __future__ import annotations

import pytest
from scripts import qualifier_pack as qp
from scripts import qualifier_score as qs

from mechanical_librarian.application.cover_observation import (
    CURRENT_CONTRACT,
    REVISED_CONTRACT,
)

# The ordinary answer to every revised question.
OWNER = {
    "composition": "minimal",
    "promotional_text": "absent",
    "platform_banner": "absent",
    "tie_in": "absent",
    "cover_image_kind": "front_cover",
    "reproduction": "clean",
    "overlay_marking": "absent",
    "format_branding": "absent",
    "explicit_imagery": "absent",
    "non_english_text": "none",
    "series_styling": "standalone",
}
# A model that agrees with OWNER on the current vocabulary.
CURRENT = {
    "placeholder": "absent",
    "reproduction": "clean",
    "overlay_marking": "absent",
    "format_branding": "absent",
    "composition": "minimal",
    "medium": "illustrated",
    "promotional_text": "absent",
    "tie_in_branding": "absent",
    "explicit_imagery": "absent",
    "cover_text_language": "english",
    "series_styling": "standalone",
    "thumbnail_legibility": "legible",
}

# ------------------------------------------------------------------- cover


def test_owner_answers_cover_every_revised_question() -> None:
    assert set(OWNER) == set(qp.QUESTIONS)
    assert set(CURRENT) == set(CURRENT_CONTRACT.names)


@pytest.mark.parametrize(
    ("question", "answer", "dimension", "expected"),
    [
        ("cover_image_kind", "designed_placeholder", "placeholder", "present"),
        ("cover_image_kind", "front_cover", "placeholder", "absent"),
        ("cover_image_kind", "non_cover_image", "placeholder", None),
        ("overlay_marking", "present", "overlay_marking", "present"),
        ("format_branding", "audiobook", "format_branding", "audiobook"),
        ("composition", "minimal", "composition", "minimal"),
        ("composition", "busy", "composition", "dense"),
        ("composition", "moderate", "composition", None),
        ("promotional_text", "minor", "promotional_text", "present"),
        ("promotional_text", "prominent", "promotional_text", "present"),
        ("tie_in", "adaptation_sticker_or_banner", "tie_in_branding", "present"),
        ("tie_in", "adaptation_art", "tie_in_branding", "present"),
        ("tie_in", "franchise_text_only", "tie_in_branding", None),
        ("explicit_imagery", "suggestive", "explicit_imagery", "suggestive"),
        ("series_styling", "omnibus_or_set", "series_styling", "omnibus_or_set"),
        ("series_styling", "unknown", "series_styling", None),
    ],
    ids=[
        "placeholder_present",
        "placeholder_absent",
        "not_a_cover_unscored",
        "overlay_identity",
        "format_identity",
        "minimal",
        "busy_is_dense",
        "moderate_unscored",
        "minor_promotion_present",
        "prominent_promotion_present",
        "sticker_tie_in_present",
        "art_tie_in_present",
        "franchise_text_unscored",
        "explicit_identity",
        "series_identity",
        "cant_tell_unscored",
    ],
)
def test_the_current_mapping_follows_the_contract_table(
    question: str, answer: str, dimension: str, expected: str | None
) -> None:
    values = qs.owner_cover_values({**OWNER, question: answer}, "current")
    assert values[dimension] == expected


def test_dimensions_with_no_revised_answer_are_not_scored() -> None:
    scored = set(qs.owner_cover_values(OWNER, "current"))
    assert scored == set(CURRENT) - {
        "reproduction",
        "medium",
        "cover_text_language",
        "thumbnail_legibility",
    }
    assert set(qs.owner_cover_values(OWNER, "revised")) == set(REVISED_CONTRACT.names)


def test_a_model_unknown_against_a_scored_value_is_an_error() -> None:
    owner = {"one": {**OWNER, "composition": "moderate"}}
    model = {"one": {**CURRENT, "placeholder": "unknown", "composition": "unknown"}}
    tally = qs.score_cover_case(owner, model, "current")
    # Composition is unscored (moderate), so only the placeholder counts.
    assert (tally.fields, tally.errors, tally.model_unknown) == (7, 1, 1)
    assert dict(tally.by_dimension) == {"placeholder": 1}


def test_cover_secondary_measures_count_rare_values_and_claims() -> None:
    owner = {
        "one": {**OWNER, "tie_in": "adaptation_art"},
        "two": {**OWNER, "promotional_text": "prominent"},
    }
    model = {
        "one": {**CURRENT, "tie_in_branding": "present", "placeholder": "present"},
        "two": dict(CURRENT),
    }
    tally = qs.score_cover_case(owner, model, "current")
    document = tally.document()
    # Composition has no ordinary value, so every answer to it is reported.
    assert document["owner_values"] == {
        "composition": {"minimal": {"hit": 2, "miss": 0}},
        "promotional_text": {"present": {"hit": 0, "miss": 1}},
        "tie_in_branding": {"present": {"hit": 1, "miss": 0}},
    }
    assert document["claims_the_owner_did_not_make"] == {"placeholder": {"present": 1}}
    assert document["errors"] == 2


def test_a_missing_report_scores_every_field_as_an_error() -> None:
    owner = {"one": OWNER, "two": OWNER}
    tally = qs.score_cover_case(owner, None, "revised")
    assert (tally.fields, tally.errors, tally.model_unknown) == (22, 22, 0)
    assert tally.claims == {}


# ------------------------------------------------------------- description

ANSWER = {"disposition": "ready", "remove": ["bestselling"], "keep": ["lighthouse"]}
SOURCES = ("A bestselling tale of a lighthouse keeper.",)


@pytest.mark.parametrize(
    ("answer", "output", "correct"),
    [
        (ANSWER, {"description": "A tale of a lighthouse.", "disposition": "ready"}, 1),
        (
            ANSWER,
            {"description": "A bestselling lighthouse.", "disposition": "ready"},
            0,
        ),
        (ANSWER, {"description": "A tale of a keeper.", "disposition": "ready"}, 0),
        (
            ANSWER,
            {"description": "A tale of a lighthouse.", "disposition": "needs_review"},
            0,
        ),
        (
            {**ANSWER, "disposition": "either"},
            {"description": "A tale of a lighthouse.", "disposition": "needs_review"},
            1,
        ),
        (
            ANSWER,
            {"description": "A tale of a <b>lighthouse</b>.", "disposition": "ready"},
            0,
        ),
        (
            {**ANSWER, "disposition": "needs_review"},
            {
                "description": "A tale of a <b>lighthouse</b>.",
                "disposition": "needs_review",
            },
            1,
        ),
        (ANSWER, None, 0),
    ],
    ids=[
        "right",
        "must_go_kept",
        "must_stay_dropped",
        "disposition_differs",
        "either_disposition",
        "ready_below_the_floor",
        "floor_only_for_ready",
        "no_admitted_reply",
    ],
)
def test_a_description_is_right_only_when_every_rule_holds(
    answer: dict[str, object], output: dict[str, str] | None, correct: int
) -> None:
    tally = qs.score_description_case(answer, SOURCES, output)
    assert tally.correct == correct


@pytest.mark.parametrize(
    "description",
    [
        "&lt;br&gt;\u200b",
        "A tale of a lighthouse. &#" + "1" * 5000 + ";",
        "A tale of a lighthouse. &amp;#" + "1" * 5000 + ";",
    ],
    ids=[
        "shows_nothing_once_read",
        "unreadable_reference",
        "unreadable_once_decoded",
    ],
)
def test_a_ready_reply_automatic_would_refuse_is_a_floor_failure(
    description: str,
) -> None:
    """The scorer counts what Automatic would write, and a reference that
    cannot be read is one floor failure, not a stopped run."""
    output = {"description": description, "disposition": "ready"}
    tally = qs.score_description_case(ANSWER, SOURCES, output)
    assert (tally.floor_failures, tally.correct) == (1, 0)


def test_terms_match_whole_words_only() -> None:
    answer = {"disposition": "either", "remove": ["art"], "keep": ["keeper's"]}
    output = {
        "description": "A party for the keeper’s art-ful crew.",
        "disposition": "ready",
    }
    tally = qs.score_description_case(answer, ("Art and a keeper's party.",), output)
    # "art" inside "party" is no match, but "art" before a dash is one.
    assert (tally.removed, tally.kept) == (0, 1)
    output = {"description": "A party for the keeper’s crew.", "disposition": "ready"}
    tally = qs.score_description_case(answer, ("Art and a keeper's party.",), output)
    assert (tally.removed, tally.kept, tally.correct) == (1, 1, 1)


def test_description_secondary_measures() -> None:
    output = {
        "description": "A shimmering tale of a lighthouse keeper.",
        "disposition": "ready",
    }
    document = qs.score_description_case(ANSWER, SOURCES, output).document()
    assert document == {
        "cases": 1,
        "correct": 1,
        "disposition_agrees": 1,
        "floor_failures": 0,
        "keep_terms": 1,
        "kept": 1,
        "output_words": 4,
        "ready": 1,
        "remove_terms": 1,
        "removed": 1,
        "words_in_no_source": 1,
    }


# ------------------------------------------------------------------- taste

WITH_CURRENT = [
    {"art": "A", "current": True},
    {"art": "B", "current": False},
    {"art": "C", "current": False},
]
NO_CURRENT = WITH_CURRENT[1:]


@pytest.mark.parametrize(
    ("images", "owner", "verdict", "correct"),
    [
        (WITH_CURRENT, "B", {"decision": "choose", "candidate": 1}, 1),
        (WITH_CURRENT, "B", {"decision": "choose", "candidate": 2}, 0),
        (WITH_CURRENT, "A", {"decision": "keep_current", "candidate": None}, 1),
        (WITH_CURRENT, "A", {"decision": "abstain", "candidate": None}, 1),
        (WITH_CURRENT, "B", {"decision": "abstain", "candidate": None}, 0),
        (NO_CURRENT, "B", {"decision": "abstain", "candidate": None}, 0),
        (NO_CURRENT, "C", {"decision": "choose", "candidate": 1}, 1),
        (WITH_CURRENT, "A", None, 0),
    ],
    ids=[
        "choose_owners_art",
        "choose_other_art",
        "keep_when_owner_kept",
        "abstain_counts_as_keep",
        "abstain_when_owner_switched",
        "abstain_without_current",
        "choose_without_current",
        "no_verdict",
    ],
)
def test_taste_picks_are_scored_at_art_level(
    images: list[dict[str, object]],
    owner: str,
    verdict: dict[str, object] | None,
    correct: int,
) -> None:
    assert qs.score_taste_pick(images, owner, verdict).correct == correct


def test_taste_secondary_measures() -> None:
    total = qs.TasteTally()
    for owner, verdict in (
        ("B", {"decision": "choose", "candidate": 1}),
        ("B", {"decision": "choose", "candidate": 2}),
        ("A", {"decision": "abstain", "candidate": None}),
        ("A", {"decision": "choose", "candidate": 1}),
    ):
        total.add(qs.score_taste_pick(WITH_CURRENT, owner, verdict))
    assert total.document() == {
        "abstentions": 1,
        "correct": 2,
        "correct_switches": 1,
        "keep_cases": 2,
        "kept_when_keep": 1,
        "no_verdict": 0,
        "picks": 4,
        "switches": 3,
        "wrong_switches": 2,
    }


# ------------------------------------------------------- noise and verdict


def test_identical_replies_give_no_difference() -> None:
    clusters = [qs.Cluster(3, 3), qs.Cluster(0, 0), qs.Cluster(5, 5)]
    assert qs.difference(clusters, percent=False) == 0
    assert qs.paired_interval(clusters, "seed", percent=False) == (0.0, 0.0)


def test_the_interval_is_reproducible_from_its_seed() -> None:
    clusters = [qs.Cluster(c, r) for c, r in ((3, 1), (0, 2), (5, 5), (1, 0))]
    first = qs.paired_interval(clusters, "pack:cover", percent=False)
    assert qs.paired_interval(clusters, "pack:cover", percent=False) == first
    assert first[0] <= qs.difference(clusters, percent=False) <= first[1]


def test_the_bootstrap_moves_every_field_of_a_case_together() -> None:
    # All ten errors sit in one case: a resample holds it zero, one or two
    # times, so the difference moves in steps of ten.
    clusters = [qs.Cluster(10, 0), qs.Cluster(0, 0)]
    low, high = qs.paired_interval(clusters, "seed", percent=False, resamples=2000)
    assert (low, high) == (0.0, 20.0)


def test_percent_differences_weigh_each_case_by_its_picks() -> None:
    clusters = [qs.Cluster(3, 2, 3), qs.Cluster(0, 0, 3)]
    assert qs.difference(clusters, percent=True) == pytest.approx(100 / 6)
    low, high = qs.paired_interval(clusters, "seed", percent=True)
    assert low == 0.0
    assert high == pytest.approx(100 / 3)


@pytest.mark.parametrize(
    ("rejected", "complete", "candidate", "reference", "lower", "verdict"),
    [
        (False, True, 5, 5, False, "passed"),
        (False, True, 4, 5, False, "failed"),
        (False, True, 6, 5, False, "passed"),
        (False, True, 5, 5, True, "passed"),
        (False, True, 6, 5, True, "failed"),
        (True, True, 9, 5, False, "failed"),
        (True, False, 9, 5, False, "failed"),
        (False, False, 9, 5, False, "incomplete"),
    ],
    ids=[
        "tie_passes",
        "worse_fails",
        "better_passes",
        "tie_passes_when_lower_is_better",
        "more_errors_fail",
        "rejected_reply_fails",
        "rejected_before_incomplete",
        "incomplete",
    ],
)
def test_the_pass_rule_is_literal(
    rejected: bool,
    complete: bool,
    candidate: int,
    reference: int,
    lower: bool,
    verdict: str,
) -> None:
    assert (
        qs.task_verdict(
            candidate_rejected=rejected,
            complete=complete,
            candidate=candidate,
            reference=reference,
            lower_is_better=lower,
        )
        == verdict
    )
