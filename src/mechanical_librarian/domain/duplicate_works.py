"""Works held more than once, grouped read-only, with the copy to keep (#1342).

Two copies of one kind are the same work when ADR-0096's level predicate joins
them (`title_and_creator_exact`, or `title_and_creator` with one author list
containing the other) and neither title names a collection the other is one
volume of. An item with included audio is an audiobook, every other copy an
ebook, and a group never mixes kinds: an ebook and an audiobook of one work
are a companion pair, listed apart.

Grouping is deterministic and disjoint. Copies are bucketed by their title's
comparison key (and, when the decoration grammar reads the title exactly one
way, also by its clean title's), so only copies sharing a bucket are compared.
A bucket over `PAIRWISE_BUCKET_LIMIT` is not compared pair by pair: its copies
join only within one exact class (title key and creator key set). The joined
copies form components; a component whose every two copies are joined is a
group, and any other splits into its exact classes that are, so no copy is in
two groups and no group holds two copies the predicate does not join.

The tier says how alike the copies are; the keep rules, in a fixed order,
name the copy to keep and why, or say that none is recommended.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import combinations, permutations, product

from mechanical_librarian.domain.field_outcomes import (
    language_canonical_name,
    language_equivalence_class,
    language_is_unknown,
)
from mechanical_librarian.domain.metadata_report import (
    canonical_asin,
    creator_comparison_key,
    creator_list_relation,
    isbn_family,
)
from mechanical_librarian.domain.search_fold import search_fold
from mechanical_librarian.domain.validation import bounded_integer, optional, text
from mechanical_librarian.domain.work_identity import (
    _balanced_typographic,
    _comparison_text,
    direct_work_title_election_matches,
    work_title_has_variant_marker,
)
from mechanical_librarian.domain.work_identity_levels import (
    IdentityReference,
    WorkIdentityLevel,
    omnibus_against_volume,
    title_and_creator,
    title_and_creator_exact,
)

# The one default the Duplicates view opens at: "Same title and any author".
DEFAULT_DUPLICATE_LEVEL = WorkIdentityLevel.TITLE_AND_CREATOR
DUPLICATE_LEVELS = (
    WorkIdentityLevel.TITLE_AND_CREATOR_EXACT,
    WorkIdentityLevel.TITLE_AND_CREATOR,
)
# Bounds the worst case at this many squared comparisons per bucket.
PAIRWISE_BUCKET_LIMIT = 64

# (connection, library, item): one catalogue entry.
CopyIdentity = tuple[str, str, str]


class CopyKind(StrEnum):
    EBOOK = "ebook"
    AUDIOBOOK = "audiobook"


class DuplicateTier(StrEnum):
    SAME_FILE = "same_file"
    SAME_EDITION = "same_edition"
    SAME_WORK = "same_work"


class KeepReason(StrEnum):
    ADDED_FIRST = "added_first"
    IDENTICAL_NONE = "identical_none"
    UNREAD = "unread"
    LANGUAGES = "languages"
    FULLEST_EDITION = "fullest_edition"
    FORMAT = "format"
    LONGER = "longer"
    LARGER = "larger"
    TIE = "tie"
    # The other copies hold its file but are no work in Audiobookshelf.
    ONLY_ITEM = "only_item"


# EPUB, then other ebook formats; M4B, then M4A, then MP3, then other audio.
_FORMAT_ORDER = {"epub": 0, "m4b": 0, "m4a": 1, "mp3": 2}
_FORMAT_OTHER = {CopyKind.EBOOK: 1, CopyKind.AUDIOBOOK: 3}
_TIER_ORDER = {tier: index for index, tier in enumerate(DuplicateTier)}
_optional_count = optional(bounded_integer(0))


@dataclass(frozen=True, slots=True)
class WorkCopy:
    """One compared copy: its catalogue identity and the facts the rules read."""

    identity: CopyIdentity
    kind: CopyKind
    title: str
    authors: tuple[str, ...]
    format: str | None = None
    content_digest: str | None = None
    isbn: str | None = None
    asin: str | None = None
    publisher: str | None = None
    year: str | None = None
    language: str | None = None
    running_seconds: int | None = None
    size: int | None = None
    added_at: int | None = None
    # False when no current report for the copy's current file stated its
    # facts: what it does not state is unknown, never absent.
    read: bool = True
    # What the census proved the copy's files hold (#1344): equal only for
    # copies whose whole bytes hashed alike, or that are one stored file.
    file_key: str | None = None

    def __post_init__(self) -> None:
        if (
            type(self.read) is not bool
            or type(self.identity) is not tuple
            or len(self.identity) != 3
            or not all(text(value) for value in self.identity)
            or type(self.kind) is not CopyKind
            or not text(self.title)
            or type(self.authors) is not tuple
            or not all(text(value) for value in self.authors)
            or not all(
                optional(text)(value)
                for value in (
                    self.format,
                    self.content_digest,
                    self.file_key,
                    self.isbn,
                    self.asin,
                    self.publisher,
                    self.year,
                    self.language,
                )
            )
            or not all(
                _optional_count(value)
                for value in (self.running_seconds, self.size, self.added_at)
            )
        ):
            raise ValueError("work copy is invalid")


@dataclass(frozen=True, slots=True)
class DuplicateGroup:
    key: str
    kind: CopyKind
    tier: DuplicateTier
    members: tuple[WorkCopy, ...]
    recommended: WorkCopy | None
    reason: KeepReason
    # The winning format, upper case, only when `reason` is `format`.
    format_reason: str | None
    # Files that hold a member's bytes and are no work of their own: inside
    # another work, or not added by Audiobookshelf (#1344). They are never
    # kept and never compared.
    files: tuple[CopyIdentity, ...] = ()


@dataclass(frozen=True, slots=True)
class CompanionPair:
    """An ebook and an audiobook of one work, each its kind's only unit."""

    ebook: WorkCopy
    audiobook: WorkCopy


