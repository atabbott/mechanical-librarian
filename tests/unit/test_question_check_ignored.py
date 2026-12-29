"""Which fields the question check treats as on Ignore (#2721)."""

from __future__ import annotations

from mechanical_librarian.adapters.persistence.question_check_runner import (
    ignored_field,
)


def _proposal(destination: str, *, ignored: bool) -> dict[str, object]:
    return {
        "destination": destination,
        "result": {
            "outcome": "ineligible" if ignored else "propose_change",
            "reasons": ["policy_ignored"] if ignored else ["unique_typed_candidate"],
            "alternatives": [],
        },
    }


def test_a_field_withheld_for_ignore_is_ignored_and_others_are_not() -> None:
    """Title, subtitle and series each ask their own question (#2986), so a
    title on Ignore does not wait for a subtitle still offered."""
    offer = (
        _proposal("publisher", ignored=True),
        _proposal("authors", ignored=False),
        _proposal("title", ignored=True),
        _proposal("subtitle", ignored=False),
    )
    assert ignored_field(offer, "publisher")
    assert not ignored_field(offer, "authors")
    assert not ignored_field(offer, "language")
    assert ignored_field(offer, "title")
    assert not ignored_field(offer, "subtitle")
