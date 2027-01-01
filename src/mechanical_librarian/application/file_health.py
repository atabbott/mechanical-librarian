"""The File health view's read model: works with something wrong with their
files (#1343).

A work is listed once, for what the newest reading of its files says: the
preparation that stopped on them, else why the catalogue leaves them
unprepared, else the media-health statements its current report supports. The
kinds still awaiting the owner's qualification are listed here; a work's own
Media health leaves them out. The view states what is true now and stores
nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from mechanical_librarian.application.review_web import (
    ReviewWebError,
    _configured_recovery,
    _failure_guidance,
    library_work_id,
)
from mechanical_librarian.domain.audio_health import (
    AudioHealthKind,
    AudioHealthObservation,
)
from mechanical_librarian.domain.kindle_inspection import EBOOK_ENCRYPTED
from mechanical_librarian.domain.search_fold import search_fold

ReviewFileHealthSchemaVersion = Literal["review-file-health-v2"]
REVIEW_FILE_HEALTH_SCHEMA: Final[ReviewFileHealthSchemaVersion] = (
    "review-file-health-v2"
)
FILE_HEALTH_PAGE_SIZE: Final = 50
MAX_FILE_HEALTH_AUTHORS: Final = 32
# The failures that are about the files. A preparation that ran out of time, or
# an item whose details did not read, says nothing about them.
STOPPED_KINDS: Final = (
    "unsupported_media",
    "unreadable_media",
    "parser_refused",
    "multi_file_budget_exceeded",
    "item_no_media",
)
# Every reason the catalogue keeps but `too_many_audio_files`, whose work fails
# as `multi_file_budget_exceeded`.
EXCLUDED_KINDS: Final = (
    "format_not_prepared",
    "files_not_located",
    "ebook_shape_not_prepared",
    "several_ebook_files",
    "title_unreadable",
)
FILE_HEALTH_KINDS: Final = (
    *(kind.value for kind in AudioHealthKind),
    EBOOK_ENCRYPTED,
    *STOPPED_KINDS,
    *EXCLUDED_KINDS,
)

Labels = Mapping[tuple[str, str], str]


@dataclass(frozen=True, slots=True)
class FileHealthWork:
    """One listed work. Exactly one of `observations`, `encrypted`, `stopped`
    and `excluded` says what is wrong."""

    connection: str
    library: str
    item_id: str
    title: str
    authors: tuple[str, ...]
    # Whether Library lists a report for the work, and its case when it has one.
    reported: bool
    review_case_id: str | None
    observations: tuple[AudioHealthObservation, ...] = ()
    # The prepared ebook's header declares encryption (#2845).
    encrypted: bool = False
    # The failed preparation's work id, status and cause.
    stopped: tuple[str, str, str | None] | None = None
    # The catalogue's reason, the item's format where the entry states one, and
    # whether it is an audiobook.
    excluded: tuple[str, str | None, bool] | None = None


@dataclass(frozen=True, slots=True)
class FileHealthPage:
    # Works per kind, over every listed work whatever the filter.
    counts: Mapping[str, int]
    works: int
    # Works the filter keeps, and this page of them.
    total: int
    items: tuple[FileHealthWork, ...]


class FileHealthStore(Protocol):
    def read_file_health(
        self,
        libraries: tuple[tuple[str, str, str], ...] | None,
        kind: str | None,
        limit: int,
        offset: int,
        search: str | None = None,
        library: str | None = None,
    ) -> FileHealthPage: ...


def _link(work: FileHealthWork) -> dict[str, str] | None:
    """The Works search that opens the work's row; None when it has none."""
    if work.review_case_id is not None:
        return {"key": "preview", "value": work.review_case_id}
    if work.reported:
        return {
            "key": "work",
            "value": library_work_id(work.connection, work.library, work.item_id),
        }
    if work.stopped is not None:
        return {"key": "work", "value": work.stopped[0]}
    return None


def _preparation(
    work: FileHealthWork, configured: frozenset[tuple[str, str]] | None
) -> dict[str, str] | None:
    if work.stopped is None:
        return None
    _, status, root = work.stopped
    guidance = _failure_guidance(status, root)
    if guidance is None:
        raise ReviewWebError("unavailable")
    reason, recovery = guidance
    return {
        "status": status,
        "reason": reason,
        "recovery": _configured_recovery(
            recovery, work.connection, work.library, configured
        ),
    }


def read_file_health(
    store: FileHealthStore,
    labels: Labels | None,
    kind: str | None,
    page: int,
    search: str | None = None,
    library: str | None = None,
) -> dict[str, object]:
    """One page of the works, under the counts of all of them.

    `labels` names the configured libraries, the only ones listed; None when no
    settings name any, which lists every library under its own name.
    """
    read = store.read_file_health(
        None
        if labels is None
        else tuple((*key, labels[key]) for key in sorted(labels)),
        kind,
        FILE_HEALTH_PAGE_SIZE,
        (page - 1) * FILE_HEALTH_PAGE_SIZE,
        " ".join(search_fold(search or "").split()) or None,
        library,
    )
    configured = None if labels is None else frozenset(labels)
    return {
        "schema_version": REVIEW_FILE_HEALTH_SCHEMA,
        "counts": [
            {"kind": value, "works": read.counts[value]}
            for value in FILE_HEALTH_KINDS
            if value in read.counts
        ],
        "works": read.works,
        "total": read.total,
        "page": page,
        "items": [
            {
                "connection": work.connection,
                "library": work.library,
                "library_display_name": (labels or {}).get(
                    (work.connection, work.library), work.library
                ),
                "item": work.item_id,
                "title": work.title,
                "authors": list(work.authors[:MAX_FILE_HEALTH_AUTHORS]),
                "link": _link(work),
                "media_health": [value.to_data() for value in work.observations],
                "ebook_encrypted": work.encrypted,
                "preparation": _preparation(work, configured),
                "excluded": None
                if work.excluded is None
                else {
                    "reason": work.excluded[0],
                    "format": work.excluded[1],
                    "audiobook": work.excluded[2],
                },
            }
            for work in read.items
        ],
    }


__all__ = [
    "EXCLUDED_KINDS",
    "FILE_HEALTH_KINDS",
    "REVIEW_FILE_HEALTH_SCHEMA",
    "STOPPED_KINDS",
    "FileHealthPage",
    "FileHealthStore",
    "FileHealthWork",
    "ReviewFileHealthSchemaVersion",
    "read_file_health",
]
