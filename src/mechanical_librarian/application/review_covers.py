"""The Covers view: every work's cover, grouped by what it asks of the owner.

Library's Covers view (#1633, #1363) reads one bounded page of current works
under a tab. A work's group is decided by the store from persisted facts:

- ``proposal`` and ``choice``: its cover field asks for the owner, exactly as
  Library's attention reads it, as a suggested switch or an open choice;
- ``auto``: its current cover is an automatic write that the owner has not
  answered since, listed while the replaced original is still retained
  (ADR-0093, Amendment 6) or when the write filled an empty cover;
- ``chosen``: the owner chose a proposed cover over the current comparison
  and its write has not verified yet; listed only under All, its thumbnail is
  still the cover Audiobookshelf holds (#1866);
- ``kept``: the current cover stays and other covers can still be chosen;
- ``none``: there is only the one cover.

Decisions are not made here: each goes through the work's existing decision
command, so this module only reads. A page names covers by preview only.

Calibration (#1372 PR 3) reads up to 25 works the owner can pick a cover for
while no taste profile exists. The set is computed on each read and never
stored.
"""

from __future__ import annotations

import base64
import json
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final, Literal, Protocol
from urllib.parse import urlencode

from mechanical_librarian.application.review_web import (
    _PREVIEW_DIGEST,
    ReviewWebError,
    _cursor_binding,
    _report_authors,
    _report_facts,
    _review_search,
    history_cover_choice,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    SCHEMA_VERSION as COVER_AUTOMATIC_DECISION_SCHEMA,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    CoverAutomaticDecision,
)
from mechanical_librarian.domain.cover_rules import STAGE_REASONS
from mechanical_librarian.domain.human_decision import (
    HumanDecision,
    HumanDecisionError,
)
from mechanical_librarian.domain.review_browse import LibraryReportFacts

# v2: a suggestion carries the taste judge's strength beside the measured
# rule's reason, either of which may be absent (#1372 PR 4b).
# v3: a switch names the taste profile version and rules that made it, or
# null for a measured switch or fill (#1372 PR 5, K10).
# v4: a page names its number, the search it holds and a cursor back to the
# page before (#2194).
# v5: a page reads under Switched's Show, and a Switched page names Show's
# options over the whole tab (#2383).
ReviewCoversSchemaVersion = Literal["review-covers-v5"]
REVIEW_COVERS_SCHEMA: Final[ReviewCoversSchemaVersion] = "review-covers-v5"
ReviewCoverCalibrationSchemaVersion = Literal["review-cover-calibration-v3"]
REVIEW_COVER_CALIBRATION_SCHEMA: Final[ReviewCoverCalibrationSchemaVersion] = (
    "review-cover-calibration-v3"
)
CoverView = Literal["decide", "kept", "switched", "all"]
TasteStrength = Literal["strong", "likely"]
CoverGroup = Literal["proposal", "choice", "kept", "chosen", "auto", "none"]
COVER_VIEWS: tuple[CoverView, ...] = ("decide", "kept", "switched", "all")
COVER_GROUPS: tuple[CoverGroup, ...] = (
    "proposal",
    "choice",
    "kept",
    "chosen",
    "auto",
    "none",
)
# Pages of 25 works, as Works shows, and 50 covers under All's wall (#2194).
COVER_PAGE_SIZE: dict[CoverView, int] = {
    "decide": 25,
    "kept": 25,
    "switched": 25,
    "all": 50,
}
# One calibration session's picks (#1372 S3), and how many of them may share
# a first author, or a series.
CALIBRATION_SIZE = 25
_CALIBRATION_SHARE = 2
# A row's place in its tab's order, as the store sorts it: decide by
# (choice, taste rank, title, item, case), kept and all by (title, item, case), switched
# by (verified at, listing sequence, plan), newest first. A page resumes after
# the last row's key, so a decision on an earlier page never shifts the next
# one (#1633 review B1).
CoverKey = tuple[int | str, ...]
_KEY_TYPES: dict[CoverView, tuple[type, ...]] = {
    "decide": (int, int, str, str, str),
    "kept": (str, str, str),
    "switched": (int, int, str),
    "all": (str, str, str),
}
_CASE_ID = re.compile(r"review_case_[0-9a-f]{64}")
_CONSIDERATION_ID = re.compile(r"cover_consideration_[0-9a-f]{64}")
_DECISION_ID = re.compile(r"(human|automatic)_decision_[0-9a-f]{64}")
# Switched's Show: one taste profile version, or one recorded reason (#2383).
_SHOW_VERSION = re.compile(r"taste-([1-9][0-9]{0,8})")
_SHOW_LIMIT = 64
# Show lists at most the newest 100 taste profile versions.
SHOW_VERSIONS_LIMIT = 100
# The largest key a cursor carries: a title key prefix of 256 code points
# (4 UTF-8 bytes each, doubled for JSON escapes), an item id of up to 512
# bytes (doubled), a case id, the binding and the integers: under 3,400
# bytes, under 4,600 characters of base64. The route accepts the same.
_CURSOR_LIMIT = 6144


