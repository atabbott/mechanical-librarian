"""The upgrade notice's state after `regenerate-derived` (ADR-0108; contract S14).

Activity and Attention show the latest regeneration's notice until the owner
dismisses it, listing what every regeneration since the last dismissed one
set aside (#2195). This module names what the notice reads and the one write it
makes; the store reads it from the ledger, and C3 (#2039) words it and
places it. Nothing here is owner-visible text.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.upgrade_notice import ChangedOption


class RegenerationNoticeDismissalInvalid(MetadataReportError):
    """The dismissal names no finished latest regeneration, or has bad
    arguments;
    a storage failure stays a plain `MetadataReportError`."""

    def __init__(self) -> None:
        super().__init__("regeneration notice dismissal is invalid")


SetAsideKind = Literal["resume_closed", "description_asked", "cover_asked"]


@dataclass(frozen=True, slots=True)
class SetAsideWork:
    """One work's field the regeneration set aside (#2155): a Resume request
    it closed, or a description or cover choice the next reading asks again.
    `title` is the record's title for the work, if any; `review_case_id` is
    the work's current case, once preparation has reached it."""

    kind: SetAsideKind
    connection: str
    library: str
    item_id: str
    destination: str
    title: str | None
    review_case_id: str | None


@dataclass(frozen=True, slots=True)
class RegenerationNotice:
    """The latest regeneration and what its first new cases did with the
    owner's answers held from before it.

    `kept` counts answers carried at their book's first new case;
    `asked_again` counts those asked again there (`question_changed`,
    `target_changed`, `asked_again` or `invalid`) on a field with decision
    actions; `not_yet_checked` counts answers the record still holds from
    before the regeneration that no new case has checked yet, a Resume or a
    plan still in flight included, while a new case can still come: an
    answer stops counting once its library is no longer configured, or has
    completed a scan since the regeneration in which its work did not
    appear. Pins are never checked, so they are in no count. A cover is
    checked only if it is a choice not yet written, at its work's first
    complete comparison (#2154), so it stops counting as not yet checked
    once its library has completed a scan and its work is no longer
    preparing. `added_destinations` are the destinations a build writes for
    the first time, which a regeneration since the last dismissed one, up to
    this one, granted to each library whose consent it carried (#2184),
    sorted.
    """

    regeneration_id: int
    derived_epoch: int
    finished_at: int
    kept: int
    asked_again: int
    not_yet_checked: int
    dismissed: bool
    added_destinations: tuple[str, ...] = ()
    # What the regenerations since the last dismissed one set aside, in run
    # order and each run's order, a work two runs listed once (#2195);
    # `set_aside_total` counts them, and
    # `policy_check_settled` says one of them settled a policy check (#2155).
    set_aside: tuple[SetAsideWork, ...] = ()
    set_aside_total: int = 0
    policy_check_settled: bool = False
    # Reviewer requests preparation sent since the regeneration for a
    # question with no kept answer, retries not counted.
    reviewer_requests: int = 0
    # Writes that may have reached Audiobookshelf, which the regeneration
    # kept for their read-back (#2200); 0 for one before it counted them.
    writes_kept_for_readback: int = 0
    # What the ledger migrations of the regenerations since the last
    # dismissed one reset, each step's words in run order, a word two runs
    # name listed once (#2156).
    reset: tuple[str, ...] = ()
    # The options whose meaning a regeneration since the last dismissed one
    # changed, for a configured library whose current resolution sends them
    # to Automatic (#1347).
    changed_options: tuple[ChangedOption, ...] = ()


class RegenerationNoticeStore(Protocol):
    def read_regeneration_notice(
        self, configured: frozenset[tuple[str, str]]
    ) -> RegenerationNotice | None:
        """The latest regeneration's notice, or None before the first.
        `configured` is the (connection, library) pairs the settings name
        now."""
        ...

    def dismiss_regeneration_notice(
        self, regeneration_id: int, finished_at: int, dismissed_at: int
    ) -> bool:
        """Dismiss the latest regeneration's notice, once, which also ends
        every earlier one's; True when this call did. A regeneration that is
        not the latest, whose finish is not `finished_at` (a restored
        database ran the same id again, #2232), or not finished at
        `dismissed_at`, is refused with `RegenerationNoticeDismissalInvalid`."""
        ...


__all__ = [
    "RegenerationNotice",
    "RegenerationNoticeDismissalInvalid",
    "RegenerationNoticeStore",
    "SetAsideKind",
    "SetAsideWork",
]
