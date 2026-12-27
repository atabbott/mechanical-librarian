"""Readable owner language for one immutable Activity record.

Every function here is pure and takes only values that already arrived from a
single event's own decision, plan or verification document. Nothing in this
module reads a catalogue, a lineage or a latest-state row, which is what makes
a historical Activity row stable: replay the same event document a year later,
against a library whose current metadata has moved on, and the same words come
back.

The vocabulary is deliberately small. A row says which work or setting changed,
the exact change, who or what chose it, and what came of it -- in that order --
and an entry that was not a change (a recovery, a paused write, a closed
preparation) says what happened instead rather than being forced into empty
previous/new fields.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from typing import cast

from mechanical_librarian.domain.automatic_refusal import AUTOMATIC_REFUSAL_TEXT
from mechanical_librarian.domain.field_effect import CONNECTION_REPLAN_LIMIT

__all__ = [
    "ABSENT",
    "AUTOMATIC_AUTHORITY_UNAVAILABLE",
    "CHANGE_LIMIT",
    "EVIDENCE_LIMIT",
    "ReadableChange",
    "ISBN_REFUSAL_REASONS",
    "chooser_label",
    "destination_label",
    "failure_reason",
    "field_phrase",
    "keep_change",
    "went_back_change",
    "policy_destination_label",
    "names_automatic_rule",
    "policy_option_label",
    "policy_setting_label",
    "set_change",
    "value_text",
]

# The row's change column is one line at desktop and one wrapped line on a
# compact card, so a 32KB description is bounded here rather than left to CSS:
# `text-overflow` hides an overrun at desktop but a compact card sets
# `white-space:normal`, where the same string would push the three-row card to
# whatever height the description happens to want.
CHANGE_LIMIT = 120
# Expanded evidence has room to be read, and the transport bounds a fact value
# at 512 characters.
EVIDENCE_LIMIT = 512
ABSENT = "Not set"
AUTOMATIC_AUTHORITY_UNAVAILABLE = "automatic_authority_unavailable"
_ELLIPSIS = "…"
_ARROW = "→"
# An opaque durable cover identity. It names an exact image and means nothing
# to a reader, so it is never printed; the change is described instead.
_COVER_TOKEN = re.compile(r"^cover_[0-9a-f]{64}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WHITESPACE = re.compile(r"\s+")

# Activity names an ISBN refusal in the review case's words, as a phrase
# without the full stop (#1819).
ISBN_REFUSAL_REASONS = {
    code: AUTOMATIC_REFUSAL_TEXT[code].removesuffix(".")
    for code in (
        "source_value_absent",
        "source_unavailable",
        "source_value_malformed_or_incomplete",
        "source_values_conflict",
        "source_value_insufficient_association",
    )
}

_DESTINATION_LABELS = {
    "asin": "ASIN",
    "authors": "Authors",
    # A work's book link (#1477), the Activity pseudo-destination.
    "book_link": "Book link",
    "cover": "Cover",
    "description": "Description",
    "explicit": "Explicit content",
    "genres": "Genres",
    "isbn": "ISBN",
    "language": "Language",
    "narrators": "Narrators",
    "policy": "Policy",
    # The browser names these fields the same way (#1286).
    "publishedDate": "Publication date",
    "publishedYear": "Publication year",
    "publisher": "Publisher",
    "series": "Series",
    "subtitle": "Subtitle",
    "tags": "Tags",
    "title": "Title",
}
_CHOOSER_LABELS = {
    "automatic_pipeline": "Automatic preparation",
    "automatic_policy": "Automatic policy",
    "human": "You",
    "owner_retry": "You",
    "policy": "You",
    "unknown": "Not recorded",
}
_REPLACED = (
    "The choice behind this change was replaced or withdrawn, or its work was "
    "prepared again"
)
# Owner-readable causes for the closed durable failure vocabulary. A code the
# owner cannot act on is still named as something that happened to their
# library rather than as an internal token.
_FAILURE_REASONS = {
    "ambiguous": "The current value could not be read back clearly",
    # A withdrawn choice or a new preparation closes a change as a newer choice
    # does, and the record does not say which it was (#2260).
    "authority": _REPLACED,
    "authority_superseded": _REPLACED,
    "backup": "No backup of the current value could be made",
    "capability": "Audiobookshelf did not offer this field",
    "circuit_open": "Writing paused after repeated failures",
    "connection": "Audiobookshelf could not be reached for this work",
    "connection_exhausted": "Audiobookshelf could not be reached for this work, "
    "and this change "
    f"stopped after it was prepared again {CONNECTION_REPLAN_LIMIT} times",
    "consent": "Write permission ended before this change was written",
    "consent_revoked": "Write permission was removed",
    "cover_recovery": "Mechanical Librarian could not read the current cover to "
    "keep a copy, so it left the cover unchanged",
    "cover_retention": "Mechanical Librarian could not save a copy of the current "
    "cover, so it left the cover unchanged",
    "dependency": "Something this change depended on moved",
    "matching_changed": "Book matching changed after this was prepared",
    "not_applied": "Audiobookshelf did not apply the change",
    "not_sent": "This change was not sent to Audiobookshelf",
    "owner_abandoned": "You stopped this change",
    "readback": "The change could not be confirmed after writing",
    "restart_readback": "The change could not be confirmed, and a later check failed",
    "restore_unavailable": "This description has a link or formatting "
    "Mechanical Librarian cannot write. Restore it in Audiobookshelf",
    "retry_exhausted": "The change stopped after its last retry",
    "target_changed": "The current value changed after this was prepared",
    "target_failure": "Audiobookshelf refused the change",
    "third_value": "The current value became a third, unexpected value",
}


@dataclass(frozen=True, slots=True)
class ReadableChange:
    """One change in two registers that never disagree.

    ``compact`` is what the row column shows and ``sentence`` is the whole
    statement a screen reader announces. They are produced together from the
    same values so the short form can use ``→`` -- which most screen
    readers either skip or read as "right arrow" -- without the announced row
    losing the word the arrow stands for.
    """

    compact: str
    sentence: str


def plain_text(value: str) -> str:
    """Collapse control characters and whitespace runs to single spaces."""
    return _WHITESPACE.sub(" ", _CONTROL.sub(" ", value)).strip()


def _tidy(value: str, limit: int) -> str:
    text = plain_text(value)
    if not text:
        return ABSENT
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + _ELLIPSIS


def destination_label(destination: str) -> str:
    """Name a durable destination the way the owner reads it."""
    named = _DESTINATION_LABELS.get(destination)
    if named is not None:
        return named
    # Sentence case, the one convention every server-named field reads in:
    # `narratorCredits` and `narrator_credits` both become `Narrator credits`,
    # so an unmapped destination never arrives looking like a proper noun.
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", destination.replace("_", " "))
    tidied = _tidy(spaced.lower(), 64)
    return tidied[:1].upper() + tidied[1:]


def field_phrase(label: str) -> str:
    """Set a field's label inside a compact sentence.

    An ordinary label is lowercased ("Cleared subtitle") and an all-capitals
    acronym keeps its capitals ("Cleared ISBN"); a whole sentence keeps the
    label as it stands.
    """
    return label if label.isupper() else label.lower()


def chooser_label(origin: str) -> str:
    """Name who or what chose, from the event's own recorded origin."""
    return _CHOOSER_LABELS.get(origin, "Not recorded")


