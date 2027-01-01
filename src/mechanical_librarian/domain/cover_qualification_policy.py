"""Public identity of the separately qualified automatic cover policy."""

from typing import Final

from mechanical_librarian.domain.audiobook_decision_qualification import (
    qualified_policy_bases,
)
from mechanical_librarian.domain.automatic_decision import QUALIFIED_POLICY_OPTIONS

COVER_ELECTION_QUALIFICATION_MANIFEST_SHA256: Final = (
    "b91ae72a8c4e55c9bfe1d514c28210e22427b57a03082d2b5d1ae0b40df7c457"
)
COVER_QUALIFIED_POLICY_OPTION: Final = "cover_order:fixed_source_order"
# The record both rule-made replacement identities share: the digest of
# docs/reference/cover-replacement-qualification-manifest-v1.json (#1418).
_REPLACEMENT_RECORD: Final = (
    "fbbe6b5c8bfed0b761fe64f82bbd08b27cf5a76ec5bd677604e6689da1fcfcf5"
)
# The identity of a measured-rule replacement of a confirmed current cover
# (ADR-0093, #1363 S6).
MEASURED_REPLACEMENT_IDENTITY: Final = (
    "cover_order:fixed_source_order:measured_replacement"
)
MEASURED_REPLACEMENT_QUALIFICATION_SHA256: str | None = _REPLACEMENT_RECORD
# The identity of a replacement of a current cover that is not
# confirmed: readable but unconfirmed, or unreadable (ADR-0094, #1362 S9). It
# can carry its own record apart from the measured one.
UNCONFIRMED_REPLACEMENT_IDENTITY: Final = (
    "cover_order:fixed_source_order:unconfirmed_replacement"
)
UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256: str | None = _REPLACEMENT_RECORD
# The actual target state each replacement identity may change.
REPLACEMENT_TARGET_STATES: Final = {
    MEASURED_REPLACEMENT_IDENTITY: "confirmed",
    UNCONFIRMED_REPLACEMENT_IDENTITY: "unknown",
}
# The identity of a switch the taste profile chose (#1372 PR 5, K1).
# One record covers a confirmed or an unconfirmed current cover; the decision
# binds the state it saw and the write checks it again. Taste never fills.
TASTE_REPLACEMENT_IDENTITY: Final = "cover_order:fixed_source_order:taste_replacement"
# docs/reference/cover-taste-replacement-qualification-manifest-v1.json (#1418).
TASTE_REPLACEMENT_QUALIFICATION_SHA256: str | None = (
    "eb4336a4f22f4dbd6698ee042bc9b2dcbe81714d8dd71ddbb4a2eee8f14de660"
)
TASTE_REPLACEMENT_TARGET_STATES: Final = frozenset({"confirmed", "unknown"})
# Every identity that parses only under its own record.
RECORDED_IDENTITIES: Final = frozenset(
    {*REPLACEMENT_TARGET_STATES, TASTE_REPLACEMENT_IDENTITY}
)
COVER_AWARE_QUALIFIED_POLICY_OPTIONS: Final = QUALIFIED_POLICY_OPTIONS | {
    COVER_QUALIFIED_POLICY_OPTION
}


def measured_replacement_record() -> str | None:
    """Return the digest of the record qualifying measured replacement, if any.

    It covers a confirmed current cover only. Read on each ask, like the
    audiobook envelope, so a record activates it without another edit.
    """
    return MEASURED_REPLACEMENT_QUALIFICATION_SHA256


def unconfirmed_replacement_record() -> str | None:
    """Return the digest of the record qualifying unconfirmed replacement, if any.

    Read on each ask, like ``measured_replacement_record``.
    """
    return UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256


def taste_replacement_record() -> str | None:
    """Return the digest of the record qualifying taste switches, if any.

    Read on each ask, like ``measured_replacement_record``.
    """
    return TASTE_REPLACEMENT_QUALIFICATION_SHA256


def replacement_record(identity: str | None) -> str | None:
    """Return the record of a recorded identity; ``None`` for any other."""
    if identity == MEASURED_REPLACEMENT_IDENTITY:
        return measured_replacement_record()
    if identity == UNCONFIRMED_REPLACEMENT_IDENTITY:
        return unconfirmed_replacement_record()
    if identity == TASTE_REPLACEMENT_IDENTITY:
        return taste_replacement_record()
    return None


def replacement_checked(*, audiobook: bool, target_state: object) -> bool:
    """Whether the replays held switches like this one.

    None changed an audiobook's confirmed cover, so neither the rules nor the
    taste profile replaces one automatically (ADR-0093's #1418 amendment).
    """
    return not (audiobook and target_state == "confirmed")


def cover_aware_qualified_policy_options() -> frozenset[str]:
    """Return every `category:option` the owner may route to Automatic now.

    An audiobook record widens this set without any other edit, so the answer
    is composed on each ask rather than frozen at import (#967).
    """
    return frozenset(COVER_AWARE_QUALIFIED_POLICY_OPTIONS) | qualified_policy_bases()
