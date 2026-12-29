"""The Duplicates view's read model: works held more than once (#1342), and
the files that hold a work's bytes without being a work (#1344).

A copy is a current catalogue entry whose folder is seen: its library is
mounted and the service states the item's path. Its identity facts are the
catalogue's; the edition facts, running time, narrators and content digest
come only from a current report for its current file, so a copy not prepared
(a PDF, an item needing attention, one not read yet) is compared on what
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
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from mechanical_librarian.application.catalogue import CatalogueError
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_web import _duration_seconds
from mechanical_librarian.application.same_file import (
    NO_CENSUS,
    NO_SAME_FILES,
    FileCopy,
    SameFiles,
)
from mechanical_librarian.domain.duplicate_works import (
    CopyIdentity,
    CopyKind,
    DuplicateGroup,
    WorkCopy,
    find_duplicates,
    language_name,
    title_buckets,
    with_file_copies,
)
from mechanical_librarian.domain.evidence_bounds import has_forbidden_codepoints
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

ReviewDuplicatesSchemaVersion = Literal["review-duplicates-v2"]
REVIEW_DUPLICATES_SCHEMA: Final[ReviewDuplicatesSchemaVersion] = "review-duplicates-v2"
# Why an item is not prepared when its folder holds several books (#1344).
_SEVERAL_BOOKS: Final = "several_ebook_files"
# The response bound; a library past it is answered with its first groups.
MAX_DUPLICATE_GROUPS: Final = 5_000
# The files not a work shown in one group, well under the wire's member bound;
# the answer says how many more there are (#1344).
MAX_FILE_COPIES: Final = 50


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
    # Why the item is not prepared, and its main file relative to the mount
    # (#1344): a folder of several books is never offered to move whole.
    excluded: str | None = None
    file_path: str | None = None

    @property
    def identity(self) -> CopyIdentity:
        return (self.connection, self.library, self.item_id)


@dataclass(frozen=True, slots=True)
class DuplicateCandidates:
    """The current catalogue, split three ways.

    `members` are the copies whose title shares a bucket with another's, the
    only ones that can be in a group or a pair. `alone` are the other copies,
    and `left_out` the entries nothing compares because their folder is not
    seen: no mount, or no stated path; `left_out_titles` are their titles and
    those of `no_main_file`, so a work one of them may still hold is not
    called resolved.
    """

    members: tuple[DuplicateCandidate, ...]
    alone: tuple[CopyIdentity, ...]
    left_out: tuple[CopyIdentity, ...]
    left_out_titles: tuple[str, ...] = ()
    # Items holding several books, none of them the main file: there is no
    # one file to offer and the folder is never offered (#1344).
    no_main_file: tuple[CopyIdentity, ...] = ()


class DuplicateCandidateStore(Protocol):
    def read_duplicate_candidates(
        self, also: frozenset[CopyIdentity] = ...
    ) -> DuplicateCandidates: ...


def member_key(identity: CopyIdentity) -> str:
    return hashlib.sha256(
        json.dumps(list(identity), ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def _file_identity(copy: FileCopy) -> CopyIdentity:
    # Never a catalogue entry's: an entry's connection is never empty.
    return ("", copy.mount, copy.path.hex())


def _shown(path: bytes) -> str:
    """A path as text, with U+FFFD for what cannot be read or shown safely."""
    text = path.decode(errors="replace")
    return "".join(
        "\N{REPLACEMENT CHARACTER}"
        if has_forbidden_codepoints(character)
        else character
        for character in text
    )


def _copy(candidate: DuplicateCandidate, file_key: str | None = None) -> WorkCopy:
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
        file_key,
    )


def _key(evidence: SameFiles, identity: CopyIdentity) -> str | None:
    content = evidence.items.get(identity)
    return None if content is None else content.key


def _format(value: str | None) -> str:
    return (value or "").upper()


type _Groups = dict[frozenset[CopyIdentity], tuple[str, tuple[str, ...]]]


class DuplicateWorks:
    """Reads the duplicates, and remembers the last groups for "Resolved"."""

    def __init__(
        self,
        store: DuplicateCandidateStore,
        mount_paths: Mapping[str, str],
        same_files: Callable[[], SameFiles] | None = None,
    ) -> None:
        self._store = store
        self._mount_paths = dict(mount_paths)
        self._same_files = same_files
        self._lock = threading.Lock()
        # Per level: each last group's member identities, with its work's name,
        # and the groups those replaced, checked again on every read.
        self._kept: dict[WorkIdentityLevel, _Groups] = {}
        self._replaced: dict[WorkIdentityLevel, _Groups] = {}

    def _path(self, candidate: DuplicateCandidate) -> str:
        item_path = candidate.item_path or ""
        if candidate.excluded == _SEVERAL_BOOKS and candidate.file_path:
            # Its folder holds other books: the file is offered, not the folder.
            item_path = candidate.file_path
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
            if kept is None or kept.keys() != current.keys():
                self._kept[level] = current
                self._replaced[level] = kept or {}
            replaced = self._replaced[level]
        grouped = {identity for members in current for identity in members}
        # A copy not compared yet (a moved folder before it is prepared) may
        # still be one of this work's copies. It can come and go while the
        # groups stay the same, and so can the work's last copy (#2813).
        unread = {bucket for title in unread_titles for bucket in title_buckets(title)}
        return [
            {"title": title, "authors": list(authors)}
            for members, (title, authors) in replaced.items()
            if not members & grouped
            and len(members & present) == 1
            and not title_buckets(title) & unread
        ]

    def _evidence(self) -> SameFiles | None:
        """What the census proved; None when it can't be read, so the view
        still compares works on what the catalogue states."""
        if self._same_files is None:
            return NO_CENSUS
        try:
            return self._same_files()
        except (MetadataReportError, CatalogueError):
            return None

    def read(
        self, level: WorkIdentityLevel, labels: Mapping[tuple[str, str], str]
    ) -> dict[str, object]:
        read_evidence = self._evidence()
        evidence = NO_SAME_FILES if read_evidence is None else read_evidence
        shared = Counter(content.key for content in evidence.items.values())
        # The works a file not a work holds the bytes of, and works whose
        # bytes another work holds: compared whatever their titles.
        also = frozenset(copy.of for copy in evidence.copies) | {
            identity
            for identity, content in evidence.items.items()
            if shared[content.key] > 1
        }
        snapshot = (
            self._store.read_duplicate_candidates(also)
            if also
            else self._store.read_duplicate_candidates()
        )
        candidates = {member.identity: member for member in snapshot.members}
        copies = {
            member.identity: _copy(member, _key(evidence, member.identity))
            for member in snapshot.members
        }
        files: dict[CopyIdentity, FileCopy] = {}
        held: dict[CopyIdentity, list[CopyIdentity]] = defaultdict(list)
        for file in evidence.copies:
            if file.of in candidates:
                files[_file_identity(file)] = file
                held[file.of].append(_file_identity(file))
        finding = with_file_copies(
            find_duplicates(copies.values(), level),
            {identity: tuple(values) for identity, values in held.items()},
            (copies[identity] for identity in held),
        )
        # Groups the census made can't be told from groups gone while it
        # can't be read, so nothing is called resolved then.
        resolved = (
            []
            if read_evidence is None
            else self._settle(
                level,
                finding.groups,
                {
                    *candidates,
                    *snapshot.alone,
                    *snapshot.left_out,
                    *snapshot.no_main_file,
                },
                snapshot.left_out_titles,
            )
        )

        def storage(identity: CopyIdentity) -> frozenset[tuple[int, int]] | None:
            if identity in files:
                return files[identity].storage
            content = evidence.items.get(identity)
            return None if content is None else content.storage

        def linked(
            group: DuplicateGroup, shown: tuple[CopyIdentity, ...]
        ) -> dict[CopyIdentity, str]:
            """For each member that is one stored file with another, the
            member it is linked to: the copy recommended, or else the first,
            stands for the stored file, and it names the next."""
            alike: dict[frozenset[tuple[int, int]], list[CopyIdentity]] = defaultdict(
                list
            )
            for identity in (*(m.identity for m in group.members), *shown):
                if (stored := storage(identity)) is not None:
                    alike[stored].append(identity)
            recommended = (
                None if group.recommended is None else group.recommended.identity
            )
            links: dict[CopyIdentity, str] = {}
            for identities in alike.values():
                if len(identities) < 2:
                    continue
                first = recommended if recommended in identities else identities[0]
                others = [identity for identity in identities if identity != first]
                links[first] = member_key(others[0])
                links.update((identity, member_key(first)) for identity in others)
            return links

        def links_after(group: DuplicateGroup) -> int:
            """How many of the files not shown are one stored file with a
            member before them."""
            seen = {storage(member.identity) for member in group.members} | {
                storage(identity) for identity in group.files[:MAX_FILE_COPIES]
            }
            hidden = [storage(file) for file in group.files[MAX_FILE_COPIES:]]
            return len(hidden) - len(set(hidden) - seen)

        def member(copy: WorkCopy, links: dict[CopyIdentity, str]) -> dict[str, object]:
            candidate = candidates[copy.identity]
            return {
                "key": member_key(copy.identity),
                "title": copy.title,
                "authors": list(copy.authors),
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
                "placement": "item",
                "link_to": links.get(copy.identity),
                "same_as": None,
            }

        def file_member(
            identity: CopyIdentity, links: dict[CopyIdentity, str]
        ) -> dict[str, object]:
            file = files[identity]
            # Empty for a file that lies in no one library's folder.
            library = "" if file.library is None else file.library[1]
            return {
                "key": member_key(identity),
                # A file has no title or authors of its own.
                "title": None,
                "authors": [],
                "library": library,
                "library_display_name": library
                if file.library is None
                else labels.get(file.library, library),
                "format": _format(file.format),
                "tracks": file.tracks,
                "size_bytes": file.size,
                "running_seconds": None,
                "isbn": None,
                "asin": None,
                "publisher": None,
                "year": None,
                "language": None,
                "narrators": [],
                "path": posixpath.join(file.service_path, _shown(file.path)),
                "read": False,
                "placement": file.placement,
                "link_to": links.get(identity),
                # The work whose bytes it holds.
                "same_as": member_key(file.of),
            }

        def group_members(group: DuplicateGroup) -> list[dict[str, object]]:
            shown = group.files[:MAX_FILE_COPIES]
            links = linked(group, shown)
            return [member(copy, links) for copy in group.members] + [
                file_member(identity, links) for identity in shown
            ]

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
                    "members": group_members(group),
                    "files_not_shown": max(0, len(group.files) - MAX_FILE_COPIES),
                    "links_not_shown": links_after(group),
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
            "no_main_file": len(snapshot.no_main_file),
            "comparison": evidence.progress,
            "unread_files": evidence.unread,
        }


__all__ = [
    "MAX_DUPLICATE_GROUPS",
    "MAX_FILE_COPIES",
    "REVIEW_DUPLICATES_SCHEMA",
    "ReviewDuplicatesSchemaVersion",
    "DuplicateCandidate",
    "DuplicateCandidateStore",
    "DuplicateCandidates",
    "DuplicateWorks",
    "member_key",
]
