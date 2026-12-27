"""A choice no offered value answers stays the owner's without asking (#2252).

Each rule names a field shape where every value offered is one the rules
would never write, or one that only restates what the library has, so asking
the owner helps no one. The field keeps its offers on the work's page and
leaves Attention. The persisted field facts read this function through the
deterministic SQL function `ml_offer_rule`, and every other surface reads
those facts, so no surface decides the shape twice. #1310's single source is
the last rule: its value is not used, and Automatic's abstention over it does
not ask either.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final, Literal, get_args

from mechanical_librarian.domain.proposal_set import (
    _bibliographic_tokens,
    _contains_exact_component,
)

OfferRule = Literal[
    "isbn_editions",
    "asin_confirmed",
    "date_year_kept",
    "subtitle_repeats_title",
    "subtitle_single_source",
    "single_source",
]
OFFER_RULES: Final[tuple[OfferRule, ...]] = get_args(OfferRule)
# The reasons Automatic abstains for that each rule answers. Automatic
# abstaining on a rule's field for any other reason, such as a link it cannot
# qualify or a value in another language, voids the rule, and the field asks
# as it did before.
OFFER_RULE_ABSTENTIONS: Final[dict[OfferRule, tuple[str, ...]]] = {
    "isbn_editions": ("manifestation_verification_required",),
    "asin_confirmed": (),
    "date_year_kept": (),
    "subtitle_repeats_title": (
        "ambiguous_evidence",
        "subtitle_local_corroboration_required",
    ),
    "subtitle_single_source": ("subtitle_local_corroboration_required",),
    "single_source": ("insufficient_support",),
}


def offer_rule(
    result: Mapping[str, object],
    alternatives: Sequence[Mapping[str, object]],
    *,
    media_kind: str,
    asking: bool,
    split_asking: bool,
    current_title: object,
) -> OfferRule | None:
    """The rule that offers one proposal result without asking, or None.

    `alternatives` are the ones the case offers (its level offer's, else the
    result's). `asking` says the field's policy is Ask me: the owner asked to
    be asked, so no rule but the ASIN's applies, because ASIN is Ask me by
    default. #1310's single source reads as before on every posture: an Ask
    me that names its field asks through the policy. `split_asking` says Title
    and subtitle is Ask me and a source pairs a new subtitle with a new title:
    a subtitle that repeats words of the current title is then the other half
    of its split, and asks beside it (#2766). An empty subtitle one
    source offers that only restates the series is `subtitle_single_source`
    too: the work's page says which (`subtitle_restates_series`), because the
    case's series names need its whole report and the facts read none.

    An empty target is one every alternative fills, a populated one none
    does, as the evaluator assesses them.
    """
    destination = result["destination"]
    outcome = result["outcome"]
    reasons = result["reasons"]
    material = [
        alternative
        for alternative in alternatives
        if alternative["assessment"] != "preserves_target"
    ]
    filling = [
        alternative
        for alternative in alternatives
        if alternative["assessment"] == "fills_empty"
    ]
    empty = bool(alternatives) and len(filling) == len(alternatives)
    # The current ASIN a source confirms for this recording; another
    # marketplace's or edition's is not a better answer (ADR-0061).
    if (
        destination == "asin"
        and media_kind == "audiobook"
        and outcome == "unresolved_choice"
        and reasons == ["competing_evidence"]
        and len(alternatives) >= 2
        and any(
            alternative["assessment"] == "preserves_target"
            and any(
                _text(reference).startswith("provider_")
                for reference in _list(alternative["evidence_references"])
            )
            for alternative in alternatives
        )
    ):
        return "asin_confirmed"
    if not asking:
        # Several editions fit and nothing in the file picks one. A file that
        # states exactly one of them is #2253's, and still asks.
        if (
            destination == "isbn"
            and media_kind == "ebook"
            and empty
            and outcome == "unresolved_choice"
            and reasons == ["manifestation_verification_required"]
            and len(material) >= 2
            and sum(_local(alternative) for alternative in material) != 1
        ):
            return "isbn_editions"
        # A recording's populated year stays: the owner has no preference
        # between the recording's year and the book's first publication.
        if (
            destination == "publishedDate"
            and media_kind == "audiobook"
            and outcome == "unresolved_choice"
            and bool(alternatives)
            and not filling
        ):
            return "date_year_kept"
        subtitle = _subtitle_rule(
            destination,
            outcome,
            reasons,
            material if empty else [],
            current_title,
        )
        if subtitle is not None:
            split = split_asking and subtitle == "subtitle_repeats_title"
            return None if split else subtitle
    if (
        outcome == "unresolved_choice"
        and reasons == ["insufficient_independent_corroboration"]
        and len(material) == 1
        and len(_list(material[0]["correlations"])) < 2
    ):
        return "single_source"
    return None


def _subtitle_rule(
    destination: object,
    outcome: object,
    reasons: object,
    material: list[Mapping[str, object]],
    current_title: object,
) -> OfferRule | None:
    """An empty subtitle one uncorroborated source offers, with nothing in the
    file to attest it. One that repeats the title is read by the tokens the
    combination veto reads (`_duplicates_bibliographic_component`), so the
    rule and the veto cannot disagree. Kept apart so `offer_rule` reads one
    rule per branch."""
    if (
        destination != "subtitle"
        or len(material) != 1
        or len(_list(material[0]["correlations"])) >= 2
        or _local(material[0])
    ):
        return None
    value = material[0]["value"]
    text = value.get("value") if isinstance(value, Mapping) else None
    title_tokens = (
        _bibliographic_tokens(current_title) if type(current_title) is str else ()
    )
    repeats = (
        type(text) is str
        and bool(title_tokens)
        and _contains_exact_component(title_tokens, _bibliographic_tokens(text))
    )
    if outcome == "unresolved_choice" and reasons == [
        "no_safe_bibliographic_combination"
    ]:
        return "subtitle_repeats_title" if repeats else None
    if outcome != "propose_change" or reasons != ["unique_typed_candidate"]:
        return None
    return "subtitle_repeats_title" if repeats else "subtitle_single_source"


def _local(alternative: Mapping[str, object]) -> bool:
    return any(
        _text(reference).startswith("local_")
        for reference in _list(alternative["evidence_references"])
    )


def _list(value: object) -> list[object]:
    if type(value) is not list:
        raise ValueError("offer rule input is invalid")
    return value


def _text(value: object) -> str:
    if type(value) is not str:
        raise ValueError("offer rule input is invalid")
    return value


__all__ = ["OFFER_RULES", "OfferRule", "offer_rule"]
