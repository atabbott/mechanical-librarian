"""Immutable, exact-version human decisions for ordinary review fields."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, replace
from typing import Final, Iterable, Literal, Mapping, Self, cast

from mechanical_librarian.domain.decision_question import (
    DecisionQuestion,
    OfferShapeError,
    decision_question,
    offer_members,
    target_part,
)
from mechanical_librarian.domain.evidence_bounds import (
    EvidenceValueError,
    validate_projection_text,
    without_spelling_marks,
)
from mechanical_librarian.domain.field_effect import (
    CLEARABLE_DESTINATIONS,
    EMPTY_DECISION_KIND,
    SERIES_DESTINATION,
    FieldEffectError,
    field_value_version,
    project_decision_value,
    series_landed,
)
from mechanical_librarian.domain.field_value_comparison import (
    audiobookshelf_author_order,
)
from mechanical_librarian.domain.genre_list import (
    MOST_HELD_GENRES,
    GenreAnswer,
    GenreAnswerSkipped,
    apply_genre_answer,
)
from mechanical_librarian.domain.letter_case import (
    cased,
    roman_numeral,
    single_case,
)
from mechanical_librarian.domain.metadata_report import MAX_SERIES
from mechanical_librarian.domain.review_case import (
    ReviewCase,
    ReviewCaseValueError,
    compose_offer,
    proposal_media_kind,
    review_proposals,
)
from mechanical_librarian.domain.validation import (
    FieldCheck,
    boolean,
    closed_document,
    list_of,
    literal,
    matching,
    non_negative_integer,
    one_of,
    optional,
    owner_text_value,
    text,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

COVER_SELECTION_AUTHORITY_SCHEMA: Final = "cover-selection-authority-v3"
# An automatic cover choice keeps the first selection version.
AUTOMATIC_COVER_SELECTION_AUTHORITY_SCHEMA: Final = "cover-selection-authority-v1"

HUMAN_DECISION_SCHEMA: Final = "human-decision-v9"
HumanDecisionEventSchemaVersion = Literal["human-decision-event-v2"]
HUMAN_DECISION_EVENT_SCHEMA: Final[HumanDecisionEventSchemaVersion] = (
    "human-decision-event-v2"
)
# The audit event's kinds: an owner request's decision, and an answer the
# question check carried to a later case or episode (ADR-0108).
HUMAN_DECISION_EVENT_KINDS: Final = (
    "human_decision_recorded",
    "human_decision_carried",
)

_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{16,128}$")
# ``reject`` is readable history only; owner_entered and withdraw are F59's
# owner commands (ADR-0085); pin and unpin are standing owner instructions
# (ADR-0085, Amendment 2). Exactly the value-bearing outcomes carry a selected
# value.
_OUTCOMES = {
    "accept",
    "keep_current",
    "reject",
    "owner_entered",
    "withdraw",
    "pin",
    "unpin",
}
VALUE_OUTCOMES = frozenset({"accept", "owner_entered"})
# What each answer about a cover did, as its event and its Activity row say it.
OWNER_COVER_EVENT_KINDS: Final = {
    "accept": "selected",
    "keep_current": "kept_incumbent",
    "reject": "no_action",
}
# The owner may type a value only for these, and choose a genre subset; every
# other destination keeps the proposal-only choices (ADR-0085).
OWNER_TEXT_DESTINATIONS = ("title", "subtitle", "publisher")
OWNER_SUBSET_DESTINATION = "genres"
# Authors on both media and narrators on audiobooks take a list of names, one
# per line, in the owner's order (ADR-0105).
OWNER_NAMES_DESTINATIONS = ("authors", "narrators")
OWNER_ENTRY_DESTINATIONS = (
    *OWNER_TEXT_DESTINATIONS,
    OWNER_SUBSET_DESTINATION,
    *OWNER_NAMES_DESTINATIONS,
    # A list of series, each a name and an optional number (#2110).
    SERIES_DESTINATION,
)
OWNER_TEXT_MAXIMUM = 512
OWNER_SUBSET_MAXIMUM = MOST_HELD_GENRES
OWNER_NAMES_MAXIMUM = 32
# A book with more series than the report reads is oversized, so no more are
# entered; a number is as long as a write carries, in UTF-8.
OWNER_SERIES_MAXIMUM = MAX_SERIES
OWNER_SERIES_NUMBER_BYTES = 128
# These refuse an empty owner value as required: identity admission and
# provider searches read title and authors (ADR-0105), and a series list is
# entered but not cleared (#2110).
OWNER_REQUIRED_DESTINATIONS = frozenset({"title", "authors", SERIES_DESTINATION})
# An owner's clear: the one closed empty envelope, only on `owner_entered`.
EMPTY_VALUE: Final[Mapping[str, object]] = {"kind": EMPTY_DECISION_KIND, "value": None}
OWNER_SUBSET_OPTIONS_MAXIMUM = 160
# A cover and a description each have their own decision lineage; neither can
# be withdrawn here.
UNREVERSIBLE_DESTINATIONS = frozenset({"cover", "description"})
# What a recorded decision may go on to do. Every decision formed since F47
# carries `apply` on both media; `recorded_only` survives only as the F45
# history of decisions taken before audiobook writes existed (#968).
# `settled` is a carried copy of a written answer or a refusal: it settles the
# field and plans nothing, on both media, and only a carried row has it
# (ADR-0108, ADR-0071).
APPLICATIONS = ("apply", "recorded_only", "settled")
RECORDED_ONLY_REASON = (
    "recorded, not applied — decided before audiobook writes were available"
)
HumanDecisionAction = Literal["accept", "keep_current"]
# Why a decision row exists when the owner did not make it: absent for every
# owner choice; `matching_changed` for the reconciliation's valueless row that
# asks a field again after Book matching changed its offer (#1355, S10).
DECISION_CAUSES = frozenset({"matching_changed"})
# What the question check carries: an answer with a value or a refusal, never
# a withdrawal, a pin or an unpin (ADR-0108).
CARRIED_OUTCOMES = frozenset({"accept", "keep_current", "reject", "owner_entered"})
# Why a choice's offer no longer stands (#1355): the case still waits for its
# Book matching check, or the field's offer is not the one the choice saw.
OFFER_CHANGED_REASONS = frozenset({"unreconciled_case", "digest_mismatch"})
# A cover choice binds its consideration, not this digest (AC16).
_UNBOUND_OFFER_DESTINATIONS = frozenset({"cover"})
_DIGEST = re.compile(r"[0-9a-f]{64}")
_WORK_IDENTITY_LEVELS = frozenset(level.value for level in WorkIdentityLevel)


OFFER_DIGEST_SCHEMA = "offered-alternatives-v1"


def offer_digest(
    offer: tuple[Mapping[str, object], ...] | list[Mapping[str, object]],
    destination: str,
) -> str:
    """The SHA-256 of one field's current offer as the case shows it (#1355).

    ``offer`` is a case's ``current_offer``. Each offered alternative counts by
    its value, its field's proposal id and its lineage rule, so a level
    alternative's digest names ``work_identity:<level>`` and a live one names
    no rule. The title, subtitle and series group has one digest over all its
    members. A field offering nothing still has a digest: the empty offer's.
    """
    try:
        data = offer_members(offer, destination)
    except OfferShapeError as error:
        raise HumanDecisionError("invalid") from error
    if data is None:
        raise HumanDecisionError("invalid")
    return hashlib.sha256(
        _canonical({"members": data, "schema": OFFER_DIGEST_SCHEMA}).encode("utf-8")
    ).hexdigest()


def manual_cover_eligible(candidate: Mapping[str, object]) -> bool:
    """Owner choice may accept uncertainty, never positive identity contradiction.

    Callers first validate the complete retained consideration and currentness;
    this predicate neither validates a document nor grants automatic authority.
    A retained original has no identity to contradict: it is eligible while
    its projection still offers it, which requires its binding to be live
    (#1363, D2). A title-and-author match at a chosen Book matching level is
    eligible as any unconfirmed cover is: it carries no creator disagreement
    once the initials fold resolves one (#1355).
    """
    if candidate.get("candidate_kind") == "retained":
        return (
            candidate.get("incumbent") is False and candidate.get("selectable") is True
        )
    identity = candidate.get("identity")
    return (
        candidate.get("incumbent") is False
        and type(identity) is dict
        and identity.get("outcome")
        in {
            "verified_manifestation_match",
            "verified_work_match",
            "title_creator_work_match",
            "plausible_match",
            "unknown",
        }
        and not identity_contradicts(identity)
    )


def identity_contradicts(identity: Mapping[str, object]) -> bool:
    """Whether a cover's identity row positively names another work.

    A ``conflict`` outcome, or a retained creator or contributor disagreement.
    ``work_identity_level_refused`` is not one: it is also written when no
    level was met without any contradiction (ADR-0094). Owner choice refuses
    such a candidate, and the measured stage holds such a current cover.
    """
    reasons = identity.get("reasons", ())
    return identity.get("outcome") == "conflict" or (
        isinstance(reasons, (list, tuple))
        and "retained_creator_or_contributor_disagreement" in reasons
    )


def owner_cover_selection_kind(
    outcome: str, candidate: Mapping[str, object] | None
) -> tuple[str | None, str | None]:
    """A cover-selection authority choice's candidate kind and retained plan.

    Only an accept names a kind: ``retained`` with its switch's plan for the
    original an automatic switch replaced, else ``candidate``. Keep and reject
    name none (#1363, D3).
    """
    if outcome != "accept" or candidate is None:
        return None, None
    if candidate.get("candidate_kind") == "retained":
        return "retained", cast(str, candidate["plan_id"])
    return "candidate", None


def keeps_unread_cover(consideration: Mapping[str, object]) -> bool:
    """Whether a keep may name no candidate over this cover comparison.

    When Mechanical Librarian could not read the current cover (a transient
    read, a 404 or bytes the decoder refused), the comparison holds no current
    candidate and its incumbent reads ``unavailable``. The owner's keep then
    names the stated cover by its comparison and target alone, so it protects
    that cover like any keep (#1865).
    """
    incumbent = consideration.get("incumbent")
    return type(incumbent) is dict and incumbent.get("state") == "unavailable"


def validate_cover_confirmation(value: object) -> dict[str, object]:
    """Read the closed explicit owner confirmation without coercion."""
    if not _COVER_CONFIRMATION(value):
        raise HumanDecisionError("invalid_choice")
    return cast("dict[str, object]", value)


def admitted_applications(media_kind: str) -> frozenset[str]:
    """Say which applications a retained decision on this case may carry.

    One derivation, used wherever a retained document is validated. A
    `recorded_only` document is F45 history that only an audiobook case can
    carry, so the same document is stale against an ebook case; new commands
    are narrower still and must say `apply` (#968).
    """
    return (
        frozenset({"apply", "recorded_only"})
        if media_kind == "audiobook"
        else frozenset({"apply"})
    )


class HumanDecisionError(ValueError):
    """A fixed, value-free decision validation or state failure.

    Only ``offer_changed`` carries a closed ``reason`` (#1355).
    """

    def __init__(self, code: str, reason: str | None = None) -> None:
        if (code == "offer_changed") != (reason in OFFER_CHANGED_REASONS):
            raise ValueError("offer change reason is invalid")
        self.code = code
        self.reason = reason
        super().__init__(code)


def decision_actions(proposal: Mapping[str, object]) -> tuple[HumanDecisionAction, ...]:
    """Return exactly the new owner choices the immutable proposal admits."""
    result = proposal.get("result")
    if not _actionable(proposal) or type(result) is not dict:
        return ()
    alternatives = result.get("alternatives")
    if type(alternatives) is not list:
        return ()
    eligible = [
        alternative
        for alternative in alternatives
        if type(alternative) is dict
        and alternative.get("assessment") != "preserves_target"
    ]
    # ``reject`` remains readable historical state. A retain-current choice is
    # meaningful only beside an eligible alternative.
    return ("keep_current", "accept") if eligible else ()


def offers_choice(offer: Iterable[Mapping[str, object]], destination: str) -> bool:
    """Whether ``offer`` gives the owner a choice on the field."""
    return any(
        proposal.get("destination") == destination and bool(decision_actions(proposal))
        for proposal in offer
    )


def preserved_description(proposal: Mapping[str, object]) -> bool:
    """Whether every source this description proposal offers repeats its text.

    Such a field offers no choice of its own. Beside description advice the
    owner may still keep the current text, so ``keep_current`` stays valid on
    it whatever the advice later does (#1905).
    """
    result = proposal.get("result")
    alternatives = result.get("alternatives") if type(result) is dict else None
    return (
        proposal.get("destination") == "description"
        and type(alternatives) is list
        and bool(alternatives)
        and all(
            type(alternative) is dict
            and alternative.get("assessment") == "preserves_target"
            for alternative in alternatives
        )
    )


def validate_decision_action(
    proposal: Mapping[str, object],
    outcome: str,
    selected_value: dict[str, object] | None,
) -> None:
    """Apply the selection half of the human-decision contract."""
    # A pin stands on any field but the cover, actionable or not; what depends
    # on the case's value is checked where the case is held.
    if outcome in {"pin", "unpin"}:
        if proposal.get("destination") == "cover":
            raise HumanDecisionError("unsupported")
        if selected_value is not None:
            raise HumanDecisionError("invalid_selection")
        return
    if outcome in {"owner_entered", "withdraw"}:
        _validate_owner_command(proposal, outcome, selected_value)
        return
    # Historical ``reject`` facts remain constructible and valid.  It is not
    # returned by ``decision_actions``, so no current projection can offer it.
    if outcome == "reject":
        if not _actionable(proposal):
            raise HumanDecisionError("unsupported")
        if selected_value is not None:
            raise HumanDecisionError("invalid_selection")
        return
    if outcome not in decision_actions(proposal) and not (
        outcome == "keep_current" and preserved_description(proposal)
    ):
        raise HumanDecisionError("unsupported")
    if outcome == "accept":
        result = proposal["result"]
        assert type(result) is dict
        alternatives = result["alternatives"]
        assert type(alternatives) is list
        if type(selected_value) is not dict or selected_value not in [
            alternative.get("value")
            for alternative in alternatives
            if type(alternative) is dict
            and alternative.get("assessment") != "preserves_target"
        ]:
            raise HumanDecisionError("invalid_selection")
    elif selected_value is not None:
        raise HumanDecisionError("invalid_selection")


def _validate_retained_decision_action(
    proposal: Mapping[str, object],
    outcome: str,
    selected_value: dict[str, object] | None,
) -> None:
    """Validate an immutable historical decision without reopening its command envelope."""
    if outcome != "accept":
        # Retained non-accept facts retain the established command validator's
        # exact rejection identity.  Only historical accepts need the broader
        # all-alternative membership check below.
        validate_decision_action(proposal, outcome, selected_value)
        return
    if outcome == "accept":
        result = proposal.get("result")
        alternatives = result.get("alternatives") if type(result) is dict else None
        if (
            type(selected_value) is not dict
            or type(alternatives) is not list
            or selected_value
            not in [
                alternative.get("value")
                for alternative in alternatives
                if type(alternative) is dict
            ]
        ):
            raise HumanDecisionError("invalid_selection")


def _actionable(proposal: Mapping[str, object]) -> bool:
    result = proposal.get("result")
    return type(result) is dict and (
        result.get("outcome")
        in {"propose_change", "acceptable_choice", "unresolved_choice"}
        or proposal.get("manual_required") is True
    )


def owner_text(value: object) -> bool:
    """Owner-typed text: canonical, bounded, and safe to project (ADR-0085)."""
    if not owner_text_value(value):
        return False
    try:
        validate_projection_text(value, "owner value", OWNER_TEXT_MAXIMUM)
    except EvidenceValueError:
        return False
    return True


def _canonical_text(value: str) -> str:
    """The one spelling owner text has: composed, with single inner spaces."""
    return " ".join(unicodedata.normalize("NFC", value).split())


def owner_name(value: object) -> bool:
    """One name of the list an owner enters: owner text, or a name that is
    owner text but for its invisible spelling marks (ADR-0018).

    The owner types no mark. The form opens with the field's names, though, so
    a name the library or a source spells with one comes back as spelled;
    `validate_owner_value` admits it only where the field lists that name.
    """
    if type(value) is not str:
        return False
    plain = without_spelling_marks(value)
    if plain == value:
        return owner_text(value)
    if value != _canonical_text(value):
        return False
    try:
        validate_projection_text(value, "owner value", OWNER_TEXT_MAXIMUM)
    except EvidenceValueError:
        return False
    return owner_text(_canonical_text(plain))


def owner_names(value: object) -> bool:
    """A whole list of names an owner may enter, each name once: names that
    differ only by case, composition or an invisible mark are one (#1523)."""
    return (
        list_of(owner_name, OWNER_NAMES_MAXIMUM)(value)
        and bool(value)
        and len({_name_key(item) for item in cast("list[str]", value)})
        == len(cast("list[str]", value))
    )


def _series_text(value: object) -> bool:
    """A series name or number as a field may list it: bounded, printable text.

    Text the owner typed meets the owner-text rules too, which
    `validate_owner_value` checks for whatever the field does not list.
    """
    try:
        validate_projection_text(value, "owner value", OWNER_TEXT_MAXIMUM)
    except EvidenceValueError:
        return False
    return True


def owner_series(value: object) -> bool:
    """A whole list of series an owner may enter, each series once.

    Names that differ only by case, composition or an invisible mark are one
    series, as Audiobookshelf holds them. "Mistborn" and "The Mistborn Trilogy"
    are two: a book can be in a trilogy and in the series around it (#2110).
    """
    if (
        not list_of(
            closed_document(name=_series_text, sequence=optional(_series_text)),
            OWNER_SERIES_MAXIMUM,
        )(value)
        or not value
    ):
        return False
    entries = cast("list[dict[str, str | None]]", value)
    return len({_name_key(str(entry["name"])) for entry in entries}) == len(
        entries
    ) and all(
        len((entry["sequence"] or "").encode()) <= OWNER_SERIES_NUMBER_BYTES
        for entry in entries
    )


def _series_entries(value: object) -> list[dict[str, str | None]]:
    """A field value's series, or none where it holds no series list."""
    return [
        cast("dict[str, str | None]", item)
        for item in (value if type(value) is list else ())
        if type(item) is dict and type(item.get("name")) is str
    ]


def offered_series(
    proposal: Mapping[str, object], current: object
) -> tuple[dict[str, str | None], ...]:
    """Each series an eligible source gives that the field does not list so,
    once each and in the sources' order (#2110)."""
    result = proposal.get("result")
    alternatives = result.get("alternatives") if type(result) is dict else None
    listed = _series_entries(current)
    offered: list[dict[str, str | None]] = []
    for alternative in alternatives if type(alternatives) is list else ():
        value = alternative.get("value") if type(alternative) is dict else None
        if (
            type(value) is not dict
            or alternative.get("assessment") == "preserves_target"
        ):
            continue
        for entry in _series_entries(value.get("value")):
            item = {"name": entry["name"], "sequence": entry.get("sequence")}
            if item not in listed and item not in offered:
                offered.append(item)
    return tuple(offered)


def series_enterable(
    value: object, proposal: Mapping[str, object], current: object, previous: object
) -> bool:
    """Whether an owner may enter these series here: each name and number is
    owner text, or stands as the field, a source or the previous value lists
    it, such as a name with an invisible spelling mark (#2110)."""
    listed = [
        *_series_entries(current),
        *offered_series(proposal, current),
        *_series_entries(previous),
    ]
    names = {entry["name"] for entry in listed}
    numbers = {entry.get("sequence") for entry in listed}
    return owner_series(value) and all(
        (entry["name"] in names or owner_text(entry["name"]))
        and (
            entry["sequence"] is None
            or entry["sequence"] in numbers
            or owner_text(entry["sequence"])
        )
        for entry in _series_entries(value)
    )


def series_writable(current: object) -> bool:
    """Whether a write can carry the field's own series, which its plan states
    as the value it replaces: a very long number is past that."""
    try:
        field_value_version(SERIES_DESTINATION, current)
    except FieldEffectError:
        return False
    return True


def _validate_owner_series(
    value: list[dict[str, str | None]],
    proposal: Mapping[str, object],
    current: object,
    previous: object,
) -> None:
    """The case half for series: listed text, and the order the write leaves.

    Audiobookshelf keeps the series a book already has first, in its own order
    and capitals, and adds new ones after them. It knows a series by its name in
    small letters. A list in any other form would be read back differently from
    what was recorded, so it is refused here rather than rewritten (#2110).
    """
    if not series_writable(current):
        raise HumanDecisionError("unsupported")
    if not series_enterable(value, proposal, current, previous):
        raise HumanDecisionError("owner_value_invalid")
    held = [str(entry["name"]) for entry in _series_entries(current)]
    held_keys = {name.lower() for name in held}
    kept: list[int] = []
    for position, entry in enumerate(value):
        name = str(entry["name"])
        if name.lower() not in held_keys:
            continue
        if name not in held or len(kept) != position:
            raise HumanDecisionError("owner_value_invalid")
        kept.append(held.index(name))
    if kept != sorted(kept):
        raise HumanDecisionError("owner_value_invalid")


def policy_ignored_proposal(proposal: Mapping[str, object]) -> bool:
    """Whether the field's proposal is withheld only because its policy
    setting is Ignore: it offers nothing, yet a choice the owner made before
    is still written (#2721)."""
    result = proposal.get("result")
    return (
        type(result) is dict
        and result.get("outcome") == "ineligible"
        and result.get("reasons") == ["policy_ignored"]
    )


def owner_value_admitted(proposal: Mapping[str, object]) -> bool:
    """Whether this field takes an owner-entered value, subset or names at all."""
    result = proposal.get("result")
    return (
        proposal.get("destination") in OWNER_ENTRY_DESTINATIONS
        and type(result) is dict
        and result.get("outcome") != "ineligible"
    )


def owner_entry_admitted(proposal: Mapping[str, object], media_kind: str) -> bool:
    """Whether owner entry reaches this field on a case of this medium.

    Narrators are entered on audiobooks only (ADR-0105).
    """
    return owner_value_admitted(proposal) and (
        proposal.get("destination") != "narrators" or media_kind == "audiobook"
    )


def empty_owner_value(selected_value: object) -> bool:
    """Whether a submitted owner value empties its field, in any spelling.

    Only the closed empty envelope is a clear; an empty text or list is the
    same intent, which a field that cannot be emptied refuses as required and
    any other field refuses as invalid, never rewritten (ADR-0105).
    """
    return type(selected_value) is dict and (
        selected_value.get("kind") == EMPTY_DECISION_KIND
        or selected_value.get("value") in ("", [])
    )


def list_union(
    proposal: Mapping[str, object], current: object, previous: object = None
) -> tuple[tuple[str, bool, bool, bool], ...]:
    """A list field's union in its one order: current, each proposal's, previous.

    Each option says whether it is current, whether an eligible proposal holds
    it, and whether it is offered only because the field held it before its
    latest verified write. Values are compared exactly, never by their display
    text.
    """
    current_items, previous_items = (
        [item for item in value if type(item) is str] if type(value) is list else []
        for value in (current, previous)
    )
    result = proposal.get("result")
    alternatives = result.get("alternatives") if type(result) is dict else None
    proposed: list[str] = []
    for alternative in alternatives if type(alternatives) is list else ():
        value = alternative.get("value") if type(alternative) is dict else None
        if (
            type(alternative) is dict
            and alternative.get("assessment") != "preserves_target"
            and type(value) is dict
            and type(value.get("value")) is list
        ):
            proposed.extend(item for item in value["value"] if type(item) is str)
    listed = {*current_items, *proposed}
    union = list(dict.fromkeys([*current_items, *proposed, *previous_items]))
    held = set(proposed)
    return tuple(
        (item, item in current_items, item in held, item not in listed)
        for item in union
    )


def genre_subset_available(
    proposal: Mapping[str, object], current: object, previous: object = None
) -> bool:
    options = list_union(proposal, current, previous)
    # A single current genre is offered too, so it can be cleared (ADR-0105).
    return (
        owner_value_admitted(proposal)
        and proposal.get("destination") == OWNER_SUBSET_DESTINATION
        and 1 <= len(options) <= OWNER_SUBSET_OPTIONS_MAXIMUM
    )


def _name_key(name: str) -> str:
    """The form two names compare in: composed, case-folded and without the
    spelling marks nobody sees (ADR-0018)."""
    plain = _canonical_text(without_spelling_marks(name))
    return unicodedata.normalize("NFC", plain.casefold())


def _validate_owner_command(
    proposal: Mapping[str, object],
    outcome: str,
    selected_value: dict[str, object] | None,
) -> None:
    """The shape half of an owner-entered or withdraw command.

    What depends on the case's current value is checked where that value is
    held: `validate_owner_value` and the store.
    """
    destination = proposal.get("destination")
    if type(destination) is not str:
        raise HumanDecisionError("unsupported")
    if outcome == "withdraw":
        if destination in UNREVERSIBLE_DESTINATIONS:
            raise HumanDecisionError("unsupported")
        if selected_value is not None:
            raise HumanDecisionError("invalid_selection")
        return
    if not owner_value_admitted(proposal):
        raise HumanDecisionError("unsupported")
    if destination in OWNER_REQUIRED_DESTINATIONS and empty_owner_value(selected_value):
        raise HumanDecisionError("owner_value_required")
    value = selected_value.get("value") if type(selected_value) is dict else None
    # Read as a list only once a `list_of` check has passed.
    items = cast("list[str]", value)
    if type(selected_value) is dict and selected_value.get("kind") == (
        EMPTY_DECISION_KIND
    ):
        valid = destination in CLEARABLE_DESTINATIONS
    elif destination == OWNER_SUBSET_DESTINATION:
        valid = (
            list_of(text, OWNER_SUBSET_MAXIMUM)(value)
            and bool(value)
            and len(set(items)) == len(items)
        )
    elif destination in OWNER_NAMES_DESTINATIONS:
        valid = owner_names(value)
    elif destination == SERIES_DESTINATION:
        valid = owner_series(value)
    else:
        valid = owner_text(value)
    try:
        project_decision_value(destination, selected_value)
    except FieldEffectError:
        valid = False
    if not valid:
        raise HumanDecisionError("owner_value_invalid")


def target_field(case: ReviewCase, destination: str) -> dict[str, object] | None:
    """The case's recorded target field for one destination, if it has one."""
    fields = case.target.get("fields")
    return next(
        (
            item
            for item in (fields if type(fields) is list else ())
            if type(item) is dict and item.get("destination") == destination
        ),
        None,
    )


def case_question(
    case: ReviewCase, offer: tuple[dict[str, object], ...], destination: str
) -> DecisionQuestion | None:
    """The field's question on ``case`` in ``offer``, its current offer: what
    an answer recorded now is given against (ADR-0108)."""
    return decision_question(offer, target_field(case, destination), destination)


def case_target_part(case: ReviewCase, destination: str) -> str:
    """The target half of the field's question on ``case``: its recorded
    target field, as the owner saw it there (ADR-0108)."""
    return target_part(destination, target_field(case, destination))


def target_value(case: ReviewCase, destination: str) -> object:
    """The case's recorded target value for one destination; ``None`` if empty."""
    field = target_field(case, destination)
    if field is None or field.get("state") != "value":
        return None
    return field.get("value")


def description_unrestorable(case: ReviewCase) -> bool:
    """Whether the description the case read can't be written back from here.

    Audiobookshelf stored it with formatting the admitted text renders away,
    so writing that text would replace the formatting with its visible text
    (#1424). Store refusal, the case detail and the planned restore all ask
    this one question.
    """
    field = target_field(case, "description")
    return (
        field is not None
        and field.get("state") == "value"
        and field.get("restorable") is not True
    )


def pinned_field_fingerprint(case: ReviewCase, destination: str) -> str | None:
    """The digest a pin keeps for one field; ``None`` when it cannot be read.

    Missing, null and empty read as one empty state, so a field pinned empty
    stays pinned however the library stores nothing; ``restorable`` and other
    metadata are left out (ADR-0085, Amendment 2).
    """
    return field_fingerprint(destination, target_field(case, destination))


def field_fingerprint(
    destination: str, field: Mapping[str, object] | None
) -> str | None:
    """`pinned_field_fingerprint` of one recorded target field, as a case or
    a decision's `target_field_document` copy holds it (ADR-0108)."""
    state = field.get("state") if field is not None else None
    value = field.get("value") if field is not None else None
    # A target value is never empty (`TargetField` refuses one), so only these
    # three states are empty.
    if state in {"missing", "null", "empty"}:
        state, value = "empty", None
    elif state != "value":
        return None
    return _sha256(
        _canonical({"destination": destination, "state": state, "value": value})
    )


def chosen_value_fingerprint(destination: str, selected_value: object) -> str:
    """The digest a pin keeps for a value the owner chose but has not seen written.

    It equals `pinned_field_fingerprint` of a case that shows the chosen value,
    because a verified write is read back as exactly the projected value
    (ADR-0085, Amendment 2).
    """
    value = project_decision_value(destination, selected_value)
    # A chosen clear is pinned as the one empty state (ADR-0105).
    state = "empty" if value is None else "value"
    return _sha256(
        _canonical({"destination": destination, "state": state, "value": value})
    )


def kept_value_fingerprint(
    destination: str, selected_value: object, field: Mapping[str, object] | None
) -> str:
    """`chosen_value_fingerprint`, or the digest of the target ``field`` where
    it shows the chosen series in Audiobookshelf's own order and capitals:
    a write never reads back as sent there, so the pin keeps what is (#3074)."""
    if (
        destination == "series"
        and field is not None
        and series_landed(
            project_decision_value(destination, selected_value), field.get("value")
        )
        and (shown := field_fingerprint(destination, field)) is not None
    ):
        return shown
    return chosen_value_fingerprint(destination, selected_value)


def _require_authors_read_back(
    case: ReviewCase,
    outcome: str,
    destination: str,
    selected_value: dict[str, object] | None,
    written: tuple[object] | None,
) -> None:
    """Refuse a keep or accept of authors that would read back otherwise.

    On the case that wrote the field, a keep writes back the authors the case
    read and an accept writes a value formed against them. Audiobookshelf keeps
    the written authors first, in their order and spelling, so a value it would
    store differently is refused rather than rewritten (#2884).
    """
    if destination != "authors" or written is None:
        return
    if outcome == "keep_current":
        value = target_value(case, destination)
    elif outcome == "accept" and selected_value is not None:
        value = selected_value.get("value")
    else:
        return
    if type(value) is list and tuple(value) != audiobookshelf_author_order(
        written[0], value
    ):
        raise HumanDecisionError("unsupported")


def validate_owner_value(
    case: ReviewCase,
    proposal: Mapping[str, object],
    selected_value: dict[str, object] | None,
    previous: object = None,
    written: tuple[object] | None = None,
    answer: GenreAnswer | None = None,
) -> None:
    """The case half of an owner-entered value: in the union and a change.

    It runs only for a new command, where the case's target is the one the
    owner saw. ``previous`` is what the field held before its latest verified
    write. ``written`` holds what the case's own latest verified write put in
    the field, which is then its current value (#1523, S5). The server
    compares; it never rewrites what was submitted.

    ``answer`` is the owner's applied answer for a genre name, passed only
    beside the ledger row that binds this decision to it: the genres must
    then be exactly the current genres with the answer applied, in place of
    the union (ADR-0085 Amendment 10, ADR-0118 decisions 7 and 8).
    """
    destination = str(proposal["destination"])
    assert type(selected_value) is dict
    value = selected_value["value"]
    current = target_value(case, destination) if written is None else written[0]
    if answer is not None:
        if destination != OWNER_SUBSET_DESTINATION:
            raise HumanDecisionError("owner_value_invalid")
        try:
            applied = list(apply_genre_answer(current, answer))
        except GenreAnswerSkipped:
            raise HumanDecisionError("owner_value_invalid") from None
        if value != applied:
            raise HumanDecisionError("owner_value_invalid")
    # A clear needs no union: an empty field refuses it as unchanged below.
    elif destination == OWNER_SUBSET_DESTINATION and value is not None:
        order = {
            item: index
            for index, (item, *_) in enumerate(list_union(proposal, current, previous))
        }
        assert type(value) is list
        # The shape check refused duplicates, so in union order means sorted.
        positions = [order[item] for item in value if item in order]
        if (
            not genre_subset_available(proposal, current, previous)
            or len(positions) != len(value)
            or positions != sorted(positions)
        ):
            raise HumanDecisionError("owner_value_invalid")
    if destination in OWNER_NAMES_DESTINATIONS and value is not None:
        # An invisible mark is written back only as the field lists the name.
        # The library may hold that name in another composition or with wider
        # blank space; the form sends it as owner text is spelled.
        assert type(value) is list
        listed = {
            _canonical_text(item)
            for item, *_ in list_union(proposal, current, previous)
        }
        if any(not owner_text(item) and item not in listed for item in value):
            raise HumanDecisionError("owner_value_invalid")
        # Audiobookshelf keeps the authors a work has in their order and adds
        # new names after them; a list in another order never reads back as
        # sent, so the form arranges it and this refuses any other (#2880).
        if destination == "authors" and tuple(value) != audiobookshelf_author_order(
            current, value
        ):
            raise HumanDecisionError("owner_value_invalid")
    if destination == SERIES_DESTINATION:
        assert type(value) is list
        _validate_owner_series(value, proposal, current, previous)
    if field_value_version(destination, value) == field_value_version(
        destination, current
    ):
        raise HumanDecisionError("owner_value_unchanged")


OwnerSuggestionRule = Literal["title_case", "strip_part", "split_author", "combined"]


@dataclass(frozen=True, slots=True)
class OwnerSuggestion:
    """One pure normalisation of the current value; it only fills an input."""

    rule: OwnerSuggestionRule
    value: str


_SUGGESTION_RULES: dict[str, tuple[OwnerSuggestionRule, ...]] = {
    "title": ("title_case", "strip_part", "split_author", "combined"),
    "subtitle": ("title_case", "strip_part"),
    "publisher": ("title_case",),
}
_SMALL_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "as",
        "at",
        "but",
        "by",
        "for",
        "in",
        "nor",
        "of",
        "on",
        "or",
        "per",
        "the",
        "to",
        "vs",
        "via",
    }
)
_ROMAN_ONE_TO_TWENTY = "|".join(
    sorted(
        (
            "X" * (number // 10)
            + ("", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX")[number % 10]
            for number in range(1, 21)
        ),
        key=len,
        reverse=True,
    )
)
PART_NUMBER = rf"(?:[0-9]{{1,3}}|{_ROMAN_ONE_TO_TWENTY})"
# A disc or part token: its word, a number, and optionally "of" or "/" and a
# second number. The value flags (#1334) read the same grammar.
PART_TOKEN = (
    r"(?P<word>disc|disk|cd|part|pt\.?)\s*"
    + PART_NUMBER
    + r"(?:\s*(?:of|/)\s*"
    + PART_NUMBER
    + r")?"
)
_PART_TOKEN = re.compile(
    r"(?:\s*[-–—:,]\s*|\s+)(?P<open>[(\[])?" + PART_TOKEN + r"(?P<close>[)\]])?\Z",
    re.IGNORECASE,
)
_PART_SEPARATORS = " \t-–—:,"
_AUTHOR_DASHES = (" - ", " – ", " — ")


def _letter(text: str) -> bool:
    return any(unicodedata.category(character).startswith("L") for character in text)


def _capitalized(segment: str) -> str:
    lowered = segment.lower()
    for index, character in enumerate(lowered):
        if cased(character):
            titled = character.title()
            if len(titled) != 1:
                return lowered
            return lowered[:index] + titled + lowered[index + 1 :]
    return lowered


def _title_case(value: str) -> str | None:
    if single_case(value) is None:
        return None
    words = value.split(" ")
    if any(len(word.lower()) != len(word) for word in words):
        return None
    result = []
    for index, word in enumerate(words):
        start = 0
        while start < len(word) and unicodedata.category(word[start])[0] not in "LN":
            start += 1
        end = len(word)
        while end > start and unicodedata.category(word[end - 1])[0] not in "LN":
            end -= 1
        core = word[start:end]
        previous = words[index - 1] if index else ""
        if roman_numeral(core):
            core = core.upper()
        elif (
            core.lower() in _SMALL_WORDS
            and 0 < index < len(words) - 1
            and not previous.endswith((":", "—", "–"))
            and previous != "-"
        ):
            core = core.lower()
        else:
            core = "".join(
                _capitalized(segment) if position % 2 == 0 else segment
                for position, segment in enumerate(re.split("([-‐])", core))
            )
        result.append(word[:start] + core + word[end:])
    return " ".join(result)


def split_trailing_part(value: str) -> tuple[str, str] | None:
    """Split a trailing disc or part token from a title that has more.

    Returns the title before the token and the token's word, folded; None
    unless the token's brackets match, the rest balances its brackets and the
    rest holds a letter. Owner suggestions and the value flags (#1334) read it.
    """
    match = _PART_TOKEN.search(value)
    if match is None or {"(": ")", "[": "]", None: None}[
        match.group("open")
    ] != match.group("close"):
        return None
    remaining = value[: match.start()].rstrip(_PART_SEPARATORS)
    depth = {"(": 0, "[": 0}
    for character in remaining:
        if character in "([":
            depth[character] += 1
        elif character in ")]":
            opener = "(" if character == ")" else "["
            depth[opener] -= 1
            if depth[opener] < 0:
                return None
    if not _letter(remaining) or any(depth.values()):
        return None
    return remaining, match.group("word").casefold()


def _strip_part(value: str) -> str | None:
    split = split_trailing_part(value)
    return None if split is None else split[0]


def split_author(value: str, authors: tuple[str, ...]) -> str | None:
    if sum(value.count(dash) for dash in _AUTHOR_DASHES) != 1:
        return None
    dash = next(dash for dash in _AUTHOR_DASHES if dash in value)
    sides = [side.strip() for side in value.split(dash)]
    if not all(_letter(side) for side in sides):
        return None
    known = {unicodedata.normalize("NFKC", author).casefold() for author in authors}
    matches = [
        unicodedata.normalize("NFKC", side).casefold() in known for side in sides
    ]
    if matches.count(True) != 1:
        return None
    return sides[matches.index(False)]


def owner_value_suggestions(
    destination: str, current: str | None, authors: tuple[str, ...]
) -> tuple[OwnerSuggestion, ...]:
    """Suggest at most four spellings of the current value, never applying one.

    ``authors`` is the union of the current and eligible proposed authors. Each
    suggestion is owner-admissible text that differs from the current value.
    """
    rules = _SUGGESTION_RULES.get(destination, ())
    if type(current) is not str or not rules:
        return ()
    base = " ".join(unicodedata.normalize("NFC", current).split())
    single: dict[OwnerSuggestionRule, str | None] = {
        "title_case": _title_case(base),
        "strip_part": _strip_part(base),
        "split_author": split_author(base, authors),
    }
    applied = 0
    combined = base
    for step in (
        _strip_part,
        lambda text: split_author(text, authors),
        _title_case,
    ):
        stepped = step(combined)
        if stepped is not None:
            applied += 1
            combined = stepped
    candidates: list[tuple[OwnerSuggestionRule, str | None]] = [
        (rule, single[rule]) for rule in ("title_case", "strip_part", "split_author")
    ]
    if applied >= 2 and combined not in single.values():
        candidates.append(("combined", combined))
    suggestions: list[OwnerSuggestion] = []
    for rule, value in candidates:
        if (
            rule in rules
            and value is not None
            and value != current
            and owner_text(value)
            and all(value != suggestion.value for suggestion in suggestions)
        ):
            suggestions.append(OwnerSuggestion(rule, value))
    return tuple(suggestions[:4])


@dataclass(frozen=True, slots=True)
class DecisionScope:
    """One case's proposal projection, which every retained decision is checked in.

    Projecting a case's proposals re-parses its proposal set, so a reader with
    several decisions on one case builds the scope once and validates each
    decision in it rather than projecting the same case per decision (#1215).
    """

    review_case_id: str
    target_fingerprint: str
    proposals: tuple[dict[str, object], ...]
    applications: frozenset[str]
    # Each stored level offer of the case composed over its proposals, every
    # level, never deleted: a retained choice is checked in the offer its
    # bound digest names (#1355, AC1).
    offers: tuple[tuple[dict[str, object], ...], ...] = ()

    @classmethod
    def of(cls, case: ReviewCase, offer_documents: tuple[str, ...] = ()) -> Self:
        proposals = case.proposals
        return cls(
            case.review_case_id,
            case.target_fingerprint,
            proposals,
            admitted_applications(case.media_kind),
            _composed_offers(case.review_case_id, proposals, offer_documents),
        )

    @classmethod
    def of_browse_case(
        cls,
        review_case_id: str,
        case: dict[str, object],
        offer_documents: tuple[str, ...] = (),
    ) -> Self:
        """Project the bounded case envelope used by browse projections."""
        target_fingerprint = case.get("target_fingerprint")
        proposal_set_id = case.get("proposal_set_id")
        proposal_document = case.get("proposal_document")
        results = case.get("results")
        if (
            type(review_case_id) is not str
            or type(target_fingerprint) is not str
            or type(proposal_set_id) is not str
            or type(proposal_document) is not str
            or type(results) is not list
            or any(type(result) is not dict for result in results)
        ):
            raise HumanDecisionError("stale")
        try:
            proposals = review_proposals(proposal_set_id, proposal_document, results)
            media_kind = proposal_media_kind(proposal_document)
        except ReviewCaseValueError as error:
            raise HumanDecisionError("stale") from error
        return cls(
            review_case_id,
            target_fingerprint,
            proposals,
            admitted_applications(media_kind),
            _composed_offers(review_case_id, proposals, offer_documents),
        )


def _composed_offers(
    review_case_id: str,
    proposals: tuple[dict[str, object], ...],
    offer_documents: tuple[str, ...],
) -> tuple[tuple[dict[str, object], ...], ...]:
    try:
        return tuple(
            compose_offer(review_case_id, proposals, document)
            for document in offer_documents
        )
    except ReviewCaseValueError as error:
        raise HumanDecisionError("invalid") from error


@dataclass(frozen=True, slots=True)
class HumanDecision:
    decision_id: str
    review_case_id: str
    proposal_id: str
    target_fingerprint: str
    destination: str
    actor: str
    outcome: str
    selected_value: dict[str, object] | None
    idempotency_digest: str
    request_digest: str
    occurred_at: int
    application: str
    # The field's current offer as the case showed it at decision time
    # (#1355, S10): a choice stands only in that offer.
    offered_alternatives_digest: str
    # Absent for an owner's choice; `matching_changed` for the valueless row
    # the Book matching reconciliation appends.
    cause: str | None = None
    # The decision whose verified write this decision follows in its own
    # episode, frozen when the store records it; a keep goes back on it, and
    # names none when that write already holds the value the case read
    # (#1523). Never part of the request, so a replay stays the same request.
    follows: str | None = None
    # The case episode it was recorded in, the case's decision floor then
    # (0 before any re-admission), frozen like `follows` (ADR-0108).
    episode: int = 0
    # The root original an answer the question check carried copies; absent
    # on every decision an owner request formed (ADR-0108).
    carried_from: str | None = None

    @staticmethod
    def idempotency_digest_for(idempotency_key: str) -> str:
        if not matching(_IDEMPOTENCY_KEY)(idempotency_key):
            raise HumanDecisionError("invalid")
        return _sha256(idempotency_key)

    def matches_request(
        self,
        *,
        review_case_id: str,
        proposal_id: str,
        target_fingerprint: str,
        destination: str,
        actor: str,
        outcome: str,
        selected_value: dict[str, object] | None,
        idempotency_key: str,
        offered_alternatives_digest: str | None = None,
    ) -> bool:
        return (
            self.review_case_id == review_case_id
            and self.proposal_id == proposal_id
            and self.target_fingerprint == target_fingerprint
            and self.destination == destination
            and self.actor == actor
            and self.outcome == outcome
            and self.selected_value == selected_value
            and self.idempotency_digest == self.idempotency_digest_for(idempotency_key)
            and offered_alternatives_digest in {None, self.offered_alternatives_digest}
        )

    @classmethod
    def create(
        cls,
        case: ReviewCase,
        *,
        proposal_id: str,
        target_fingerprint: str,
        destination: str,
        actor: str,
        outcome: str,
        selected_value: dict[str, object] | None,
        idempotency_key: str,
        occurred_at: int,
        previous: object = None,
        written: tuple[object] | None = None,
        offer: tuple[dict[str, object], ...] | None = None,
        offered_alternatives_digest: str | None = None,
        answer: GenreAnswer | None = None,
    ) -> Self:
        """Form an owner's choice in the field's current offer.

        ``offer`` is the case's ``current_offer`` (its live proposals when
        omitted). ``offered_alternatives_digest`` is the offer the page showed;
        omitted, it is the current offer's own digest. ``previous``,
        ``written`` and ``answer`` are as `validate_owner_value` reads them.
        """
        if (
            actor != "owner"
            or outcome not in _OUTCOMES
            or not non_negative_integer(occurred_at)
            or _IDEMPOTENCY_KEY.fullmatch(idempotency_key) is None
            or target_fingerprint != case.target_fingerprint
        ):
            raise HumanDecisionError("invalid")
        offered = case.proposals if offer is None else offer
        proposal = next(
            (
                value
                for value in offered
                if value["destination"] == destination
                and value["proposal_id"] == proposal_id
            ),
            None,
        )
        if proposal is None:
            raise HumanDecisionError("stale")
        current_digest = offer_digest(offered, destination)
        if offered_alternatives_digest is None:
            offered_alternatives_digest = current_digest
        _require_offer(destination, offered_alternatives_digest, current_digest)
        _require_owner_medium(case, proposal, outcome)
        validate_decision_action(proposal, outcome, selected_value)
        if outcome == "owner_entered":
            validate_owner_value(
                case, proposal, selected_value, previous, written, answer
            )
        elif answer is not None:
            raise HumanDecisionError("invalid")
        _require_authors_read_back(case, outcome, destination, selected_value, written)
        _require_pinnable_value(case, outcome, destination)
        value = cls._formed(
            case.review_case_id,
            proposal_id,
            target_fingerprint,
            destination,
            outcome,
            selected_value,
            cls.idempotency_digest_for(idempotency_key),
            occurred_at,
            offered_alternatives_digest,
            None,
        )
        value._validate_for(
            case.review_case_id,
            case.target_fingerprint,
            (offered,),
            applications=admitted_applications(case.media_kind),
        )
        return value

    @classmethod
    def carried(
        cls,
        case: ReviewCase,
        original: HumanDecision,
        *,
        offer: tuple[dict[str, object], ...],
        expected: DecisionQuestion,
        written: bool,
        episode: int,
        occurred_at: int,
        previous: object = None,
        case_written: tuple[object] | None = None,
        answer: GenreAnswer | None = None,
    ) -> Self:
        """The question check's copy of ``original`` on a later case or
        episode of the same book asking the same question (ADR-0108, step 4).

        ``offer`` is the new case's current offer and ``expected`` the
        question ``original`` was given against: its offer part and the
        expected target (the written value's, else the target it saw). The
        copy keeps the original's outcome, value and cause and names its root
        original. An unwritten accept or owner entry keeps the original's
        application and the full validation of an owner's choice in the new
        offer, so it plans under every guard; ``previous`` and
        ``case_written`` are as `validate_owner_value` reads them. A written
        answer, and every keep or reject, is `settled`: the question's own
        equality and the original's outcome shape validate it, not the new
        case's choices, which a written value has turned (questions R2).
        ``answer`` is the applied genre answer the root original is bound to,
        which its value is validated against in place of the union.
        Its idempotency digest names the root, the case and the episode, so
        each visit of a work gets one carried row.
        """
        if (
            type(original) is not cls
            or original.cause is not None
            or original.outcome not in CARRIED_OUTCOMES
            or original.destination in _UNBOUND_OFFER_DESTINATIONS
            or not non_negative_integer(episode)
            or not non_negative_integer(occurred_at)
        ):
            raise HumanDecisionError("invalid")
        destination = original.destination
        proposal = next(
            (value for value in offer if value["destination"] == destination), None
        )
        settled = (
            written
            or original.outcome not in VALUE_OUTCOMES
            or original.application == "settled"
        )
        question = None if proposal is None else case_question(case, offer, destination)
        unoffered = proposal is not None and not decision_actions(proposal)
        if (
            question is None
            or question.target_part != expected.target_part
            or (question.offer_part != expected.offer_part and not unoffered)
            or (unoffered and settled)
        ):
            raise HumanDecisionError("stale")
        assert proposal is not None
        if unoffered:
            # With nothing to choose again, as on Ignore (#2721), the choice
            # the owner made in its own offer is written as it stands (#3013).
            _require_projectable(destination, original.selected_value)
        elif not settled:
            _require_owner_medium(case, proposal, original.outcome)
            validate_decision_action(
                proposal, original.outcome, original.selected_value
            )
            if original.outcome == "owner_entered":
                validate_owner_value(
                    case,
                    proposal,
                    original.selected_value,
                    previous,
                    case_written,
                    answer,
                )
        root = original.carried_from or original.decision_id
        value = cls._formed(
            case.review_case_id,
            cast("str", proposal["proposal_id"]),
            case.target_fingerprint,
            destination,
            original.outcome,
            original.selected_value,
            _sha256(f"carried-v1:{root}:{case.review_case_id}:{episode}"),
            occurred_at,
            offer_digest(offer, destination),
            None,
            application="settled" if settled else original.application,
            carried_from=root,
        )
        value = replace(value, episode=episode)
        value._validate_for(
            case.review_case_id,
            case.target_fingerprint,
            (offer,),
            applications=admitted_applications(case.media_kind),
        )
        return value

    @classmethod
    def carried_cover(
        cls,
        case: ReviewCase,
        original: HumanDecision,
        *,
        artifact_id: str,
        offer: tuple[dict[str, object], ...],
        episode: int,
        occurred_at: int,
        consideration_id: str,
    ) -> Self:
        """The cover check's copy of ``original``, an owner's unwritten cover
        choice, on a later case of the same work, or on its own case and
        episode once the comparison it was chosen on is replaced (#2289),
        whose comparison ``consideration_id`` offers the same picture as
        ``artifact_id`` (ADR-0108 amendment, decision 7).

        It accepts that artifact, which may be another original of the same
        picture than the root's (contract Q6), binds the case's cover
        proposal and offer, keeps the original's application so it plans
        under every guard, and names its root. Its idempotency digest names
        the root, the case and the episode, as `carried`'s does, and on the
        original's own case and episode the comparison too, so each
        comparison there gets one carried row.
        """
        if (
            type(original) is not cls
            or original.destination != "cover"
            or original.outcome != "accept"
            or original.cause is not None
            or type(artifact_id) is not str
            or type(consideration_id) is not str
            or not non_negative_integer(episode)
            or not non_negative_integer(occurred_at)
        ):
            raise HumanDecisionError("invalid")
        proposal = next(
            (value for value in offer if value["destination"] == "cover"), None
        )
        if proposal is None:
            raise HumanDecisionError("stale")
        root = original.carried_from or original.decision_id
        visit = f"{root}:{case.review_case_id}:{episode}"
        if (original.review_case_id, original.episode) == (
            case.review_case_id,
            episode,
        ):
            visit += f":{consideration_id}"
        value = cls._formed(
            case.review_case_id,
            cast("str", proposal["proposal_id"]),
            case.target_fingerprint,
            "cover",
            "accept",
            {"kind": "cover", "value": artifact_id},
            _sha256(f"carried-v1:{visit}"),
            occurred_at,
            offer_digest(offer, "cover"),
            None,
            application=original.application,
            carried_from=root,
        )
        value = replace(value, episode=episode)
        value._validate_for(
            case.review_case_id,
            case.target_fingerprint,
            (offer,),
            applications=admitted_applications(case.media_kind),
        )
        return value

    @classmethod
    def matching_changed(
        cls,
        case: ReviewCase,
        superseded: HumanDecision,
        level: str,
        offer: tuple[dict[str, object], ...],
        occurred_at: int,
    ) -> Self:
        """The valueless row that asks a field again (#1355, amendment 3).

        Book matching's reconciliation appends it when the field's offer at
        ``level`` is no longer the one ``superseded`` was chosen in. It
        carries no value and binds the new offer's digest; one row exists per
        superseded choice and level, so a replayed reconciliation forms the
        same idempotency digest.
        """
        if (
            type(superseded) is not cls
            or superseded.review_case_id != case.review_case_id
            or superseded.cause is not None
            or superseded.destination in _UNBOUND_OFFER_DESTINATIONS
            or level not in _WORK_IDENTITY_LEVELS
            or not non_negative_integer(occurred_at)
        ):
            raise HumanDecisionError("invalid")
        proposal = next(
            (
                value
                for value in case.proposals
                if value["destination"] == superseded.destination
            ),
            None,
        )
        if proposal is None:
            raise HumanDecisionError("stale")
        value = cls._formed(
            case.review_case_id,
            cast("str", proposal["proposal_id"]),
            case.target_fingerprint,
            superseded.destination,
            "withdraw",
            None,
            _sha256(f"matching-changed-v1:{superseded.decision_id}:{level}"),
            occurred_at,
            offer_digest(offer, superseded.destination),
            "matching_changed",
        )
        value._validate_for(
            case.review_case_id,
            case.target_fingerprint,
            (offer,),
            applications=admitted_applications(case.media_kind),
        )
        return value

    @classmethod
    def _formed(
        cls,
        review_case_id: str,
        proposal_id: str,
        target_fingerprint: str,
        destination: str,
        outcome: str,
        selected_value: dict[str, object] | None,
        idempotency_digest: str,
        occurred_at: int,
        offered_alternatives_digest: str,
        cause: str | None,
        *,
        application: str = "apply",
        carried_from: str | None = None,
    ) -> Self:
        value = cls(
            "",
            review_case_id,
            proposal_id,
            target_fingerprint,
            destination,
            "owner",
            outcome,
            selected_value,
            idempotency_digest,
            "",
            occurred_at,
            application,
            offered_alternatives_digest,
            cause,
            carried_from=carried_from,
        )
        request_digest = value._expected_request_digest()
        return replace(
            value,
            decision_id=_decision_id(request_digest, occurred_at),
            request_digest=request_digest,
        )

    def _expected_request_digest(self) -> str:
        request: dict[str, object] = {
            "actor": self.actor,
            "application": self.application,
            "cause": self.cause,
            "destination": self.destination,
            "idempotency_digest": self.idempotency_digest,
            "offered_alternatives_digest": self.offered_alternatives_digest,
            "outcome": self.outcome,
            "proposal_id": self.proposal_id,
            "review_case_id": self.review_case_id,
            "selected_value": self.selected_value,
            "target_fingerprint": self.target_fingerprint,
        }
        # Only a carried row names its root, so every other decision keeps
        # the request digest, and so the id, it had before (contract T7).
        if self.carried_from is not None:
            request["carried_from"] = self.carried_from
        return _sha256(_canonical(request))

    def validate_for(
        self, case: ReviewCase, offer_documents: tuple[str, ...] = ()
    ) -> None:
        """Validate a retained immutable fact against its canonical case.

        ``offer_documents`` are the case's stored level offers, every level.
        """
        self.validate_in(DecisionScope.of(case, offer_documents))

    def validate_in(self, scope: DecisionScope) -> None:
        """Validate a retained immutable fact in its case's projected scope."""
        self._validate_for(
            scope.review_case_id,
            scope.target_fingerprint,
            (scope.proposals, *scope.offers),
            applications=scope.applications,
        )

    def bound_offer(self, scope: DecisionScope) -> tuple[dict[str, object], ...]:
        """The offer of ``scope`` this retained fact stands in.

        Its live proposals, or the stored level offer whose digest it bound.
        """
        return cast(
            "tuple[dict[str, object], ...]",
            self._bound_offer((scope.proposals, *scope.offers), False),
        )

    def validate_new_for(
        self,
        case: ReviewCase,
        previous: object = None,
        offer: tuple[dict[str, object], ...] | None = None,
        written: tuple[object] | None = None,
        answer: GenreAnswer | None = None,
    ) -> None:
        """Validate a newly submitted command against the current owner envelope.

        ``offer`` is the case's current offer (its live proposals when
        omitted); ``previous``, ``written`` and ``answer`` are as
        `validate_owner_value` reads them.
        """
        proposals = case.proposals if offer is None else offer
        proposal = _proposal(proposals, self.destination, self.proposal_id)
        if proposal is not None:
            _require_owner_medium(case, proposal, self.outcome)
        self._validate_for(
            case.review_case_id,
            case.target_fingerprint,
            (proposals,),
            new_command=True,
            applications=admitted_applications(case.media_kind),
        )
        _require_pinnable_value(case, self.outcome, self.destination)
        _require_authors_read_back(
            case, self.outcome, self.destination, self.selected_value, written
        )
        if self.outcome == "owner_entered":
            validate_owner_value(
                case,
                next(
                    value
                    for value in proposals
                    if value["proposal_id"] == self.proposal_id
                ),
                self.selected_value,
                previous,
                written,
                answer,
            )
        elif answer is not None:
            raise HumanDecisionError("invalid")

    def _validate_for(
        self,
        review_case_id: str,
        target_fingerprint: str,
        offers: tuple[tuple[dict[str, object], ...] | list[object], ...],
        *,
        new_command: bool = False,
        applications: frozenset[str],
    ) -> None:
        """Check the fact in the offer its digest names.

        ``offers`` starts with the live (or, for a new command, the current)
        offer; a retained fact may also stand in a stored level offer.
        """
        live = offers[0]
        settled = self.application == "settled"
        if (
            self.review_case_id != review_case_id
            or self.target_fingerprint != target_fingerprint
            or _proposal(live, self.destination, self.proposal_id) is None
            or (self.application not in applications and not settled)
            or (
                new_command
                and (
                    self.application != "apply"
                    or self.cause
                    or self.carried_from is not None
                )
            )
        ):
            raise HumanDecisionError("stale")
        offer = self._bound_offer(offers, new_command)
        proposal = _proposal(offer, self.destination, self.proposal_id)
        assert proposal is not None
        if self.cause is not None:
            # A cause row is valueless and withdraws whatever the field held,
            # description and cover included (#1355, AC2).
            if self.outcome != "withdraw" or self.selected_value is not None:
                raise HumanDecisionError("invalid")
        elif settled:
            # A carried copy of a written answer or a refusal stands on the
            # question check's equality, on both media (ADR-0108, step 4).
            if self.carried_from is None or self.outcome not in CARRIED_OUTCOMES:
                raise HumanDecisionError("invalid")
        elif new_command:
            validate_decision_action(proposal, self.outcome, self.selected_value)
        elif (
            self.carried_from is not None
            and self.outcome in VALUE_OUTCOMES
            and self.destination not in _UNBOUND_OFFER_DESTINATIONS
            and not decision_actions(proposal)
        ):
            # A waiting choice carried onto a field that offers no choice, as
            # on Ignore (#2721, #3013).
            _require_projectable(self.destination, self.selected_value)
        else:
            _validate_retained_decision_action(
                proposal, self.outcome, self.selected_value
            )
        if self.request_digest != self._expected_request_digest() or (
            self.decision_id != _decision_id(self.request_digest, self.occurred_at)
        ):
            raise HumanDecisionError("invalid")

    def _bound_offer(
        self,
        offers: tuple[tuple[dict[str, object], ...] | list[object], ...],
        new_command: bool,
    ) -> tuple[dict[str, object], ...] | list[object]:
        """The offer this fact's digest names (#1355, AC1).

        A new command stands only in the current offer. A retained fact stands
        in the live offer or any stored level offer whose digest it bound. A
        cover choice binds its consideration instead (AC16).
        """
        if self.destination in _UNBOUND_OFFER_DESTINATIONS:
            return offers[0]
        if new_command:
            _require_offer(
                self.destination,
                self.offered_alternatives_digest,
                offer_digest(_mappings(offers[0]), self.destination),
            )
            return offers[0]
        for offer in offers:
            if (
                _proposal(offer, self.destination, self.proposal_id) is not None
                and offer_digest(_mappings(offer), self.destination)
                == self.offered_alternatives_digest
            ):
                return offer
        raise HumanDecisionError("invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "actor": self.actor,
            "application": self.application,
            "carried_from": self.carried_from,
            "cause": self.cause,
            "decision_id": self.decision_id,
            "destination": self.destination,
            "episode": self.episode,
            "follows": self.follows,
            "idempotency_digest": self.idempotency_digest,
            "occurred_at": self.occurred_at,
            "offered_alternatives_digest": self.offered_alternatives_digest,
            "outcome": self.outcome,
            "proposal_id": self.proposal_id,
            "request_digest": self.request_digest,
            "review_case_id": self.review_case_id,
            "schema_version": HUMAN_DECISION_SCHEMA,
            "selected_value": self.selected_value,
            "target_fingerprint": self.target_fingerprint,
        }

    def to_json(self) -> str:
        return _canonical(self.to_data())

    @classmethod
    def from_json(cls, serialized: str) -> Self:
        try:
            raw = json.loads(serialized)
            if not _DOCUMENT(raw):
                raise ValueError
            value = cls(**{name: raw[name] for name in cls.__slots__})
            selected_value = value.selected_value
            if (
                value.request_digest != value._expected_request_digest()
                or value.decision_id
                != _decision_id(value.request_digest, value.occurred_at)
                or not all(check(raw[name]) for name, check in _DOCUMENT_REST.items())
                or (value.outcome in VALUE_OUTCOMES) != (type(selected_value) is dict)
                or (
                    type(selected_value) is dict
                    and selected_value.get("kind") == EMPTY_DECISION_KIND
                    and (
                        value.outcome != "owner_entered"
                        or selected_value != EMPTY_VALUE
                    )
                )
                or (
                    value.cause is not None
                    and (value.outcome != "withdraw" or selected_value is not None)
                )
                or (value.application == "settled" and value.carried_from is None)
                or (
                    value.carried_from is not None
                    and (
                        value.carried_from == value.decision_id
                        or value.cause is not None
                        or value.outcome not in CARRIED_OUTCOMES
                    )
                )
            ):
                raise ValueError
            return value
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise HumanDecisionError("invalid") from error


# A followed write's decision: an owner's, or an automatic or advised one.
_FOLLOWED = re.compile(r"(?:human|automatic)_decision_[0-9a-f]{64}")
_DECISION_ID = matching(re.compile(r"human_decision_[0-9a-f]{64}"))
_DIGEST_TEXT = matching(_DIGEST)
# The decision document's fields the longhand checked after its request digest
# and id. They stay in that order: folding them into `_DOCUMENT` rejects the same
# documents but changes which error a rejection chains.
_DOCUMENT_REST: dict[str, FieldCheck] = {
    "review_case_id": matching(re.compile(r"review_case_[0-9a-f]{64}")),
    "proposal_id": matching(re.compile(r"review_proposal_[0-9a-f]{64}")),
    "destination": lambda value: text(value) and 1 <= len(cast(str, value)) <= 64,
    "actor": literal("owner"),
    "outcome": one_of(*_OUTCOMES),
    "application": one_of(*APPLICATIONS),
    "cause": optional(one_of(*DECISION_CAUSES)),
    "follows": optional(matching(_FOLLOWED)),
    "carried_from": optional(_DECISION_ID),
}
_DOCUMENT = closed_document(
    "selected_value",
    *_DOCUMENT_REST,
    schema_version=literal(HUMAN_DECISION_SCHEMA),
    decision_id=_DECISION_ID,
    occurred_at=non_negative_integer,
    episode=non_negative_integer,
    idempotency_digest=_DIGEST_TEXT,
    request_digest=_DIGEST_TEXT,
    target_fingerprint=_DIGEST_TEXT,
    offered_alternatives_digest=_DIGEST_TEXT,
)
_COVER_CONFIRMATION = closed_document(
    confirm_unverified_match=boolean,
    expected_selection_id=optional(
        matching(re.compile(r"cover_selection_[0-9a-f]{64}"))
    ),
)


def _decision_id(request_digest: str, occurred_at: int) -> str:
    return "human_decision_" + _sha256(
        _canonical({"request_digest": request_digest, "occurred_at": occurred_at})
    )


def _require_projectable(destination: str, selected_value: object) -> None:
    """Refuse a carried value the field could not be written with."""
    try:
        project_decision_value(destination, selected_value)
    except FieldEffectError as error:
        raise HumanDecisionError("invalid") from error


def _require_owner_medium(
    case: ReviewCase, proposal: Mapping[str, object], outcome: str
) -> None:
    """Refuse owner entry on a field this medium does not open to it."""
    if (
        outcome == "owner_entered"
        and owner_value_admitted(proposal)
        and not owner_entry_admitted(proposal, case.media_kind)
    ):
        raise HumanDecisionError("unsupported")


def _require_pinnable_value(case: ReviewCase, outcome: str, destination: str) -> None:
    """Refuse a pin where the library's value could not be read."""
    if outcome == "pin" and pinned_field_fingerprint(case, destination) is None:
        raise HumanDecisionError("unsupported")


def _require_offer(destination: str, bound: str, current: str) -> None:
    """Refuse a choice formed in an offer the field no longer shows (#1355)."""
    if destination in _UNBOUND_OFFER_DESTINATIONS:
        if not _DIGEST_TEXT(bound):
            raise HumanDecisionError("invalid")
        return
    if bound != current:
        raise HumanDecisionError("offer_changed", "digest_mismatch")


def _proposal(
    offer: tuple[dict[str, object], ...] | list[object],
    destination: str,
    proposal_id: str,
) -> dict[str, object] | None:
    return next(
        (
            value
            for value in offer
            if type(value) is dict
            and value["destination"] == destination
            and value["proposal_id"] == proposal_id
        ),
        None,
    )


def _mappings(
    offer: tuple[dict[str, object], ...] | list[object],
) -> list[Mapping[str, object]]:
    return [value for value in offer if type(value) is dict]


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
