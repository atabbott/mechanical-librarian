"""ADR-0096's work-identity levels as pure title and creator predicates.

`review.work_identity` chooses how strictly title and creator agreement binds a
provider record to the work. Each level above `identifier` adds one closed
predicate over a target's and a record's already-admitted title and creators:

- `title_and_creator_exact`: the titles are equal under ADR-0018's closed title
  comparison and the record's creator set equals the target's;
- `title_and_creator`: the titles are equal under ADR-0067's one-step
  decoration grammar and the two share at least one creator.

A side with no title or no creator never meets either predicate. Creators are
compared under the report's closed creator comparison key, and also with
dotted initials folded (#1780): "J. R. Example", "J.R. Example" and
"J R Example" are one creator. The fold applies only to a name whose dotted
tokens are letters and that keeps a token of two or more letters, so names
without initials, and names of initials only, never agree by it. If folding
would merge two of one side's creators, only the unfolded comparison runs. The
folded comparison is tried beside the unfolded one, never instead of it, so
the fold only widens. Letter count and order still matter, and there is no
comma inversion. `fold_initials=False` compares unfolded only; sidecar
belonging passes it until #1418 qualifies the fold.

The predicates cover only title and creator. Callers keep every other refusal
ADR-0096 names, at every level: an omnibus or box set against one of its
volumes, any record an existing contradiction or veto refuses (identifier,
edition, work, manifestation and creator contradictions, ADR-0018's
translation, adaptation, abridgement and variant-marker vetoes, an audiobook
recording variant conflict), and an inverted creator form only the query used
(#1380). `level_admission` takes the first two as caller-decided flags; the
creator form is the caller's to exclude before building the reference. At
`title_and_creator` the provider level path also refuses two author lists that
share a creator while each names one the other lacks (#1355), in
`proposal_set.level_contradiction`.

Callers pass length-bounded text: the stored claim or association projections
the product already bounds. The decoration grammar's patterns are proven only
on such text, and nothing here bounds it again.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from mechanical_librarian.domain.metadata_report import creator_comparison_key
from mechanical_librarian.domain.validation import boolean, exact_type, text
from mechanical_librarian.domain.work_identity import (
    MARKED_SERIES_PARENTHETICAL,
    WorkTitleElectionMatch,
    direct_work_title_election_matches,
    initials_folded_name,
    work_title_has_variant_marker,
)
from mechanical_librarian.domain.work_identity import (
    _closed_equal as _closed_title_equal,
)


class WorkIdentityLevel(StrEnum):
    """The closed `review.work_identity` levels, from strictest to widest."""

    IDENTIFIER = "identifier"
    TITLE_AND_CREATOR_EXACT = "title_and_creator_exact"
    TITLE_AND_CREATOR = "title_and_creator"


@dataclass(frozen=True, slots=True)
class IdentityReference:
    """One side's stored title and creators, as the predicates compare them."""

    title: str | None
    creators: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            self.title is not None
            and not text(self.title)
            or not exact_type(tuple)(self.creators)
            or not all(text(value) for value in self.creators)
        ):
            raise ValueError("identity reference is invalid")


@dataclass(frozen=True, slots=True)
class LevelAdmission:
    """The level whose predicate admitted a record, and its lineage rule."""

    level: WorkIdentityLevel
    rule: str

    def __post_init__(self) -> None:
        if (
            not exact_type(WorkIdentityLevel)(self.level)
            or self.level is WorkIdentityLevel.IDENTIFIER
            or self.rule != f"work_identity:{self.level.value}"
        ):
            raise ValueError("work identity level admission is invalid")


def _stated_title(reference: IdentityReference) -> str | None:
    if reference.title is None or not reference.title.strip():
        return None
    return reference.title


def _creator_key_sets(
    target: IdentityReference, record: IdentityReference, fold_initials: bool
) -> tuple[tuple[frozenset[str], frozenset[str]], ...]:
    """The unfolded creator key sets, then the folded ones when folding.

    A predicate meets if either pair meets, so the fold only ever adds an
    agreement and never removes one the unfolded comparison makes.
    """
    if not boolean(fold_initials):
        raise ValueError("work identity creator comparison input is invalid")
    unfolded = tuple(
        frozenset(
            creator_comparison_key(value) for value in side.creators if value.strip()
        )
        for side in (target, record)
    )
    if not fold_initials:
        return ((unfolded[0], unfolded[1]),)
    folded = tuple(
        frozenset(initials_folded_name(key) or key for key in keys) for keys in unfolded
    )
    # The collapse guard: a fold that merges two listed creators on either side
    # adds no folded comparison, so a set never shrinks into agreement.
    if any(len(a) != len(b) for a, b in zip(folded, unfolded, strict=True)):
        return ((unfolded[0], unfolded[1]),)
    return ((unfolded[0], unfolded[1]), (folded[0], folded[1]))


