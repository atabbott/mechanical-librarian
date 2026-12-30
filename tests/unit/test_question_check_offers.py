"""Which fields offer the owner a choice, as the question check reads them."""

from __future__ import annotations

import pytest

from mechanical_librarian.domain.human_decision import offers_choice


def _proposal(destination: str, outcome: str, reason: str) -> dict[str, object]:
    return {
        "destination": destination,
        "result": {
            "outcome": outcome,
            "reasons": [reason],
            "alternatives": [{"assessment": "supported"}],
        },
    }


@pytest.mark.parametrize(
    "outcome, reason",
    (
        ("ineligible", "policy_ignored"),
        ("keep", "positive_preservation_evidence"),
    ),
    ids=("ignored", "sources_agree"),
)
def test_a_field_with_nothing_to_choose_does_not_wait_for_the_field_beside_it(
    outcome: str, reason: str
) -> None:
    """Title, subtitle and series each ask their own question (#2986), so a
    title that offers nothing does not wait for a subtitle still offered."""
    offer = (
        _proposal("publisher", outcome, reason),
        _proposal("authors", "propose_change", "unique_typed_candidate"),
        _proposal("title", outcome, reason),
        _proposal("subtitle", "propose_change", "unique_typed_candidate"),
    )
    assert {
        name: offers_choice(offer, name)
        for name in ("publisher", "authors", "title", "subtitle", "language")
    } == {
        "publisher": False,
        "authors": True,
        "title": False,
        "subtitle": True,
        "language": False,
    }
