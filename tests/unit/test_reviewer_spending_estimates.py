"""What waiting reviewer questions are estimated to cost (ADR-0120
decisions 11, 12 and 15, #2278), with exact worked values.

The release measured gpt-6-luna through OpenRouter: 100 cover questions for
$0.0636415 and 50 description questions for $0.008565275, so one question
is $0.000636415 and $0.0001713055. Claude Sonnet's table prices are 20 times
gpt-6-luna's on both input ($2 over $0.10) and output ($10 over $0.50).
"""

from __future__ import annotations

from decimal import Decimal

from mechanical_librarian.application.reviewer_access import _evidence
from mechanical_librarian.application.reviewer_spending_estimates import (
    ModelPrices,
    Waiting,
    catalogue,
    estimate,
    fits,
    lab_prices,
    per_question,
    questions_per_work,
    release_figure,
    stand_in,
)

_LUNA = lab_prices("openai", "gpt-6-luna")
_SONNET = lab_prices("anthropic", "claude-sonnet-5-5")


def test_the_release_figure_is_the_measured_cost_of_one_question() -> None:
    assert release_figure("cover_observation", _evidence()) == Decimal("0.000636415")
    assert release_figure("description_rewrite", _evidence()) == Decimal("0.0001713055")
    assert release_figure("cover_taste_build", _evidence()) is None
    assert release_figure("cover_taste_judge", _evidence()) is None


def test_before_20_are_settled_the_release_figure_is_scaled_to_the_price() -> None:
    """Rounded up to a whole nanodollar."""
    assert per_question("cover_observation", _LUNA, None, _evidence()) == 636_415
    assert per_question("description_rewrite", _LUNA, None, _evidence()) == 171_306
    assert per_question("cover_observation", _SONNET, None, _evidence()) == 12_728_300
    assert (
        per_question("description_rewrite", _SONNET, (100, 19), _evidence())
        == 3_426_110
    )
    # The larger ratio of the two prices: 40 times on output.
    dear_output = ModelPrices(Decimal("0.10"), Decimal("20"))
    assert per_question("cover_observation", dear_output, None, _evidence()) == (
        25_456_600
    )
    # No price, or a taste task: no estimate.
    assert per_question("cover_observation", None, None, _evidence()) is None
    assert per_question("cover_taste_judge", _SONNET, None, _evidence()) is None


def test_from_20_settled_the_installation_average_stands() -> None:
    assert per_question("cover_observation", _SONNET, (1_000, 20), _evidence()) == 50
    assert per_question("cover_observation", None, (1_001, 20), _evidence()) == 51
    assert per_question("cover_taste_judge", None, (4_000, 40), _evidence()) == 100


def test_an_openrouter_selection_scales_by_its_saved_catalogue_prices() -> None:
    """Catalogue prices are per token: $0.000002 and $0.00001 are Sonnet's."""
    assert catalogue("0.000002", "0.00001") == _SONNET
    assert catalogue(None, "0.00001") is None
    assert per_question(
        "cover_observation", catalogue("0.000002", "0.00001"), None, _evidence()
    ) == (12_728_300)


def test_the_stand_in_is_three_pictures_and_a_32_kib_prompt_at_worst() -> None:
    """gpt-6-luna: 32,768 prompt bytes, the 2,048 allowance and three
    pictures of 3,000 tokens at the dearest input price, $0.125 a million,
    and 8,192 output tokens at $0.50 a million, with the regional 10%."""
    assert stand_in("cover_observation", "openai", "gpt-6-luna", _LUNA) == 10_530_300
    assert stand_in("cover_observation", "openrouter", "example/vision", None) is None
    # An OpenRouter model outside the table: 64,816 prompt tokens with
    # three pictures of 10,000 at twice $0.10 a million, and 8,192 output
    # tokens at twice $0.50 a million.
    assert (
        stand_in("cover_observation", "openrouter", "example/vision", _LUNA)
        == 21_155_200
    )


def test_the_rough_number_at_a_click_takes_the_last_reads_questions_a_work() -> None:
    assert questions_per_work(None) == 1
    assert questions_per_work((0, 0)) == 1
    assert questions_per_work((5, 10)) == Decimal("0.5")
    assert questions_per_work((30, 10)) == 1


def test_an_estimate_fits_when_it_and_its_dearest_question_are_within_what_is_left() -> (
    None
):
    """1,722 covers at $0.0127283 and 32 descriptions at $0.00342611 are an
    estimated $22.02776812, with a dearest question of $0.50."""
    waiting = [
        Waiting(1_722, 12_728_300, 500_000_000),
        Waiting(32, 3_426_110, 100_000_000),
    ]
    assert estimate(waiting) == 22_027_768_120
    assert fits(waiting, 22_027_768_120)
    assert not fits(waiting, 22_027_768_119)
    # The dearest question alone does not fit.
    assert not fits([Waiting(1, 1, 500_000_000)], 499_999_999)
    # A task with questions and no figure, or no worst case, waits.
    assert estimate([Waiting(3, None, 1)]) is None
    assert not fits([Waiting(3, None, 1)], 10**12)
    assert not fits([Waiting(3, 1, None)], 10**12)
    # A task with nothing waiting counts for nothing.
    assert estimate([Waiting(0, None, None), Waiting(2, 5, 5)]) == 10
    assert fits([Waiting(0, None, None)], 0)