# A cause whose stop says more than its failure does: a description whose
# formatting Audiobookshelf can't take is never sent, so trying again cannot
# help, while one not sent for any other reason is still retried (#2245).
_STALE_FAILURE_REASONS = {
    "not_sent": "Mechanical Librarian cannot write this description’s formatting. "
    "Choose the description again",
}


# A stopped write that is tried again, noted `retry_waiting`, is not finished:
# its cause says what happened on its latest try, beside the note that says it
# is tried again. One that stopped trying keeps the cause above (#2245).
RETRY_WAITING = "retry_waiting"
_RETRY_WAITING_REASONS = {
    "authority": "The policy did not allow this change on its latest try",
    "connection_exhausted": "Audiobookshelf could not be reached for this work "
    "on its latest try",
    "retry_exhausted": "Audiobookshelf did not take the change on its latest try",
}


def failure_reason(failure: str, state: str | None = None) -> str:
    """State an owner-readable cause for a durable failure code."""
    if state == RETRY_WAITING and failure in _RETRY_WAITING_REASONS:
        return _RETRY_WAITING_REASONS[failure]
    if state in {"stale", RETRY_WAITING} and failure in _STALE_FAILURE_REASONS:
        return _STALE_FAILURE_REASONS[failure]
    return _FAILURE_REASONS.get(failure, "The change stopped")


