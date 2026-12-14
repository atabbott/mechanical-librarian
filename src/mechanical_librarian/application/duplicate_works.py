"""The Duplicates view's read model: works held more than once (#1342).

A copy is a current catalogue entry whose folder is seen: its library is
mounted and the service states the item's path. Its identity facts are the
catalogue's; the edition facts, running time, narrators and content digest
come only from a current report for its current file, so a copy not prepared
(an AZW3, an item needing attention, one not read yet) is compared on what
the catalogue states. Every other current entry is left out and counted. Groups are computed
on each read; nothing is stored. "Resolved since the last scan" is kept on
this instance only: the last group set it computed for each level, which a
read replaces when the groups differ, listing the earlier groups whose work
now has exactly one copy. After a restart the line is absent until the groups
change again.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from mechanical_librarian.application.review_web import _duration_seconds
from mechanical_librarian.domain.duplicate_works import (
    CopyIdentity,
    CopyKind,
    DuplicateGroup,
    WorkCopy,
    find_duplicates,
    language_name,
    title_buckets,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

ReviewDuplicatesSchemaVersion = Literal["review-duplicates-v1"]
REVIEW_DUPLICATES_SCHEMA: Final[ReviewDuplicatesSchemaVersion] = "review-duplicates-v1"
# The response bound; a library past it is answered with its first groups.
MAX_DUPLICATE_GROUPS: Final = 5_000


@dataclass(frozen=True, slots=True)
class DuplicateCandidate:
    """One compared copy: the catalogue's facts, and the facts its current
    report states when it has one."""

    connection: str
    library: str
    item_id: str
    title: str
    authors: tuple[str, ...]
    has_audio: bool
    format: str | None
    size: int | None
    added_at: int | None
    mount: str | None
    item_path: str | None
    content_digest: str | None = None
    isbn: str | None = None
    asin: str | None = None
    publisher: str | None = None
    year: str | None = None
    language: str | None = None
    narrators: tuple[str, ...] = ()
    duration: str | None = None
    tracks: int = 1
    # True only when the facts above come from a current report for the
    # copy's current file.
    read: bool = True

    @property
    def identity(self) -> CopyIdentity:
        return (self.connection, self.library, self.item_id)


@dataclass(frozen=True, slots=True)
class DuplicateCandidates:
    """The current catalogue, split three ways.

    `members` are the copies whose title shares a bucket with another's, the
    only ones that can be in a group or a pair. `alone` are the other copies,
    and `left_out` the entries nothing compares because their folder is not
    seen: no mount, or no stated path; `left_out_titles` are their titles, so
    a work one of them may still hold is not called resolved.
    """

    members: tuple[DuplicateCandidate, ...]
    alone: tuple[CopyIdentity, ...]
    left_out: tuple[CopyIdentity, ...]
    left_out_titles: tuple[str, ...] = ()


class DuplicateCandidateStore(Protocol):
    def read_duplicate_candidates(self) -> DuplicateCandidates: ...


def member_key(identity: CopyIdentity) -> str:
    return hashlib.sha256(
        json.dumps(list(identity), ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _copy(candidate: DuplicateCandidate) -> WorkCopy:
    return WorkCopy(
        candidate.identity,
        CopyKind.AUDIOBOOK if candidate.has_audio else CopyKind.EBOOK,
        candidate.title,
        candidate.authors,
        candidate.format,
        candidate.content_digest,
        candidate.isbn,
        candidate.asin,
        candidate.publisher,
        candidate.year,
        candidate.language,
        _duration_seconds(candidate.duration),
        candidate.size,
        candidate.added_at,
        candidate.read,
    )


def _format(value: str | None) -> str:
    return (value or "").upper()


class DuplicateWorks:
    """Reads the duplicates, and remembers the last groups for "Resolved"."""

    def __init__(
        self, store: DuplicateCandidateStore, mount_paths: Mapping[str, str]
    ) -> None:
        self._store = store
        self._mount_paths = dict(mount_paths)
        self._lock = threading.Lock()
        # Per level: each last group's member identities, with its work's name.
        self._kept: dict[
            WorkIdentityLevel,
            dict[frozenset[CopyIdentity], tuple[str, tuple[str, ...]]],
        ] = {}
        self._resolved: dict[WorkIdentityLevel, list[dict[str, object]]] = {}

    def _path(self, candidate: DuplicateCandidate) -> str:
        item_path = candidate.item_path or ""
        service = (
            None if candidate.mount is None else self._mount_paths.get(candidate.mount)
        )
        return item_path if service is None else posixpath.join(service, item_path)

    def _settle(
        self,
        level: WorkIdentityLevel,
        groups: tuple[DuplicateGroup, ...],
        present: set[CopyIdentity],
        unread_titles: tuple[str, ...],
    ) -> list[dict[str, object]]:
        current = {
            frozenset(member.identity for member in group.members): (
                group.members[0].title,
                group.members[0].authors,
            )
            for group in groups
        }
        with self._lock:
            kept = self._kept.get(level)
            if kept is not None and kept.keys() != current.keys():
                grouped = {identity for members in current for identity in members}
                # A copy not compared yet (a moved folder before it is
                # prepared) may still be one of this work's copies.
                unread = {
                    bucket for title in unread_titles for bucket in title_buckets(title)
                }
                self._resolved[level] = [
                    {"title": title, "authors": list(authors)}
                    for members, (title, authors) in kept.items()
                    if not members & grouped
                    and len(members & present) == 1
                    and not title_buckets(title) & unread
                ]
            if kept is None or kept.keys() != current.keys():
                self._kept[level] = current
            return list(self._resolved.get(level, ()))

    def read(
        self, level: WorkIdentityLevel, labels: Mapping[tuple[str, str], str]
    ) -> dict[str, object]:
        snapshot = self._store.read_duplicate_candidates()
        candidates = {member.identity: member for member in snapshot.members}
        finding = find_duplicates((_copy(member) for member in snapshot.members), level)
        resolved = self._settle(
            level,
            finding.groups,
            {*candidates, *snapshot.alone, *snapshot.left_out},
            snapshot.left_out_titles,
        )

        def member(copy: WorkCopy) -> dict[str, object]:
            candidate = candidates[copy.identity]
            return {
                "key": member_key(copy.identity),
                "library": candidate.library,
                "library_display_name": labels.get(
                    (candidate.connection, candidate.library), candidate.library
                ),
                "format": _format(candidate.format),
                "tracks": candidate.tracks,
                "size_bytes": candidate.size,
                "running_seconds": copy.running_seconds,
                "isbn": candidate.isbn,
                "asin": candidate.asin,
                "publisher": candidate.publisher,
                "year": candidate.year,
                "language": language_name(candidate.language),
                "narrators": list(candidate.narrators),
                "path": self._path(candidate),
                "read": candidate.read,
            }

        return {
            "schema_version": REVIEW_DUPLICATES_SCHEMA,
            "match": level.value,
            "groups": [
                {
                    "key": group.key,
                    "kind": group.kind.value,
                    "title": group.members[0].title,
                    "authors": list(group.members[0].authors),
                    "tier": group.tier.value,
                    "recommended": None
                    if group.recommended is None
                    else member_key(group.recommended.identity),
                    "reason": group.reason.value,
                    "format_reason": group.format_reason,
                    "members": [member(copy) for copy in group.members],
                }
                for group in finding.groups[:MAX_DUPLICATE_GROUPS]
            ],
            "pairs": [
                {
                    "title": pair.ebook.title,
                    "authors": list(pair.ebook.authors),
                    "formats": [
                        _format(pair.ebook.format),
                        _format(pair.audiobook.format),
                    ],
                }
                for pair in finding.pairs[:MAX_DUPLICATE_GROUPS]
            ],
            "resolved": resolved[:MAX_DUPLICATE_GROUPS],
            "left_out": len(snapshot.left_out),
        }


__all__ = [
    "MAX_DUPLICATE_GROUPS",
    "REVIEW_DUPLICATES_SCHEMA",
    "ReviewDuplicatesSchemaVersion",
    "DuplicateCandidate",
    "DuplicateCandidateStore",
    "DuplicateCandidates",
    "DuplicateWorks",
    "member_key",
]