@dataclass(frozen=True, slots=True)
class SwitchCover:
    """A cover one automatic switch names by preview: its retained original,
    or the cover it put in place."""

    plan_id: str
    preview_digest: str
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class SwitchTaste:
    """The taste profile version a switch was made under, and the rules its
    verdict cited, each as (number, section, text) in that version."""

    version: int
    rules: tuple[tuple[int, str, str], ...]


@dataclass(frozen=True, slots=True)
class PutBack:
    """The owner's Put back of a listed switch: its write's state and failure.

    Both are the field effect's own closed values, so a Put back the target
    refused because its cover changed reads ``stale`` and ``target_changed``.
    """

    state: str
    failure: str | None


@dataclass(frozen=True, slots=True)
class CoverRow:
    review_case_id: str
    report_document: str
    group: CoverGroup
    # Whether the cover field offers the owner a choice at all.
    choosable: bool
    # When the automatic write was verified, for an ``auto`` row only.
    switched_at: int | None
    # An automatic fill replaced nothing; a replacement names its original.
    filled: bool
    replaced: SwitchCover | None
    # The cover the automatic write put in place, for an ``auto`` row: the
    # report keeps its pre-write cover until the next scan.
    replacement: SwitchCover | None
    key: CoverKey
    put_back: PutBack | None = None
    # Whether the work's current comparison offers the original, so Put back
    # can be recorded now (#1363).
    put_back_offered: bool = False
    # The measured rule's reason an automatic switch recorded, and the edition
    # language that reason names; a fill has neither (#1363).
    switch_reason: str | None = None
    switch_language: str | None = None
    # Why the measured rules suggest switching this cover, for a suggestion.
    suggestion_reason: str | None = None
    # Why the measured rules hold this cover's switch, for a hold.
    hold_reason: str | None = None
    # The taste judge's suggestion, for a suggestion it made (J8).
    taste_strength: TasteStrength | None = None
    # The taste profile behind an automatic switch, for a taste switch only.
    switch_taste: SwitchTaste | None = None


@dataclass(frozen=True, slots=True)
class CalibrationRow:
    """A work calibration may offer, with the report facts its caps count,
    read by the store so a report is parsed only for a work that is kept."""

    row: CoverRow
    first_author: str | None
    series: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CoverPageSnapshot:
    rows: tuple[CoverRow, ...]
    counts: dict[CoverView, int]
    # The tab's works matching the search before this page, and in all.
    before: int = 0
    matched: int = 0
    # Switched's Show options over the whole tab, whatever the search and
    # Show: its taste profile versions, newest first, and each recorded
    # reason with the media kind of its newest switch (#2383).
    show_versions: tuple[int, ...] = ()
    show_reasons: tuple[tuple[str, str], ...] = ()


class CoverBrowseStore(Protocol):
    def read_review_covers(
        self,
        view: CoverView,
        limit: int,
        after: CoverKey | None,
        review_case_id: str | None = None,
        *,
        before: CoverKey | None = None,
        search: str | None = None,
        show: int | str | None = None,
    ) -> CoverPageSnapshot: ...
    def read_switch_cover_previews(self, plan_id: str) -> frozenset[str]: ...
    def read_earlier_cover_choice_preview(self, review_case_id: str) -> str | None: ...
    def read_history_cover_choice(
        self, review_case_id: str, consideration_id: str, decision_id: str
    ) -> tuple[str, str, str] | None: ...
    def read_cover_calibration(self) -> tuple[CalibrationRow, ...]: ...


def _preview(
    path: str, query: dict[str, str], preview: str, width: int, height: int
) -> dict[str, object]:
    return {
        "height": height,
        "preview_sha256": preview,
        "url": path + "?" + urlencode({**query, "preview": preview}),
        "width": width,
    }