# The Policy page's own names (`frontend/src/policyFields.ts`), so a policy
# row in Activity names each field, setting and option as Policy does.
_POLICY_FIELD_LABELS = {
    "title_layout": "Title and subtitle",
    "contributor_names": "Authors and narrators",
    "language_rendering": "Language",
    "subtitle": "Subtitle",
    "date_precision": "Publication date and year",
    "publisher_preference": "Publisher",
    "isbn_form": "ISBN",
    "series": "Series",
    "genres": "Genres",
    "tags": "Tags",
    "description_fill": "Description",
    "cover_order": "Cover",
    "asin": "ASIN",
    "explicit": "Explicit-content flag",
}
_POLICY_DESTINATION_LABELS = {
    "ask": "Ask me",
    "automatic": "Automatic",
    "ignore": "Ignore",
    "unsupported": "Not supported",
}
_POLICY_OPTION_LABELS = {
    ("title_layout", "preserve"): "Ask me before splitting a title",
    ("title_layout", "title_and_subtitle"): "Separate title and subtitle",
    ("contributor_names", "preserve"): "Ask me about narrators",
    ("contributor_names", "canonical"): "Use the sources’ spelling",
    ("language_rendering", "display_name"): "Write the language name",
    ("subtitle", "fill_empty"): "Fill only when empty",
    ("subtitle", "replace_descriptive"): "Replace a promotional subtitle",
    ("subtitle", "corroborated_split"): "Use a confirmed split",
    ("date_precision", "year"): "Ask me about audiobook dates",
    ("date_precision", "full_date"): "Full date when the source gives one",
    ("publisher_preference", "publisher"): "Prefer publisher",
    ("publisher_preference", "imprint"): "Prefer imprint",
    ("isbn_form", "preserve_exact"): "Use the ISBN as recorded",
    ("isbn_form", "prefer_isbn13"): "Prefer ISBN-13",
    ("series", "primary_narrative"): "Main series",
    ("series", "source_order"): "First series a source gives",
    ("series", "all_qualified"): "Every series",
    ("series", "add_qualified"): "Add series",
    ("series", "replace_qualified"): "Replace with the sources’ series",
    ("genres", "fill_empty"): "Fill only when empty",
    ("genres", "add"): "Add missing values",
    ("genres", "replace"): "Replace with source list",
    ("tags", "off"): "Off",
    ("tags", "fill_empty"): "Fill only when empty",
    ("tags", "add"): "Add missing values",
    ("tags", "replace"): "Replace with source list",
    ("description_fill", "safe_plain_text"): "Fill empty with plain text",
    ("description_fill", "google_visible_text"): "Google Books text",
    (
        "description_fill",
        "replace_safe_plain_text",
    ): "Fill empty or replace a placeholder",
    ("cover_order", "fixed_source_order"): "Fill from confirmed covers",
    ("asin", "preserve_exact"): "Use the ASIN as recorded",
    ("asin", "ebook_manifestation"): "Ebook edition ASIN",
    ("explicit", "unsupported"): "Leave flag unchanged",
    ("explicit", "adult_product"): "Set from an adult-product source",
}
# The title rules that write without a Policy option of their own. The Policy
# page offers none of them, so they stay out of the table above, which equals
# that page's names.
_AUTOMATIC_RULE_OPTION_LABELS = {
    ("title", "replace_target:provider_consensus_noise"): (
        "Use the title sources agree on"
    ),
    ("title", "replace_target:decoration_tidy"): "Remove extra text",
    ("title", "replace_target:isbn_creator_supported"): (
        "Use the title the ISBN and author support"
    ),
}


def policy_setting_label(category: str) -> str:
    """Name a policy field the way the Policy page names it."""
    return _POLICY_FIELD_LABELS.get(category) or destination_label(category)


def policy_destination_label(destination: str) -> str:
    """Name a field's setting (Automatic, Ask me, Ignore, Not supported)."""
    named = _POLICY_DESTINATION_LABELS.get(destination)
    if named is not None:
        return named
    spaced = _tidy(destination.replace("_", " "), 64)
    return spaced[:1].upper() + spaced[1:]


def names_automatic_rule(option: str, category: str) -> bool:
    """Whether an option is a whole automatic rule's name, colon included."""
    return (category, option) in _AUTOMATIC_RULE_OPTION_LABELS


