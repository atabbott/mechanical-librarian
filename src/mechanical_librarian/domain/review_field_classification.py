"""One closed, owner-readable classification for a review field."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal, Mapping

from mechanical_librarian.domain.offer_without_asking import OfferRule

ReviewFieldState = Literal[
    "needs_attention",
    "manual_fallback",
    "automatic_recorded",
    "human_recorded",
    "unsupported",
    "owner_choosable",
]
ReviewNavigationRole = Literal["attention", "inspect"]
ReviewFieldCause = Literal[
    "unsupported",
    "automatic_safety_suspended",
    "external_field_failure",
    "external_connection_failure",
    "external_recovered",
]
# Why a field reads as it does, one value per branch below: the branch that
# chose the field's sentence. Library decides its rows from this code and only
# prints the sentence, so rewording a sentence changes no row (#1791). It is
# the input causes plus one value for each other branch, in one flat list so
# the wire enumeration is exactly what this function can return.
ReviewFieldClassificationCause = Literal[
    "unsupported",
    "automatic_safety_suspended",
    "external_field_failure",
    "external_connection_failure",
    "external_recovered",
    "human_decided",
    "automatic_abstained",
    "automatic_decided",
    "review_needed",
    "owner_choosable",
    "nothing_to_decide",
    "pinned",
    "pin_changed",
    "held_in_preview",
    "asked_again",
]
_CAUSE_GUIDANCE: dict[ReviewFieldCause, str] = {
    "unsupported": "Audiobookshelf cannot change this field.",
    "automatic_safety_suspended": (
        "Automatic is paused, so this field needs your choice."
    ),
    "external_field_failure": (
        "This field is waiting for the library to accept changes to it again."
    ),
    "external_connection_failure": (
        "This field is waiting for the library connection to recover."
    ),
    "external_recovered": (
        "The library connection recovered. You can review this field again."
    ),
}

# #1310's sentence for a value only one uncorroborated source proposes.
_SINGLE_SOURCE_REASON = (
    "Only one source suggests this, and nothing else confirms it, so it is not "
    "used and there is nothing to decide. You can still choose it."
)
# Said instead when every row behind that value was read from the book's own
# files: they count as one source, however many places state it (#1797).
_OWN_FILES_REASON = (
    "Only this book's own files suggest this, and nothing else confirms it, so "
    "it is not used and there is nothing to decide. You can still choose it."
)
# Why a field an offer rule names does not ask (#2252), one sentence each. A
# one-source subtitle that only restates the series is stored as
# `subtitle_single_source`; the work's page, which holds the case's report,
# says which.
OfferReason = OfferRule | Literal["subtitle_restates_series"]
OFFER_RULE_REASONS: Final[dict[OfferReason, str]] = {
    "isbn_editions": (
        "More than one edition's ISBN fits this book and the file does not "
        "pick one, so there is nothing to decide. You can still choose one."
    ),
    "asin_confirmed": (
        "A source confirms the current ASIN for this recording, so it is kept "
        "and there is nothing to decide. You can still choose another proposed "
        "ASIN."
    ),
    "date_year_kept": (
        "This work already has a publication date, so it is kept and there is "
        "nothing to decide. You can still choose a proposed date."
    ),
    "subtitle_repeats_title": (
        "This subtitle only repeats words already in the title, so it is not "
        "used and there is nothing to decide. You can still choose it."
    ),
    "subtitle_restates_series": (
        "This subtitle only repeats the series, so it is not used and there is "
        "nothing to decide. You can still choose it."
    ),
    "subtitle_single_source": _SINGLE_SOURCE_REASON,
    "single_source": _SINGLE_SOURCE_REASON,
}

# Why a decided field cannot be changed now: a write of it is in flight; a
# cover's write is checked, which closes it on this review by design, for the
# decision shown or for an earlier one; or the cover's comparison is not
# current or not ready (#2611).
ReviewFieldClosure = Literal["writing", "written", "earlier_written", "comparison"]
_COMPARISON_REASON = "You can change it once a cover comparison is ready."
_HUMAN_CLOSED_REASONS: Final[dict[ReviewFieldClosure, str]] = {
    "writing": "Your choice is being written and cannot be changed yet.",
    "written": "Your choice was written and checked. It cannot be changed here.",
    "earlier_written": "You decided this field.",
    "comparison": f"You decided this field. {_COMPARISON_REASON}",
}
_AUTOMATIC_CLOSED_REASONS: Final[dict[ReviewFieldClosure, str]] = {
    "writing": "Automatic\u2019s change is being written and cannot be changed yet.",
    "written": "Automatic\u2019s change was written and checked. It cannot be changed "
    "here.",
    "earlier_written": "Automatic decided this field.",
    "comparison": f"Automatic decided this field. {_COMPARISON_REASON}",
}


@dataclass(frozen=True, slots=True)
class ReviewFieldClassification:
    """The interaction state of one immutable review proposal.

    This is deliberately a projection rule, not new decision authority.  The
    case, durable decisions, safety state, and capability state remain the
    sources of truth; callers supply their already-validated facts.
    """

    state: ReviewFieldState
    reason: str
    cause: ReviewFieldClassificationCause
    needs_attention: bool
    editable: bool
    recorded: bool
    navigation_role: ReviewNavigationRole
    preservation_only: bool


def classify_review_field(
    *,
    attention_candidate: bool,
    automatic_outcome: str | None,
    has_human_decision: bool,
    suspended: bool,
    cause: ReviewFieldCause | None = None,
    current_value: object,
    proposed_values: tuple[object, ...],
    closed: ReviewFieldClosure | None = None,
    owner_choosable: bool = False,
    changeable: bool = True,
    owner_entry: bool = False,
    immaterial_alternatives: bool = False,
    kept_cover: bool = False,
    kept_by_fill_policy: bool = False,
    kept_by_tags_off: bool = False,
    single_source: bool = False,
    own_files_only: bool = False,
    offer_rule: OfferReason | None = None,
    pin: Literal["in_force", "changed"] | None = None,
    repeated_description: bool = False,
    held_in_preview: bool = False,
    asked_again: bool = False,
) -> ReviewFieldClassification:
    """Classify a field consistently for queue, detail, and navigation use.

    `owner_choosable` is an undecided choice that no shared reason queues: a
    recording's fill (#1249), a kept readable cover (#1310), or a field set to
    Ask me (#1707). It stays
    editable in its case but is never attention.
    Every other input decides first. `changeable` says whether any owner
    control could replace a recorded decision, and `owner_entry` whether the
    owner may type a value or choose genres; each changes only the reason
    (ADR-0085). `immaterial_alternatives` says an optional choice is optional
    because its alternatives only trim or extend the current value (#1253), so
    its one statement says why no review is needed (#1450). `kept_cover` says
    the optional choice is a cover kept as it is, so its statement speaks of
    covers rather than values (#1310). `kept_by_fill_policy` says it is
    optional because the owner's setting only fills empty fields and the
    current value passes the floor, `kept_by_tags_off` because the owner's
    tags setting is off, and `single_source` because only one uncorroborated
    source proposes a value (#1310); `own_files_only` says that source is the
    book's own files (#1797). `offer_rule` names the rule that offers
    the choice without asking, and says why in its own sentence (#2252).
    `pin` says the owner pinned the field:
    in force it is recorded and never attention, and changed it asks again
    unless the field is suspended (ADR-0085, Amendment 2).
    `repeated_description` says it is a description every source repeats,
    offered beside description advice (#1905).
    `held_in_preview` says that, in Preview, an earlier answer or a taken-back
    pin still holds the field; it changes only a field that would otherwise
    have nothing to decide while a source offers a different value.
    `asked_again` says the record holds the owner's earlier answer against
    Automatic and asks the field again over it (ADR-0108): it asks ahead of
    Automatic's abstention or decision, which the answer keeps off the field.
    """
    preservation_only = bool(proposed_values) and all(
        _canonical_value(value) == _canonical_value(current_value)
        for value in proposed_values
    )
    differing = bool(proposed_values) and not preservation_only
    pinned = _pinned_classification(pin, current_value, suspended, preservation_only)
    if pinned is not None:
        return pinned
    if has_human_decision:
        # A recorded decision stays revisable for exactly as long as the store
        # will supersede it. `record_human_decision` refuses only while an
        # earlier effect is in flight, so editability reports that same
        # boundary rather than a stricter projection-only rule.
        return ReviewFieldClassification(
            "human_recorded",
            (
                _HUMAN_CLOSED_REASONS[closed]
                if closed is not None
                else "You decided this field. You can change it here."
                if changeable
                else "You decided this field."
            ),
            "human_decided",
            False,
            closed is None,
            True,
            "inspect",
            preservation_only,
        )
    if cause == "unsupported":
        return ReviewFieldClassification(
            "unsupported",
            _CAUSE_GUIDANCE[cause],
            "unsupported",
            False,
            False,
            False,
            "inspect",
            preservation_only,
        )
    if asked_again and not suspended:
        # The server's sentence is the review one; the page says why from
        # the field's `asked_again` document.
        return ReviewFieldClassification(
            "needs_attention",
            "This field needs your choice.",
            "asked_again",
            True,
            True,
            False,
            "attention",
            preservation_only,
        )
    automatic = _automatic_classification(
        automatic_outcome, closed, changeable, preservation_only
    )
    if automatic is not None:
        return automatic
    if cause == "automatic_safety_suspended":
        return ReviewFieldClassification(
            "needs_attention",
            _CAUSE_GUIDANCE[cause],
            "automatic_safety_suspended",
            True,
            True,
            False,
            "attention",
            preservation_only,
        )
    if suspended:
        effective = cause or "automatic_safety_suspended"
        return ReviewFieldClassification(
            "unsupported",
            _CAUSE_GUIDANCE[effective],
            effective,
            False,
            False,
            False,
            "inspect",
            preservation_only,
        )
    if attention_candidate:
        return ReviewFieldClassification(
            "needs_attention",
            "This field needs your choice.",
            "review_needed",
            True,
            True,
            False,
            "attention",
            preservation_only,
        )
    if owner_choosable:
        return ReviewFieldClassification(
            "owner_choosable",
            (
                "Every source repeats your current description, so there is nothing "
                "to decide. You can still keep it or choose the adviser's text."
                if repeated_description
                else "The proposed values only shorten or extend the current one, so "
                "there is nothing to decide. You can still keep the current value "
                "or choose a proposed one."
                if immaterial_alternatives
                else "Your current cover is kept, so there is nothing to decide. You "
                "can still choose another cover."
                if kept_cover
                else "Your setting only fills empty fields, so the current value is "
                "kept and there is nothing to decide. You can still choose a proposed "
                "one."
                if kept_by_fill_policy
                else "Tags are off in your settings, so your tags are left as they are "
                "and there is nothing to decide. You can still choose proposed tags."
                if kept_by_tags_off
                else _OWN_FILES_REASON
                if own_files_only
                and (
                    single_source
                    or offer_rule in {"single_source", "subtitle_single_source"}
                )
                else _SINGLE_SOURCE_REASON
                if single_source
                else OFFER_RULE_REASONS[offer_rule]
                if offer_rule is not None
                else "Nothing to decide. You can still keep the current value or "
                "choose a proposed one."
            ),
            "owner_choosable",
            False,
            True,
            False,
            "inspect",
            preservation_only,
        )
    return _unchanged_classification(
        held_in_preview=held_in_preview,
        owner_entry=owner_entry,
        differing=differing,
        preservation_only=preservation_only,
    )


def _automatic_classification(
    automatic_outcome: str | None,
    closed: ReviewFieldClosure | None,
    changeable: bool,
    preservation_only: bool,
) -> ReviewFieldClassification | None:
    """Automatic's abstention or decision on the field, or None without one.

    Kept apart so `classify_review_field` stays under the code-size guide.
    """
    if automatic_outcome == "abstention":
        return ReviewFieldClassification(
            "manual_fallback",
            "This field needs your choice.",
            "automatic_abstained",
            True,
            True,
            False,
            "attention",
            preservation_only,
        )
    if automatic_outcome is not None:
        return ReviewFieldClassification(
            "automatic_recorded",
            (
                _AUTOMATIC_CLOSED_REASONS[closed]
                if closed is not None
                else "Automatic decided this field. You can change it here."
                if changeable
                else "Automatic decided this field."
            ),
            "automatic_decided",
            False,
            closed is None,
            True,
            "inspect",
            preservation_only,
        )
    return None


def _unchanged_classification(
    *,
    held_in_preview: bool,
    owner_entry: bool,
    differing: bool,
    preservation_only: bool,
) -> ReviewFieldClassification:
    """A field no other input decides: held in Preview, or nothing to decide.

    Kept apart so `classify_review_field` stays under the code-size guide. A
    held field needs a value a source offered, and "No source offered" is said
    only where none did.
    """
    if held_in_preview and differing:
        return ReviewFieldClassification(
            "unsupported",
            "Your earlier choice still holds this field, so turning on "
            "Automatic leaves it as it is.",
            "held_in_preview",
            False,
            False,
            False,
            "inspect",
            preservation_only,
        )
    return ReviewFieldClassification(
        "unsupported",
        "No source offered a different value. You can enter your own."
        if owner_entry and not differing
        else "Nothing to decide for this field.",
        "nothing_to_decide",
        False,
        False,
        False,
        "inspect",
        preservation_only,
    )


def _pinned_classification(
    pin: Literal["in_force", "changed"] | None,
    current_value: object,
    suspended: bool,
    preservation_only: bool,
) -> ReviewFieldClassification | None:
    """A pinned field's classification, ahead of every other input.

    Kept apart so `classify_review_field` stays under the code-size guide; a
    changed pin on a suspended field falls through (ADR-0085, Amendment 2).
    """
    if pin == "in_force":
        # `False` is a value, for the explicit field.
        pinned_empty = current_value is None or (
            type(current_value) in (str, list, tuple) and len(current_value) == 0  # type: ignore[arg-type]  # reason: the exact type check above admits only sized values.
        )
        return ReviewFieldClassification(
            "human_recorded",
            (
                "You pinned this field empty. Mechanical Librarian will not ask "
                "about it or fill it unless it changes in Audiobookshelf."
                if pinned_empty
                else "You pinned this value. Mechanical Librarian will not ask "
                "about it or change it unless it changes in Audiobookshelf."
            ),
            "pinned",
            False,
            True,
            True,
            "inspect",
            preservation_only,
        )
    if pin == "changed" and not suspended:
        return ReviewFieldClassification(
            "needs_attention",
            "Audiobookshelf shows a different value from the one you pinned.",
            "pin_changed",
            True,
            True,
            False,
            "attention",
            preservation_only,
        )
    return None


def _canonical_value(value: object) -> object:
    """Compare the domain value, not the API proposal wrapper."""
    if isinstance(value, Mapping) and set(value) == {"kind", "value"}:
        return value["value"]
    return value


__all__ = [
    "OFFER_RULE_REASONS",
    "OfferReason",
    "ReviewFieldClassification",
    "ReviewFieldClassificationCause",
    "ReviewFieldState",
    "ReviewNavigationRole",
    "ReviewFieldCause",
    "classify_review_field",
]