def _cover_item(
    row: CoverRow, report: LibraryReportFacts | None = None
) -> dict[str, object]:
    if report is None:
        report = _report_facts(row.report_document)
    target = report.target
    identity = {
        "connection": target.connection,
        "library": target.library,
        "item": target.item,
    }
    switched = None
    # An automatic write's Now is the cover it verified, until a scan
    # republishes the work with it.
    now = row.replacement if row.group == "auto" else None
    cover = (
        _preview(
            "/api/v1/covers/replaced",
            {"plan": now.plan_id},
            now.preview_digest,
            now.width,
            now.height,
        )
        if now is not None
        else None
        if report.cover is None
        else _preview(
            "/api/v1/library/cover",
            identity,
            report.cover.preview_digest,
            report.cover.width,
            report.cover.height,
        )
    )
    if row.group == "auto":
        if row.switched_at is None:
            raise ReviewWebError("unavailable")
        replaced = row.replaced
        switched = {
            "at": row.switched_at,
            # A fill replaced nothing, so it has no Before (#1363 Q6). A
            # replacement whose preview cannot be found shows it unavailable.
            "before": None
            if replaced is None
            else _preview(
                "/api/v1/covers/replaced",
                {"plan": replaced.plan_id},
                replaced.preview_digest,
                replaced.width,
                replaced.height,
            ),
            "filled": row.filled,
            "put_back": None
            if row.put_back is None
            else {"failure": row.put_back.failure, "state": row.put_back.state},
            "put_back_offered": row.put_back_offered,
            "reason": row.switch_reason,
            "language": row.switch_language,
            "taste": None
            if row.switch_taste is None
            else {
                "version": row.switch_taste.version,
                "rules": [
                    {"number": number, "section": section, "text": text}
                    for number, section, text in row.switch_taste.rules
                ],
            },
        }
    return {
        "authors": _report_authors(target),
        "choosable": row.choosable,
        "cover": cover,
        "group": row.group,
        "media_kind": report.file.format,
        "review_case_id": row.review_case_id,
        "hold": None if row.hold_reason is None else {"reason": row.hold_reason},
        "suggestion": None
        if row.suggestion_reason is None and row.taste_strength is None
        else {
            "reason": row.suggestion_reason,
            "taste": None
            if row.taste_strength is None
            else {"strength": row.taste_strength},
        },
        "switched": switched,
        "title": target.current_title or "Untitled",
        "unreadable_cover": cover is None and report.cover_unreadable,
    }


CoverDirection = Literal["after", "before"]


def _cover_binding(view: CoverView, query: str | None, show: str | None) -> str:
    """A cursor's tab, search and Show. With no Show it is the binding cursors
    carried before Show read on the server, so those still read (#2383)."""
    return _cursor_binding("covers", view if show is None else f"{view}:{show}", query)