def _titles_closed_equal(left: str, right: str) -> bool:
    # ADR-0018: a variant, translation, adaptation or abridgement marker gains
    # no non-exact agreement, so such a title agrees only byte for byte.
    if work_title_has_variant_marker(left) or work_title_has_variant_marker(right):
        return left == right
    return _closed_title_equal(left, right)


def _titles_decoration_equal(left: str, right: str) -> bool:
    return _titles_closed_equal(left, right) or any(
        one_step_decoration(decorated, plain) is not None
        for decorated, plain in ((left, right), (right, left))
    )


def one_step_decoration(decorated: str, plain: str) -> WorkTitleElectionMatch | None:
    """The one ADR-0067 decoration whose removal leaves `plain`, or None.

    One closed step only, as ADR-0067's equivalence class: a title the
    grammar reads more than one way is stacked and never collapses, and a
    variant, translation, adaptation or abridgement marker on either side
    gains no non-exact agreement (ADR-0018).
    """
    if not text(decorated) or not text(plain):
        raise ValueError("decoration comparison input is invalid")
    if work_title_has_variant_marker(decorated) or work_title_has_variant_marker(plain):
        return None
    matches = direct_work_title_election_matches(decorated, ())
    if len(matches) == 1 and _closed_title_equal(matches[0].clean_title, plain):
        return matches[0]
    return None


def creators_agree(
    target: tuple[str, ...], record: tuple[str, ...], *, fold_initials: bool = True
) -> bool:
    """Equal creator sets, as `title_and_creator_exact` compares them."""
    return any(
        bool(target_keys) and target_keys == record_keys
        for target_keys, record_keys in _creator_key_sets(
            IdentityReference(None, target),
            IdentityReference(None, record),
            fold_initials,
        )
    )


def title_and_creator_exact(
    target: IdentityReference,
    record: IdentityReference,
    *,
    fold_initials: bool = True,
) -> bool:
    """Closed-equal titles and equal creator sets, both sides stating each."""
    target_title, record_title = _stated_title(target), _stated_title(record)
    return (
        target_title is not None
        and record_title is not None
        and any(
            bool(target_keys) and target_keys == record_keys
            for target_keys, record_keys in _creator_key_sets(
                target, record, fold_initials
            )
        )
        and _titles_closed_equal(target_title, record_title)
    )


def title_and_creator(
    target: IdentityReference,
    record: IdentityReference,
    *,
    fold_initials: bool = True,
) -> bool:
    """Decoration-equal titles and at least one shared creator."""
    target_title, record_title = _stated_title(target), _stated_title(record)
    return (
        target_title is not None
        and record_title is not None
        and any(
            target_keys & record_keys
            for target_keys, record_keys in _creator_key_sets(
                target, record, fold_initials
            )
        )
        and _titles_decoration_equal(target_title, record_title)
    )


def admitting_level(
    level: WorkIdentityLevel,
    target: IdentityReference,
    record: IdentityReference,
    *,
    fold_initials: bool = True,
) -> WorkIdentityLevel | None:
    """Return the strictest level at or below `level` the pair meets.

    `identifier` adds no predicate, so it never admits here.
    """
    if not exact_type(WorkIdentityLevel)(level):
        raise ValueError("work identity level is invalid")
    if level is WorkIdentityLevel.IDENTIFIER:
        return None
    if title_and_creator_exact(target, record, fold_initials=fold_initials):
        return WorkIdentityLevel.TITLE_AND_CREATOR_EXACT
    if level is WorkIdentityLevel.TITLE_AND_CREATOR and title_and_creator(
        target, record, fold_initials=fold_initials
    ):
        return WorkIdentityLevel.TITLE_AND_CREATOR
    return None


# The closed words and number range that mark a title as a collection of
# volumes rather than one of them: an omnibus, a box set, a trilogy, "Books 1-3".
_COLLECTION_WORDS = frozenset(
    {
        "anthology",
        "books",
        "box",
        "boxed",
        "collected",
        "collection",
        "complete",
        "duology",
        "omnibus",
        "quartet",
        "tetralogy",
        "trilogy",
        "volumes",
    }
)
# The two shapes in which one of those words names a series, not a collection:
# "Example Trilogy" and "The Books of Example".
_SERIES_NAMED = re.compile(
    r"(?:.* )?(?:duology|quartet|tetralogy|trilogy)|(?:the )?books of .+",
    re.IGNORECASE,
)
# Words that say how many volumes a parenthetical holds: a name with one of them
# is read as a collection, because a false join is worse than a missed one.
_VOLUME_COUNT_WORDS = frozenset(
    "bind boxset boxsets bundle compendium entire set slipcase to thru through "
    "one two three four five six seven eight nine ten "
    "i ii iii iv v vi vii viii ix x".split()
)
_COLLECTION_RANGE = re.compile(
    r"[0-9]{1,3}[\t\n\r\f\v ]*[-\u2013\u2014][\t\n\r\f\v ]*[0-9]{1,3}"
)
_TITLE_WORD = re.compile(r"\w+")