@dataclass(frozen=True, slots=True)
class DuplicateFinding:
    groups: tuple[DuplicateGroup, ...]
    pairs: tuple[CompanionPair, ...]


def _title_key(title: str) -> str:
    # ADR-0018: a variant-marked title agrees only byte for byte.
    if work_title_has_variant_marker(title):
        return title
    return _balanced_typographic(title) or _comparison_text(title)


def title_buckets(title: str) -> frozenset[str]:
    """The comparison buckets a title falls in; copies sharing none never join."""
    keys = {_title_key(title)}
    if not work_title_has_variant_marker(title):
        matches = direct_work_title_election_matches(title, ())
        if len(matches) == 1:
            keys.add(_title_key(matches[0].clean_title))
    return frozenset(keys)


def _creators(copy: WorkCopy) -> tuple[str, ...]:
    return tuple(value for value in copy.authors if value.strip())


def _class_key(copy: WorkCopy) -> tuple[str, frozenset[str]] | None:
    creators = frozenset(creator_comparison_key(value) for value in _creators(copy))
    return None if not creators else (_title_key(copy.title), creators)


def compared_candidates[K](titles: Iterable[tuple[K, str]]) -> frozenset[K]:
    """The keys whose title shares a bucket with another one's.

    Only these can be in a group or a pair, so a reader fetches facts for
    them alone.
    """
    buckets: dict[str, list[K]] = defaultdict(list)
    for key, title in titles:
        for bucket in title_buckets(title):
            buckets[bucket].append(key)
    return frozenset(
        key for members in buckets.values() if len(members) > 1 for key in members
    )


def _joined(left: WorkCopy, right: WorkCopy, level: WorkIdentityLevel) -> bool:
    if omnibus_against_volume(left.title, right.title) or omnibus_against_volume(
        right.title, left.title
    ):
        return False
    references = (
        IdentityReference(left.title, left.authors),
        IdentityReference(right.title, right.authors),
    )
    if level is WorkIdentityLevel.TITLE_AND_CREATOR_EXACT:
        return title_and_creator_exact(*references)
    # ADR-0096 (#1355): one author list must contain the other.
    return (
        title_and_creator(*references)
        and creator_list_relation(_creators(left), _creators(right), fold_initials=True)
        != "overlap"
    )