def _encode_cover_cursor(
    key: CoverKey,
    view: CoverView,
    query: str | None,
    show: str | None,
    direction: CoverDirection,
) -> str:
    payload = json.dumps(
        [_cover_binding(view, query, show), direction, *key],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    cursor = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    if len(cursor) > _CURSOR_LIMIT:
        raise ReviewWebError("unavailable")
    return cursor


def _decode_cover_cursor(
    cursor: str | None, view: CoverView, query: str | None, show: str | None
) -> tuple[CoverDirection, CoverKey] | None:
    """A cursor's direction and row key. A cursor is bound to its tab, search
    and Show, so one minted under another search or Show is refused."""
    if cursor is None:
        return None
    try:
        if (
            type(cursor) is not str
            or not 1 <= len(cursor) <= _CURSOR_LIMIT
            or cursor.strip() != cursor
        ):
            raise ValueError
        raw = json.loads(
            base64.b64decode(
                cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True
            ).decode("utf-8")
        )
        types = _KEY_TYPES[view]
        if (
            type(raw) is not list
            or len(raw) != len(types) + 2
            or raw[0] != _cover_binding(view, query, show)
            or raw[1] not in ("after", "before")
            or any(
                type(value) is not kind
                for value, kind in zip(raw[2:], types, strict=True)
            )
        ):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        raise ReviewWebError("request") from None
    return raw[1], tuple(raw[2:])


def _switch_show(show: object) -> int | str:
    """Switched's Show as the store reads it: a taste profile version's
    number, or a reason a switch records (#2383)."""
    if type(show) is not str or len(show) > _SHOW_LIMIT:
        raise ReviewWebError("request")
    version = _SHOW_VERSION.fullmatch(show)
    if version is not None:
        return int(version.group(1))
    if show not in STAGE_REASONS:
        raise ReviewWebError("request")
    return show


def cover_page(
    store: CoverBrowseStore,
    view: str,
    cursor: str | None,
    cover: str | None = None,
    *,
    query: str | None = None,
    show: str | None = None,
) -> dict[str, object]:
    """One page of a Covers tab, with every tab's count.

    ``cover`` reads only that book under the tab, so a link to a book past
    the first page opens it on its own; it takes no cursor, search or Show.
    ``query`` keeps the works whose title or an author holds it, and
    Switched's ``show`` the switches made under one taste profile version
    (``taste-<n>``) or recording one reason (#2383). A page names its number
    and the cursors to the pages either side (#2194); a Switched page also
    names Show's options over the whole tab.
    """
    if view not in COVER_VIEWS:
        raise ReviewWebError("request")
    search = _review_search(query)
    if cover is not None and (
        cursor is not None
        or search is not None
        or show is not None
        or type(cover) is not str
        or not _CASE_ID.fullmatch(cover)
    ):
        raise ReviewWebError("request")
    if show is not None and view != "switched":
        raise ReviewWebError("request")
    shown = None if show is None else _switch_show(show)
    size = COVER_PAGE_SIZE[view]
    decoded = _decode_cover_cursor(cursor, view, search, show)
    direction, key = decoded if decoded is not None else ("after", None)
    try:
        snapshot = store.read_review_covers(
            view,
            size,
            key if direction == "after" else None,
            cover,
            before=key if direction == "before" else None,
            search=search,
            show=shown,
        )
        if direction == "before" and not snapshot.rows:
            # Every work before this page has left the tab since: Previous
            # starts again from the first page rather than an empty one.
            snapshot = store.read_review_covers(
                view, size, None, None, search=search, show=shown
            )
        page = snapshot.rows[:size]
        items = [_cover_item(row) for row in page]
    except ReviewWebError:
        raise
    except Exception as error:
        # The store is bound by composition and declares no error type; a page
        # this view cannot render fails whole rather than dropping a work.
        raise ReviewWebError("unavailable") from error
    # One book read on its own sits on no page of the tab.
    paged = cover is None
    return {
        "counts": dict(snapshot.counts),
        "items": items,
        "next_cursor": _encode_cover_cursor(page[-1].key, view, search, show, "after")
        if paged and page and snapshot.matched - snapshot.before - len(page) > 0
        else None,
        # The page holding the works before this one; after decisions it may
        # hold fewer than a page (#1633 B1 keeps Next from skipping).
        "page": math.ceil(snapshot.before / size) + 1 if paged else 1,
        "previous_cursor": _encode_cover_cursor(
            page[0].key, view, search, show, "before"
        )
        if paged and page and snapshot.before > 0
        else None,
        "query": search,
        "schema_version": REVIEW_COVERS_SCHEMA,
        "show_options": {
            "reasons": [
                {"media_kind": media_kind, "reason": reason}
                for reason, media_kind in snapshot.show_reasons
            ],
            "versions": list(snapshot.show_versions[:SHOW_VERSIONS_LIMIT]),
        }
        if view == "switched" and paged
        else None,
        "view": view,
    }


def select_calibration(
    rows: Iterable[CalibrationRow],
) -> list[tuple[CoverRow, LibraryReportFacts]]:
    """Walk the store's order and keep a work unless two kept works already
    share its first author, or one of its series (#1372 S3).

    Names are compared case-folded. A work with no author or no series has no
    cap on that fact. The store leaves out a work whose current cover could
    not be read, so a report is read only for a work the caps keep, and at
    most 25 are read.
    """
    kept: list[tuple[CoverRow, LibraryReportFacts]] = []
    authors: dict[str, int] = {}
    series: dict[str, int] = {}
    for candidate in rows:
        if len(kept) == CALIBRATION_SIZE:
            break
        author = (
            None
            if candidate.first_author is None
            else candidate.first_author.casefold()
        )
        names = {name.casefold() for name in candidate.series}
        if (author is not None and authors.get(author, 0) >= _CALIBRATION_SHARE) or any(
            series.get(name, 0) >= _CALIBRATION_SHARE for name in names
        ):
            continue
        report = _report_facts(candidate.row.report_document)
        if author is not None:
            authors[author] = authors.get(author, 0) + 1
        for name in names:
            series[name] = series.get(name, 0) + 1
        kept.append((candidate.row, report))
    return kept


def cover_calibration(store: CoverBrowseStore) -> dict[str, object]:
    """The works calibration offers now, at most 25, in the order to pick."""
    try:
        items = [
            _cover_item(row, report)
            for row, report in select_calibration(store.read_cover_calibration())
        ]
    except ReviewWebError:
        raise
    except Exception as error:
        # As a page: the store declares no error type, and a set this view
        # cannot render fails whole.
        raise ReviewWebError("unavailable") from error
    return {"items": items, "schema_version": REVIEW_COVER_CALIBRATION_SCHEMA}


def replaced_cover_preview(store: CoverBrowseStore, plan: str, preview: str) -> str:
    """Name a preview a Switched row shows: Before or Now of one switch.

    Before is the listed original, only while its copy is retained; Now is
    the cover the verified automatic write put in place. A released or
    unlisted switch, another plan's preview or a guessed digest is missing,
    so the route serves nothing a Switched row could not show.
    """
    if (
        type(plan) is not str
        or not plan.startswith("effect_plan_")
        or len(plan) != 76
        or _PREVIEW_DIGEST.fullmatch(plan.removeprefix("effect_plan_")) is None
        or type(preview) is not str
        or _PREVIEW_DIGEST.fullmatch(preview) is None
    ):
        raise ReviewWebError("missing")
    try:
        bound = store.read_switch_cover_previews(plan)
    except Exception as error:
        raise ReviewWebError("unavailable") from error
    if preview not in bound:
        raise ReviewWebError("missing")
    return preview


def earlier_choice_preview(store: CoverBrowseStore, review_case: str) -> str:
    """Name the preview of the earlier cover choice a case asks again.

    The request names only the case: the store finds the record's cover
    answer the case asks again, unwritten, and the preview its own selection
    names (#2154, Q2 B). A case that asks no cover again, one not current, a
    written answer, a choice that kept no preview or a guessed id is missing,
    as on the other cover routes.
    """
    if (
        type(review_case) is not str
        or not review_case.startswith("review_case_")
        or len(review_case) != 76
        or _PREVIEW_DIGEST.fullmatch(review_case.removeprefix("review_case_")) is None
    ):
        raise ReviewWebError("missing")
    try:
        preview = store.read_earlier_cover_choice_preview(review_case)
    except Exception as error:
        raise ReviewWebError("unavailable") from error
    if preview is None or _PREVIEW_DIGEST.fullmatch(preview) is None:
        raise ReviewWebError("missing")
    return preview


def history_choice_preview(
    store: CoverBrowseStore, review_case: str, consideration: str, decision: str
) -> str:
    """Name the preview of the cover one History entry chose or kept.

    The store finds the current case's chosen or kept event with this
    comparison and decision, and `history_cover_choice`, the rule
    History names its picture by, picks the candidate (#2276). Anything
    History shows no picture for, or a guessed id, is missing.
    """
    if not all(
        type(value) is str and pattern.fullmatch(value) is not None
        for value, pattern in (
            (review_case, _CASE_ID),
            (consideration, _CONSIDERATION_ID),
            (decision, _DECISION_ID),
        )
    ):
        raise ReviewWebError("missing")
    try:
        row = store.read_history_cover_choice(review_case, consideration, decision)
    except Exception as error:
        raise ReviewWebError("unavailable") from error
    if row is None:
        raise ReviewWebError("missing")
    kind, consideration_document, decision_document = row
    choice: tuple[str | None, object, str | None]
    try:
        candidates = json.loads(consideration_document)["candidates"]
        if (
            json.loads(decision_document).get("schema_version")
            == COVER_AUTOMATIC_DECISION_SCHEMA
        ):
            automatic = CoverAutomaticDecision.from_json(decision_document)
            choice = (None, automatic.artifact_id, automatic.candidate_reference)
        else:
            try:
                owner = HumanDecision.from_json(decision_document)
            except HumanDecisionError:
                # History joins no decision it cannot read.
                raise ReviewWebError("missing") from None
            if owner.destination != "cover":
                raise ReviewWebError("missing")
            choice = (owner.outcome, (owner.selected_value or {}).get("value"), None)
    except ReviewWebError:
        raise
    except Exception as error:
        # Evidence History could not read either.
        raise ReviewWebError("unavailable") from error
    preview = history_cover_choice(candidates, kind, *choice)
    if preview is None:
        raise ReviewWebError("missing")
    return preview