def _without_one_series(parenthetical: re.Match[str]) -> str:
    """Drop "(Example Trilogy, #1)", which names a volume's series (#2545)."""
    name = parenthetical["series"]
    words = _TITLE_WORD.findall(name.casefold())
    names_one = (
        _SERIES_NAMED.fullmatch(name) is not None
        and sum(word in _COLLECTION_WORDS for word in words) == 1
        and _VOLUME_COUNT_WORDS.isdisjoint(words)
    )
    return " " if names_one else parenthetical[0]


def _collection_marked(title: str) -> bool:
    if _COLLECTION_RANGE.search(title) is not None:
        return True
    volume = MARKED_SERIES_PARENTHETICAL.sub(
        _without_one_series, " ".join(title.split())
    )
    return any(
        word in _COLLECTION_WORDS for word in _TITLE_WORD.findall(volume.casefold())
    )


# A closed cue naming one volume's position: "Book 2", "Vol. 3", "#1", "Book
# One", "Part II". A range after the cue ("Books 1-3", "#1-3") names no one
# volume, so the title stays a collection.
_SINGLE_VOLUME = re.compile(
    r"(?:\b(?:book|volume|vol|part)\b\.?|#)[\t\n\r\f\v ]*"
    r"(?:[0-9]{1,3}|one|two|three|four|five|six|seven|eight|nine|ten|eleven"
    r"|twelve|i|ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii)\b"
    r"(?![\t\n\r\f\v ]*[-\u2013\u2014][\t\n\r\f\v ]*[0-9])"
)


def collection_of_volumes(title: str) -> bool:
    """Whether a title names a collection of volumes and no single one of them.

    The classifier's collection mark, unless a closed volume cue (book,
    volume, vol., part or #) is followed by one position (digits, a number
    word from one to twelve or a roman numeral to xii) that does not open a
    range: "The Example Trilogy" is a collection, "The Example Trilogy, Book 2"
    is one of its volumes (#2385).
    """
    if not text(title):
        raise ValueError("omnibus classifier input is invalid")
    return _collection_marked(title) and _SINGLE_VOLUME.search(title.casefold()) is None


def omnibus_against_volume(collection_title: str, volume_title: str) -> bool:
    """Whether one title names a collection and the other one of its volumes.

    The closed classifier behind ADR-0096's omnibus-against-volume refusal: a
    title marked as a collection (an omnibus, a box set, a trilogy, a book
    range) against a title that carries no such mark.  Directional, so a caller
    can tell a collection beside one of its volumes from the reverse.
    """
    if type(collection_title) is not str or type(volume_title) is not str:
        raise ValueError("omnibus classifier input is invalid")
    return _collection_marked(collection_title) and not _collection_marked(volume_title)


def level_admission(
    level: WorkIdentityLevel,
    target_title: str | None,
    target_creators: tuple[str, ...],
    record_title: str | None,
    record_creators: tuple[str, ...],
    *,
    omnibus_against_volume: bool,
    contradicted: bool,
    fold_initials: bool = True,
) -> LevelAdmission | None:
    """Apply the caller's refusals, then `admitting_level`, with its rule."""
    if (
        not exact_type(WorkIdentityLevel)(level)
        or not boolean(omnibus_against_volume)
        or not boolean(contradicted)
        or not boolean(fold_initials)
    ):
        raise ValueError("work identity level admission input is invalid")
    if omnibus_against_volume or contradicted:
        return None
    admitted = admitting_level(
        level,
        IdentityReference(target_title, target_creators),
        IdentityReference(record_title, record_creators),
        fold_initials=fold_initials,
    )
    if admitted is None:
        return None
    return LevelAdmission(admitted, f"work_identity:{admitted.value}")


__all__ = [
    "IdentityReference",
    "LevelAdmission",
    "WorkIdentityLevel",
    "admitting_level",
    "collection_of_volumes",
    "creators_agree",
    "level_admission",
    "omnibus_against_volume",
    "one_step_decoration",
    "title_and_creator",
    "title_and_creator_exact",
]
