"""The owner's notice after an upgrade regenerated the derived rows (#2039).

ADR-0108: Activity and Attention show the latest regeneration's notice,
counting the owner's answers that were kept and those asked again, listing
what every regeneration since the last dismissed notice set aside (#2155,
#2195), and naming the fields the new build writes
for the first time (#2184), what its ledger migrations reset (#2156) and the
options whose meaning it changed (#1347), until the owner dismisses it. The
regeneration, what it set aside and its dismissal are recorded in the ledger
(#2040, `RegenerationNoticeStore`); this module holds only the notice the
browser is shown from that read.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

# v5: what the upgrades' ledger migrations reset (#2156). v6: the options
# whose meaning an upgrade changed (#1347).
UpgradeNoticeSchemaVersion = Literal["upgrade-notice-v6"]
UPGRADE_NOTICE_SCHEMA: Final[UpgradeNoticeSchemaVersion] = "upgrade-notice-v6"
# The closed names of an option whose meaning an upgrade changed:
# `genres_add_tidies` is Add missing values for genres, now Tidy and add,
# which also renames and removes genres through the genre list (#1347).
ChangedOption = Literal["genres_add_tidies"]
# What the owner reads for a reset (#2156): a ledger migration chain names at
# most 16 words in all, each a line of at most 200 characters, never blank.
RESET_WORDS_MAX: Final = 16
RESET_WORD_CHARACTERS_MAX: Final = 200


@dataclass(frozen=True, slots=True)
class SetAsideItem:
    """One work's field the upgrade set aside: `kind` is `resume_closed`,
    `description_asked` or `cover_asked`; `title` is the record's title for
    the work, and `review_case_id` its current case, each None when there is
    none yet."""

    kind: str
    connection: str
    library: str
    item_id: str
    destination: str
    title: str | None
    review_case_id: str | None

    def to_data(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "connection": self.connection,
            "library": self.library,
            "item_id": self.item_id,
            "destination": self.destination,
            "title": self.title,
            "review_case_id": self.review_case_id,
        }


@dataclass(frozen=True, slots=True)
class UpgradeNotice:
    """What the browser is shown: nothing once dismissed.

    `regeneration_id` is the run's ledger id and finish second in decimal,
    `<id>-<finished_at>`, as the dismissal's path names it: a restored
    database can give a later run an earlier one's id (#2232); `preparing` says review preparation is running
    now, so the counts are so far. `not_yet_checked` counts the answers no
    new case has checked yet, so an idle notice that still has some says
    no total. `set_aside` lists everything the upgrade set aside, in order,
    and `set_aside_total` counts it; `policy_check_settled` says it settled a
    policy check; `reviewer_requests` counts the questions preparation has
    sent the reviewer since, with no kept answer (#2155).
    `writes_kept_for_readback` counts the writes Audiobookshelf may have
    received just before the upgrade, each read back when the server
    started (#2200).
    `added_destinations` names the fields a build since the last dismissed
    notice writes for the first time in each library with write permission.
    `restore_point_kept` says the restore point still holds the copy this
    upgrade took before it changed the database (#2195).
    `reset` lists, in the build's own words, what the ledger migrations of
    the upgrades since the last dismissed notice reset (#2156).
    `changed_options` names the options whose meaning an upgrade since the
    last dismissed notice changed, for a library that uses them (#1347).
    """

    regeneration_id: str
    preparing: bool
    kept: int
    asked_again: int
    not_yet_checked: int
    set_aside: tuple[SetAsideItem, ...] = ()
    set_aside_total: int = 0
    policy_check_settled: bool = False
    reviewer_requests: int = 0
    writes_kept_for_readback: int = 0
    added_destinations: tuple[str, ...] = ()
    restore_point_kept: bool = False
    reset: tuple[str, ...] = ()
    changed_options: tuple[ChangedOption, ...] = ()

    def to_data(self) -> dict[str, object]:
        return {
            "regeneration_id": self.regeneration_id,
            "preparing": self.preparing,
            "kept": self.kept,
            "asked_again": self.asked_again,
            "not_yet_checked": self.not_yet_checked,
            "set_aside": [item.to_data() for item in self.set_aside],
            "set_aside_total": self.set_aside_total,
            "policy_check_settled": self.policy_check_settled,
            "reviewer_requests": self.reviewer_requests,
            "writes_kept_for_readback": self.writes_kept_for_readback,
            "added_destinations": list(self.added_destinations),
            "restore_point_kept": self.restore_point_kept,
            "reset": list(self.reset),
            "changed_options": list(self.changed_options),
        }