def policy_option_label(option: str, category: str) -> str:
    """Name a field's option the way the Policy page names it."""
    named = _POLICY_OPTION_LABELS.get(
        (category, option)
    ) or _AUTOMATIC_RULE_OPTION_LABELS.get((category, option))
    if named is not None:
        return named
    spaced = _tidy(option.replace("_", " "), 64)
    return spaced[:1].upper() + spaced[1:]


def value_text(destination: str, value: object, *, limit: int = EVIDENCE_LIMIT) -> str:
    """Render one exact durable field value as safe, readable owner text.

    The closed durable vocabulary is a string, a list of strings, a list of
    ``{name, sequence}`` series memberships, an opaque cover identity, or
    absence. Anything outside it renders as absence rather than as a shape the
    reader has to decode.
    """
    if value is None:
        return ABSENT
    if type(value) is str:
        if destination == "cover":
            return (
                "A recorded cover image"
                if _COVER_TOKEN.match(value)
                else _tidy(value, limit)
            )
        return _tidy(value, limit)
    if type(value) is bool:
        return "Yes" if value else "No"
    if type(value) is list:
        if not value:
            return ABSENT
        if all(type(item) is str for item in value):
            return _tidy(", ".join(str(item) for item in value), limit)
        if all(
            type(item) is dict and set(item) == {"name", "sequence"} for item in value
        ):
            parts = []
            for item in value:
                entry = dict(cast("dict[str, object]", item))
                name, sequence = entry["name"], entry["sequence"]
                if type(name) is not str:
                    return ABSENT
                parts.append(
                    f"{name} ({sequence})"
                    if type(sequence) is str and sequence
                    else name
                )
            return _tidy(", ".join(parts), limit)
    return ABSENT


def set_change(
    destination: str, previous: object, new: object, *, named: bool = False
) -> ReadableChange:
    """State a change from one exact recorded value to another.

    An owner's row reads its change as ``before → after``. ``named`` states an
    automatic choice as "Set {field} to {after}" instead, because nobody read
    that row's before and after when it was chosen.
    """
    field = destination_label(destination)
    if destination == "cover":
        return ReadableChange(
            f"Current cover {_ARROW} selected cover",
            f"Set {field} from the current image to the selected image",
        )
    before = value_text(destination, previous, limit=CHANGE_LIMIT)
    after = value_text(destination, new, limit=CHANGE_LIMIT)
    if after == ABSENT:
        # A change that ends empty reads as a clear does in the review (#1523).
        return ReadableChange(f"Cleared {field_phrase(field)}", f"Cleared {field}")
    # Kept only when the whole values read alike, not just their first
    # CHANGE_LIMIT characters: a late difference is still a change (#1281).
    if value_text(destination, previous, limit=sys.maxsize) == value_text(
        destination, new, limit=sys.maxsize
    ):
        return keep_change(destination, new)
    return ReadableChange(
        f"Set {field_phrase(field)} to {after}"
        if named
        else f"{before} {_ARROW} {after}",
        f"Set {field} from {before} to {after}",
    )


def went_back_change(
    destination: str, written: object, before: object
) -> ReadableChange:
    """State a keep that went back on the case's own write: from the written
    value to the value before it, never as a value kept (#1523)."""
    field = destination_label(destination)
    if destination == "cover":
        # Cover values are opaque image identities, as in ``set_change``.
        return ReadableChange(
            f"Written cover {_ARROW} earlier cover",
            f"Set {field} back from the written image to the earlier image",
        )
    was = value_text(destination, written, limit=CHANGE_LIMIT)
    back = value_text(destination, before, limit=CHANGE_LIMIT)
    return ReadableChange(
        f"{was} {_ARROW} {back}", f"Set {field} back from {was} to {back}"
    )


def keep_change(destination: str, value: object) -> ReadableChange:
    """State that an exact recorded value was deliberately retained."""
    field = destination_label(destination)
    if destination == "cover":
        return ReadableChange(
            "Kept the current cover", f"Kept {field} as the current image"
        )
    kept = value_text(destination, value, limit=CHANGE_LIMIT)
    if kept == ABSENT:
        return ReadableChange(
            f"Left {field_phrase(field)} unset", f"Left {field} unset"
        )
    return ReadableChange(f"Kept {kept}", f"Kept {field} as {kept}")
