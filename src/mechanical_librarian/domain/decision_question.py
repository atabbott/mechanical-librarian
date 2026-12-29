"""The question an owner answer was given against (ADR-0108, "The question check").

`decision_question` splits one field's question in two halves. The **offer
part** is every alternative the field itself offers, by value and lineage
rule: the offer digest's member document without its proposal id, so a new
case, episode or derived epoch that offers the same values for the same
reasons asks the same question. Title, subtitle and series each ask their own
question; a half stored before #2986 covers all three, which
`asked_offer_part` reads. The
**target part** is the Audiobookshelf state and value of the answered
destination only. Missing, null and empty fold into one empty state, as a
pin's fingerprint folds them; an unloaded, malformed or oversized value, and a
field the case did not read at all, each stay distinct, so they never equal a
value.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, cast

from mechanical_librarian.domain.review_case import LEVEL_COMBINATION_DESTINATIONS

DECISION_QUESTION_SCHEMA: Final = "decision-question-v1"
_EMPTY_STATES: Final = frozenset({"missing", "null", "empty"})


class OfferShapeError(ValueError):
    """A case's offer that is not the projection's shape."""


@dataclass(frozen=True, slots=True)
class DecisionQuestion:
    """The two halves, each a SHA-256 hex digest."""

    offer_part: str
    target_part: str


def offer_members(
    offer: Sequence[Mapping[str, object]], destination: str
) -> list[dict[str, object]] | None:
    """The member documents of one field's offer, each naming its proposal id.

    Each member lists every alternative by value and lineage rule (a level
    alternative names ``work_identity:<level>``, a live one no rule), sorted.
    The title, subtitle and series group lists every member the offer has.
    None when the offer has no proposal for ``destination``.
    """
    members = (
        LEVEL_COMBINATION_DESTINATIONS
        if destination in LEVEL_COMBINATION_DESTINATIONS
        else (destination,)
    )
    by_destination = {proposal.get("destination"): proposal for proposal in offer}
    if destination not in by_destination:
        return None
    data: list[dict[str, object]] = []
    for member in (value for value in members if value in by_destination):
        proposal = by_destination[member]
        result = proposal.get("result")
        lineage = proposal.get("lineage", {})
        if (
            type(result) is not dict
            or type(result.get("alternatives")) is not list
            or type(proposal.get("proposal_id")) is not str
            or type(lineage) is not dict
        ):
            raise OfferShapeError("offer is not a projected offer")
        data.append(
            {
                "alternatives": sorted(
                    (
                        {
                            "rule": cast(
                                "dict[str, object]",
                                lineage.get(alternative["alternative_id"], {}),
                            ).get("rule"),
                            "value": alternative["value"],
                        }
                        for alternative in cast(
                            "list[dict[str, object]]", result["alternatives"]
                        )
                    ),
                    key=canonical,
                ),
                "destination": member,
                "proposal_id": proposal["proposal_id"],
            }
        )
    return data


def target_part(destination: str, field: Mapping[str, object] | None) -> str:
    """The target half for one recorded target field, as a case or a
    decision's `target_field_document` copy holds it (None where the case
    read no such field)."""
    state = "absent" if field is None else field.get("state")
    value = field.get("value") if field is not None and state == "value" else None
    if state in _EMPTY_STATES:
        state = "empty"
    return _digest(
        {
            "destination": destination,
            "part": "target",
            "schema": DECISION_QUESTION_SCHEMA,
            "state": state,
            "value": value,
        }
    )


def value_target_part(destination: str, written: tuple[object]) -> str:
    """The target half a case reads once ``written[0]``, a projected target
    value (None for a clear), is in the field: a verified write is read back
    as exactly the projected value."""
    value = written[0]
    return target_part(
        destination,
        {"state": "empty", "value": None}
        if value is None
        else {"state": "value", "value": value},
    )


def decision_question(
    offer: Sequence[Mapping[str, object]],
    target_field: Mapping[str, object] | None,
    destination: str,
) -> DecisionQuestion | None:
    """One field's question on a case: its current offer and its recorded
    target field. None when the offer has no proposal for the field."""
    members = offer_members(offer, destination)
    if members is None:
        return None
    return DecisionQuestion(
        _offer_part(_own(members, destination)),
        target_part(destination, target_field),
    )


def asked_offer_part(
    stored: str,
    offer: Sequence[Mapping[str, object]],
    destination: str,
    given: Sequence[Mapping[str, object]] | None,
    *,
    level_changed: bool,
) -> str | None:
    """The offer half an answer was given against, as `decision_question`
    states it for ``offer``, the new case's (#2986).

    ``stored`` is the half the answer keeps, and ``given`` the current offer
    of the case it was given on, None where that case is no longer stored. A
    half stored before #2986 covers title, subtitle and series together: it
    stands where the three offer what they did, and becomes the field's own
    where ``given`` still shows which choices it covered. Otherwise it stays
    as it is and equals no field's own. None, which matches no question,
    where Book matching changed between the two cases and another of the
    three offers something else now: such a change asks all three again.
    """
    members = offer_members(offer, destination)
    if members is None:
        return stored
    if stored == _offer_part(members):
        return _offer_part(_own(members, destination))
    asked = None if given is None else offer_members(given, destination)
    if asked is None:
        return stored
    if level_changed and _offer_part(
        [member for member in asked if member["destination"] != destination]
    ) != _offer_part(
        [member for member in members if member["destination"] != destination]
    ):
        return None
    if stored == _offer_part(asked):
        return _offer_part(_own(asked, destination))
    return stored


def _own(
    members: Sequence[dict[str, object]], destination: str
) -> list[dict[str, object]]:
    return [member for member in members if member["destination"] == destination]


def _offer_part(members: Sequence[Mapping[str, object]]) -> str:
    return _digest(
        {
            "members": [
                {key: value for key, value in member.items() if key != "proposal_id"}
                for member in members
            ],
            "part": "offer",
            "schema": DECISION_QUESTION_SCHEMA,
        }
    )


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _digest(value: object) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()