def group_key(identities: Iterable[CopyIdentity]) -> str:
    """SHA-256 of the sorted member identities: stable while the set is."""
    return hashlib.sha256(
        json.dumps(
            sorted(list(value) for value in identities),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def find_duplicates(
    copies: Iterable[WorkCopy], level: WorkIdentityLevel
) -> DuplicateFinding:
    """Group the copies of each work held more than once, and pair companions."""
    if level not in DUPLICATE_LEVELS:
        raise ValueError("duplicate level is invalid")
    ordered = sorted(copies, key=lambda value: value.identity)
    if len({value.identity for value in ordered}) != len(ordered):
        raise ValueError("work copies repeat an identity")
    buckets: dict[str, list[int]] = defaultdict(list)
    for index, copy in enumerate(ordered):
        for bucket in title_buckets(copy.title):
            buckets[bucket].append(index)
    edges: set[tuple[int, int]] = set()
    compared: set[tuple[int, int]] = set()
    # Exact classes from crowded buckets. Every two members are joined, which
    # listing each class says without listing its pairs (#2811).
    classes: list[list[int]] = []
    for members in buckets.values():
        if len(members) > PAIRWISE_BUCKET_LIMIT:
            classes.extend(_exact_classes(ordered, members))
            continue
        for pair in combinations(members, 2):
            if pair not in compared:
                compared.add(pair)
                if _joined(ordered[pair[0]], ordered[pair[1]], level):
                    edges.add(pair)
    same = {pair for pair in edges if ordered[pair[0]].kind is ordered[pair[1]].kind}
    groups = _with_same_bytes(ordered, _groups(ordered, same, classes))
    decided = [_decided(ordered, members) for members in groups]
    return DuplicateFinding(
        tuple(
            sorted(
                decided,
                key=lambda group: (
                    _TIER_ORDER[group.tier],
                    search_fold(group.members[0].title),
                    group.key,
                ),
            )
        ),
        _pairs(ordered, groups, decided, edges - same, classes),
    )


def _exact_classes(ordered: list[WorkCopy], members: Iterable[int]) -> list[list[int]]:
    classes: dict[object, list[int]] = defaultdict(list)
    for index in members:
        if (key := _class_key(ordered[index])) is not None:
            classes[key].append(index)
    return [values for values in classes.values() if len(values) > 1]


def _groups(
    ordered: list[WorkCopy], edges: set[tuple[int, int]], classes: list[list[int]]
) -> list[tuple[int, ...]]:
    parent = list(range(len(ordered)))
    # The crowded classes each copy is in, or a mark of its own.
    held = [{~index} for index in parent]

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def join(left: int, right: int) -> None:
        parent[max(root(left), root(right))] = min(root(left), root(right))

    for left, right in edges:
        join(left, right)
    for number, values in enumerate(classes):
        first: dict[CopyKind, int] = {}
        for index in values:
            join(first.setdefault(ordered[index].kind, index), index)
            held[index].discard(~index)
            held[index].add(number)
    components: dict[int, list[int]] = defaultdict(list)
    for index in range(len(ordered)):
        components[root(index)].append(index)

    def clique(members: list[int]) -> bool:
        """Copies holding a crowded class in common are joined; any other two
        need their own edge, so this looks at no more pairs than there are."""
        blocks: dict[frozenset[int], list[int]] = defaultdict(list)
        for index in members:
            blocks[frozenset(held[index])].append(index)
        return all(
            left & right
            or all(
                (min(pair), max(pair)) in edges
                for pair in product(blocks[left], blocks[right])
            )
            for left, right in combinations(blocks, 2)
        )

    groups: list[tuple[int, ...]] = []
    for members in components.values():
        if len(members) < 2:
            continue
        if clique(members):
            groups.append(tuple(members))
            continue
        groups.extend(
            tuple(values)
            for values in _exact_classes(ordered, members)
            if clique(values)
        )
    return groups


def _with_same_bytes(
    ordered: list[WorkCopy], groups: list[tuple[int, ...]]
) -> list[tuple[int, ...]]:
    """Copies of one kind whose files are proven one content are one work
    whatever their titles (#1344): each such set joins the groups holding
    any of them."""
    held: dict[tuple[CopyKind, str], list[int]] = defaultdict(list)
    for index, copy in enumerate(ordered):
        if copy.file_key is not None:
            held[copy.kind, copy.file_key].append(index)
    alike = [indexes for indexes in held.values() if len(indexes) > 1]
    if not alike:
        return groups
    parent = list(range(len(ordered)))

    def root(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    for members in (*groups, *alike):
        for index in members[1:]:
            parent[max(root(members[0]), root(index))] = min(
                root(members[0]), root(index)
            )
    joined: dict[int, list[int]] = defaultdict(list)
    for index in sorted({i for members in (*groups, *alike) for i in members}):
        joined[root(index)].append(index)
    return [tuple(members) for members in joined.values()]


def _pairs(
    ordered: list[WorkCopy],
    groups: list[tuple[int, ...]],
    decided: list[DuplicateGroup],
    cross: set[tuple[int, int]],
    classes: list[list[int]],
) -> tuple[CompanionPair, ...]:
    """A pair only where exactly one unit of each kind connects.

    A unit that is a group stands in the pair as its recommended copy, or
    when none is recommended its first read copy (else its first), so the
    pair names that copy's format.
    """
    unit = list(range(len(ordered)))
    shown = list(ordered)
    for members, group in zip(groups, decided, strict=True):
        for index in members:
            unit[index] = members[0]
        shown[members[0]] = group.recommended or next(
            (member for member in group.members if member.read),
            ordered[members[0]],
        )
    links: dict[int, set[int]] = defaultdict(set)
    for left, right in cross:
        links[unit[left]].add(unit[right])
        links[unit[right]].add(unit[left])
    for values in classes:
        kinds: dict[CopyKind, set[int]] = {kind: set() for kind in CopyKind}
        for index in values:
            kinds[ordered[index].kind].add(unit[index])
        # Two links already rule a unit out, so a third is never listed.
        for kind, other in permutations(CopyKind, 2):
            linked = sorted(kinds[other])[:2]
            for index in kinds[kind]:
                links[index].update(linked)
    pairs = []
    for ebook, connected in links.items():
        if ordered[ebook].kind is not CopyKind.EBOOK or len(connected) != 1:
            continue
        (audiobook,) = connected
        if links[audiobook] == {ebook}:
            pairs.append(CompanionPair(shown[ebook], shown[audiobook]))
    return tuple(
        sorted(
            pairs,
            key=lambda pair: (search_fold(pair.ebook.title), pair.ebook.identity),
        )
    )


def _folded(value: str | None) -> str | None:
    return (
        None
        if value is None or not value.strip()
        else " ".join(value.casefold().split())
    )


def _identifier(value: str | None) -> str | None:
    folded = _folded(value)
    return None if folded is None else folded.replace("-", "").replace(" ", "")


def _isbn(value: str | None) -> str | None:
    """One ISBN in either length, or None when it is not one (#2429)."""
    compact = _identifier(value)
    return None if compact is None else isbn_family(compact)


def _asin(value: str | None) -> str | None:
    """A stated ASIN as compared, or None when it is not one (#2429)."""
    compact = _identifier(value)
    return compact if canonical_asin(compact) is not None else None


def _canonical_tag(value: str) -> str:
    # BCP 47 tags are case-insensitive; the closed parser reads canonical case
    # ("EN-us" is "en-US"), so a tag is recased before it is read.
    parts = value.strip().replace("_", "-").split("-")
    return "-".join(
        part.lower()
        if index == 0
        else part.title()
        if len(part) == 4
        else part.upper()
        if len(part) == 2
        else part
        for index, part in enumerate(parts)
    )


def _language(value: str | None) -> object | None:
    """One stated language's class: "en", "en-US", "eng" and "English" are one.

    An unrecognised value compares by its folded text; an undetermined one
    ("und") states no language.
    """
    folded = _folded(value)
    if value is None or folded is None:
        return None
    tag = _canonical_tag(value)
    if language_is_unknown(value) or language_is_unknown(tag):
        return None
    return (
        language_equivalence_class(value) or language_equivalence_class(tag) or folded
    )


def language_name(value: str | None) -> str | None:
    """The stated language as the comparison shows it: its name when known."""
    if value is None or not value.strip():
        return None
    return (
        language_canonical_name(value)
        or language_canonical_name(_canonical_tag(value))
        or value
    )


def _stated_languages(members: tuple[WorkCopy, ...]) -> set[object]:
    return {
        language
        for member in members
        if (language := _language(member.language)) is not None
    }


def tier_of(members: tuple[WorkCopy, ...]) -> DuplicateTier:
    for digests in (
        {member.content_digest for member in members},
        {member.file_key for member in members},
    ):
        if None not in digests and len(digests) == 1:
            return DuplicateTier.SAME_FILE
    if len(_stated_languages(members)) <= 1:
        for values in (
            {_isbn(member.isbn) for member in members},
            {_asin(member.asin) for member in members},
        ):
            if None not in values and len(values) == 1:
                return DuplicateTier.SAME_EDITION
        editions = {
            (_folded(member.publisher), _folded(member.year)) for member in members
        }
        if len(editions) == 1 and None not in next(iter(editions)):
            return DuplicateTier.SAME_EDITION
    return DuplicateTier.SAME_WORK


def _best(
    candidates: tuple[WorkCopy, ...], score: dict[CopyIdentity, int]
) -> tuple[WorkCopy, ...]:
    top = max(score[member.identity] for member in candidates)
    return tuple(member for member in candidates if score[member.identity] == top)


def keep(
    members: tuple[WorkCopy, ...], tier: DuplicateTier
) -> tuple[WorkCopy | None, KeepReason, str | None]:
    """The copy to keep, the rule that chose it, and the winning format.

    Rules run in order over the copies the earlier rules left tied; the first
    that leaves one copy decides. A rule whose value a copy does not state
    decides nothing, except edition details, which count what is stated.
    """
    if tier is DuplicateTier.SAME_FILE:
        added = [m.added_at for m in members if m.added_at is not None]
        if len(added) != len(members) or added.count(min(added)) > 1:
            return None, KeepReason.IDENTICAL_NONE, None
        return (
            min(members, key=lambda member: member.added_at or 0),
            KeepReason.ADDED_FIRST,
            None,
        )
    # A copy never read may hold any edition, language or length, so no rule
    # can weigh it: nothing is recommended until every copy is read.
    if not all(member.read for member in members):
        return None, KeepReason.UNREAD, None
    if len(_stated_languages(members)) > 1:
        return None, KeepReason.LANGUAGES, None
    remaining = _best(
        members,
        {
            member.identity: (member.isbn is not None or member.asin is not None)
            + (member.publisher is not None)
            + (member.year is not None)
            for member in members
        },
    )
    if len(remaining) == 1:
        return remaining[0], KeepReason.FULLEST_EDITION, None
    remaining = _best(
        remaining,
        {
            member.identity: -_FORMAT_ORDER.get(
                (member.format or "").casefold(), _FORMAT_OTHER[member.kind]
            )
            for member in remaining
        },
    )
    if len(remaining) == 1:
        return remaining[0], KeepReason.FORMAT, (remaining[0].format or "").upper()
    measures: tuple[tuple[KeepReason, str], ...] = (
        ((KeepReason.LONGER, "running_seconds"),)
        if remaining[0].kind is CopyKind.AUDIOBOOK
        else ()
    ) + ((KeepReason.LARGER, "size"),)
    for reason, field in measures:
        values = {member.identity: getattr(member, field) for member in remaining}
        if None in values.values():
            continue
        if reason is KeepReason.LONGER:
            values = {key: value // 60 for key, value in values.items()}
        remaining = _best(remaining, values)
        if len(remaining) == 1:
            return remaining[0], reason, None
    return None, KeepReason.TIE, None


def _decided(ordered: list[WorkCopy], indexes: tuple[int, ...]) -> DuplicateGroup:
    members = tuple(ordered[index] for index in indexes)
    tier = tier_of(members)
    recommended, reason, format_reason = keep(members, tier)
    return DuplicateGroup(
        group_key(member.identity for member in members),
        members[0].kind,
        tier,
        members,
        recommended,
        reason,
        format_reason,
    )


def with_file_copies(
    finding: DuplicateFinding,
    copies: Mapping[CopyIdentity, tuple[CopyIdentity, ...]],
    alone: Iterable[WorkCopy],
) -> DuplicateFinding:
    """Add to each group the files that hold its members' bytes (#1344).

    A work no group holds, but whose bytes such a file holds, makes a Same
    file group of its own, kept as the only work.
    """
    groups: list[DuplicateGroup] = []
    grouped: set[CopyIdentity] = set()
    for group in finding.groups:
        grouped.update(member.identity for member in group.members)
        files = tuple(
            file for member in group.members for file in copies.get(member.identity, ())
        )
        groups.append(
            replace(
                group,
                key=group_key([*(m.identity for m in group.members), *files]),
                files=files,
            )
            if files
            else group
        )
    for copy in sorted(alone, key=lambda value: value.identity):
        files = copies.get(copy.identity, ())
        if not files or copy.identity in grouped:
            continue
        grouped.add(copy.identity)
        groups.append(
            DuplicateGroup(
                group_key([copy.identity, *files]),
                copy.kind,
                DuplicateTier.SAME_FILE,
                (copy,),
                copy,
                KeepReason.ONLY_ITEM,
                None,
                files,
            )
        )
    return DuplicateFinding(
        tuple(
            sorted(
                groups,
                key=lambda group: (
                    _TIER_ORDER[group.tier],
                    search_fold(group.members[0].title),
                    group.key,
                ),
            )
        ),
        finding.pairs,
    )


__all__ = [
    "DEFAULT_DUPLICATE_LEVEL",
    "DUPLICATE_LEVELS",
    "PAIRWISE_BUCKET_LIMIT",
    "CompanionPair",
    "CopyIdentity",
    "CopyKind",
    "DuplicateFinding",
    "DuplicateGroup",
    "DuplicateTier",
    "KeepReason",
    "WorkCopy",
    "compared_candidates",
    "find_duplicates",
    "group_key",
    "keep",
    "tier_of",
    "with_file_copies",
]
