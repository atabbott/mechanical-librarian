"""Which fields the question check treats as on Ignore (#2721)."""

from __future__ import annotations

from typing import Any, cast

from mechanical_librarian.adapters.persistence import question_check_runner

_ITEM = ("primary", "books", "item-1")


def _proposal(destination: str, *, ignored: bool) -> dict[str, object]:
    return {
        "destination": destination,
        "result": {
            "outcome": "ineligible" if ignored else "propose_change",
            "reasons": ["policy_ignored"] if ignored else ["unique_typed_candidate"],
            "alternatives": [],
        },
    }


class _Waiting:
    """A record holding an unwritten choice for the fields in ``waiting``."""

    def __init__(self, *waiting: str) -> None:
        self.waiting = waiting

    def execute(self, _sql: str, _parameters: tuple[str, ...]) -> Any:
        return [(field, f"answer-{field}", None, "null") for field in self.waiting]


def _ignored(waiting: _Waiting, offer: tuple[dict[str, object], ...], field: str):
    return question_check_runner.ignored_field(cast(Any, waiting), offer, _ITEM, field)


def test_a_field_withheld_for_ignore_is_ignored_and_others_are_not() -> None:
    offer = (
        _proposal("publisher", ignored=True),
        _proposal("authors", ignored=False),
    )
    assert _ignored(_Waiting("authors"), offer, "publisher")
    assert not _ignored(_Waiting(), offer, "authors")
    assert not _ignored(_Waiting(), offer, "language")


def test_an_ignored_title_waits_for_a_subtitle_choice_asked_again() -> None:
    """Title, subtitle and series share one question, so a title on Ignore is
    not written alone while the owner's subtitle choice is asked again."""
    offer = (
        _proposal("title", ignored=True),
        _proposal("subtitle", ignored=False),
        _proposal("series", ignored=True),
    )
    assert not _ignored(_Waiting("subtitle"), offer, "title")
    assert _ignored(_Waiting(), offer, "title")
    # A sibling also on Ignore is written with it.
    assert _ignored(_Waiting("series"), offer, "title")
    # A sibling the case offers no choice on is not asked again.
    kept = (*offer[:1], _proposal("subtitle", ignored=False) | {"result": {}})
    assert _ignored(_Waiting("subtitle"), kept, "title")
