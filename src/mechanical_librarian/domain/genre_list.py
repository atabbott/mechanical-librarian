"""Read the genre names sources send through a genre list (ADR-0118, #1347).

A genre list gives each known name one meaning: one genre on the list, two
when the name states both, or none when the list leaves it out. A name the
list does not know means nothing yet. Names are compared by the closed fold in
`genre_name_key`, never by distance, and a name means the same whichever
source sends it.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType
from typing import Final

from mechanical_librarian.domain.evidence_bounds import (
    EvidenceValueError,
    validate_projection_text,
)
from mechanical_librarian.domain.starter_genres import STARTER_GENRE_LIST_TEXT

# Apostrophes and full stops are dropped; dashes, hyphens and underscores read
# as a space; typographic double quotes read as a straight one.
_DROPPED = re.compile(r"[‘’ʼ'`´.]")
_SPACED = re.compile(r"[‐-―−_-]")
_JOINED = re.compile(r"[&+]")
_DOUBLE_QUOTES = re.compile(r"[“”„‟]")
# A path such as "Fiction / Fantasy / Epic" or "Fiction:Fantasy".
_PATH = re.compile(r"\s/\s|\s>\s|:|\|")
# Names run together in one value, kept with their separators so a name that
# holds a comma can be put back together.
_RUN_TOGETHER = re.compile(r"([;,])\s*")
_MOST_RUN_TOGETHER = 31
_TWO_GENRES = "# Two genres"


class GenreListError(ValueError):
    """A genre list whose text does not give each name one meaning."""


def genre_name_key(name: str) -> str:
    """The key two names share when the list reads them as one name.

    Letter case, spacing, quotes, dashes, hyphens and underscores do not
    count, `&` and `+` read as "and", and apostrophes and full stops are
    dropped. No diacritic is removed: "Hörbuch" is not "Horbuch".
    """
    key = unicodedata.normalize("NFC", name).casefold()
    key = _DROPPED.sub("", key)
    key = _SPACED.sub(" ", key)
    key = _JOINED.sub(" and ", key)
    key = _DOUBLE_QUOTES.sub('"', key)
    return " ".join(key.split())


@dataclass(frozen=True, slots=True)
class GenreList:
    """The genres of one list, in its order, and what each known name means."""

    genres: tuple[str, ...]
    meanings: Mapping[str, tuple[str, ...]]

    def read(self, value: str) -> tuple[str, ...] | None:
        """The genres one source value means, in list order.

        An empty tuple is a value the list leaves out; None is one it does not
        know. A path means its last part that names a genre. Names run
        together are read one by one only when every part is a known name.
        """
        genres = self._name(value)
        if genres is None:
            genres = self._run_together(value)
        return None if genres is None else self._in_order(genres)

    def genres_of(self, values: Iterable[str]) -> tuple[str, ...]:
        """Every genre the values mean, in list order; unknown names add none."""
        return self._in_order(
            genre for value in values for genre in self.read(value) or ()
        )

    def _in_order(self, genres: Iterable[str]) -> tuple[str, ...]:
        wanted = set(genres)
        return tuple(genre for genre in self.genres if genre in wanted)

    def _name(self, value: str) -> tuple[str, ...] | None:
        known = self.meanings.get(genre_name_key(value))
        if known is not None or "," in value or ";" in value:
            return known
        parts = [self.meanings.get(genre_name_key(part)) for part in _PATH.split(value)]
        if len(parts) < 2:
            return None
        for part in reversed(parts):
            if part:
                return part
        return () if all(part == () for part in parts) else None

    def _run_together(self, value: str) -> tuple[str, ...] | None:
        pieces = _RUN_TOGETHER.split(value)
        names = [piece.strip() for piece in pieces[0::2]]
        separators = pieces[1::2]
        if not 2 <= len(names) <= _MOST_RUN_TOGETHER:
            return None
        # read[i] is what names[i:] mean, the longest name first at each step,
        # so "Fairy Tales, Folk Tales & Myths" stays one name.
        read: dict[int, tuple[str, ...] | None] = {len(names): ()}
        for start in range(len(names) - 1, -1, -1):
            read[start] = None
            for end in range(len(names), start, -1):
                name = names[start]
                for index in range(start + 1, end):
                    name += separators[index - 1] + " " + names[index]
                genres = self._name(name)
                rest = read[end]
                if genres is not None and rest is not None:
                    read[start] = genres + rest
                    break
        return read[0]


# The starter list's left-out headings, each with its closed reason code; a
# heading outside this table is refused so the codes stay closed.
LEFT_OUT_REASONS: Final = MappingProxyType(
    {
        "Format": "format",
        "Too broad": "too_broad",
        "Says nothing about the book": "says_nothing",
        "Means different things": "different_things",
        "Subject": "subject",
        "Place or language": "place_language",
    }
)
# The reason a name the owner leaves out carries.
OWNER_LEFT_OUT: Final = "yours"
GENRE_LIST_CHANGES: Final = (
    "map_name",
    "leave_out",
    "make_unknown",
    "undo_name",
    "add_genre",
    "rename_genre",
    "remove_genre",
    "undo_genre",
)
NAME_CHANGES: Final = frozenset(GENRE_LIST_CHANGES[:4])
# ADR-0118 decision 12: the names and genres of an owner's own per library.
MOST_OWNER_ROWS: Final = 2_000
# The longest name a list takes, in code points.
MOST_NAME_LENGTH: Final = 512
MOST_GENRES_PER_NAME: Final = 2
# The most genres a work's field takes from the owner (ADR-0085).
MOST_HELD_GENRES: Final = 32
_GENRE_ID = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True, slots=True)
class _ParsedName:
    name: str
    genres: tuple[str, ...]
    reason: str | None


def _parse(text: str) -> tuple[tuple[str, ...], dict[str, _ParsedName]]:
    genres: list[str] = []
    names: dict[str, _ParsedName] = {}
    two = False
    for line in (line.strip() for line in text.splitlines()):
        if line.startswith("#"):
            two = line == _TWO_GENRES
            continue
        if not line:
            continue
        key, separator, rest = line.partition(":")
        if not separator:
            raise GenreListError("a genre list line has no colon")
        listed = [name.strip() for name in rest.split(";") if name.strip()]
        reason: str | None = None
        if key.startswith("-"):
            meaning: tuple[str, ...] = ()
            reason = LEFT_OUT_REASONS.get(key[1:].strip())
            if reason is None:
                raise GenreListError(
                    "a genre list leaves names out for no known reason"
                )
        elif two:
            meaning = tuple(part.strip() for part in key.split(" + "))
            if len(meaning) != 2 or not set(meaning) <= set(genres):
                raise GenreListError("a two-genre name states an unlisted genre")
        else:
            meaning = (key.strip(),)
            genres.append(key.strip())
            listed.insert(0, key.strip())
        for name in listed:
            folded = genre_name_key(name)
            if folded in names:
                raise GenreListError("a genre list gives one name twice")
            names[folded] = _ParsedName(name, meaning, reason)
    return tuple(genres), names


def parse_genre_list(text: str) -> GenreList:
    """Read a genre list's text, refusing any name given two meanings."""
    genres, names = _parse(text)
    return GenreList(
        genres, MappingProxyType({key: row.genres for key, row in names.items()})
    )


@cache
def starter_genre_list() -> GenreList:
    """The shipped list every library starts from."""
    return starter_effective_list().reader


def genre_id_for_starter(name: str) -> str:
    """The id of one starter genre: it carries no owner text and survives a rename."""
    return hashlib.sha256(f"starter-genre-v1\0{name}".encode()).hexdigest()


def genre_id_for_owner(library: str, revision: int) -> str:
    """The id of the genre an owner adds at one revision of a library's list."""
    return hashlib.sha256(f"owner-genre-v1\0{library}\0{revision}".encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class GenreMeaning:
    """What one name means: genres by id, left out for a reason, or unknown."""

    genres: tuple[str, ...] = ()
    reason: str | None = None

    @property
    def kind(self) -> str:
        if self.genres:
            return "genres"
        return "unknown" if self.reason is None else "left_out"


UNKNOWN: Final = GenreMeaning()


def _safe_name(name: object) -> bool:
    try:
        validate_projection_text(name, "genre name", MOST_NAME_LENGTH)
    except EvidenceValueError:
        return False
    return True


@dataclass(frozen=True, slots=True)
class GenreListChange:
    """One owner change to a library's list, as its ledger row holds it."""

    kind: str
    name: str | None = None
    name_key: str | None = None
    genre_id: str | None = None
    genres: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        named = self.name is not None and self.name_key is not None
        if (
            self.kind not in GENRE_LIST_CHANGES
            or (self.name is None) != (self.name_key is None)
            or (named and self.name_key != genre_name_key(str(self.name)))
            or (named and not _safe_name(self.name))
            or (self.genre_id is not None and not _GENRE_ID.fullmatch(self.genre_id))
            or (
                self.genres is not None
                and (
                    type(self.genres) is not tuple
                    or not 1 <= len(self.genres) <= MOST_GENRES_PER_NAME
                    or len(set(self.genres)) != len(self.genres)
                    or not all(
                        type(genre) is str and _GENRE_ID.fullmatch(genre)
                        for genre in self.genres
                    )
                )
            )
            or (self.genres is not None) != (self.kind == "map_name")
            or named != (self.kind in NAME_CHANGES | {"add_genre", "rename_genre"})
            or (self.genre_id is not None)
            != (
                self.kind in {"add_genre", "rename_genre", "remove_genre", "undo_genre"}
            )
        ):
            raise GenreListError("a genre list change is invalid")


@dataclass(frozen=True, slots=True)
class GenreRow:
    """One genre of a library's list; a removed starter genre stays listed."""

    id: str
    name: str
    starter_name: str | None
    state: str


@dataclass(frozen=True, slots=True)
class NameRow:
    """One known name: its display spelling, its meaning, the starter's, and
    whether the owner's own row sets it."""

    name: str
    meaning: GenreMeaning
    starter: GenreMeaning | None
    mine: bool


@dataclass(frozen=True, slots=True)
class EffectiveGenreList:
    """A library's list: the starter list with the owner's changes on top.

    `reader` is the one object every proposal reading of this list receives.
    """

    reader: GenreList
    genres: tuple[GenreRow, ...]
    names: Mapping[str, NameRow]
    owner_rows: int

    def __post_init__(self) -> None:
        live = {row.id for row in self.genres if row.state != "removed"}
        if any(
            genre not in live
            for row in self.names.values()
            for genre in row.meaning.genres
        ):
            raise GenreListError("a name means a genre the list does not hold")

    def genre(self, genre_id: str) -> GenreRow | None:
        return next((row for row in self.genres if row.id == genre_id), None)

    def live_genre_keys(self) -> Mapping[str, str]:
        """Each live genre's own name key, with its id."""
        return {
            genre_name_key(row.name): row.id
            for row in self.genres
            if row.state != "removed"
        }


@cache
def _starter() -> tuple[tuple[str, ...], Mapping[str, _ParsedName]]:
    genres, names = _parse(STARTER_GENRE_LIST_TEXT)
    return genres, MappingProxyType(names)


def _starter_meaning(row: _ParsedName) -> GenreMeaning:
    if row.reason is not None:
        return GenreMeaning(reason=row.reason)
    return GenreMeaning(tuple(genre_id_for_starter(name) for name in row.genres))


@cache
def starter_effective_list() -> EffectiveGenreList:
    """The shipped list, with no change of the owner's."""
    return apply_genre_list_changes(())


def apply_genre_list_changes(changes: Iterable[GenreListChange]) -> EffectiveGenreList:
    """Fold a library's changes, in revision order, onto the starter list."""
    starter_genres, starter_names = _starter()
    # The owner's current rows: one per genre and one per name.
    renamed: dict[str, str] = {}
    removed: set[str] = set()
    added: dict[str, str] = {}
    named: dict[str, tuple[str, GenreMeaning]] = {}
    # The names a rename took from a genre, each with the genre it still means.
    # The latest answer for a name wins: its own, or the genre that took it.
    former: dict[str, tuple[str, str]] = {}
    starter_ids = {genre_id_for_starter(name): name for name in starter_genres}
    for change in changes:
        genre_id = str(change.genre_id)
        if change.name_key is not None:
            former.pop(change.name_key, None)
        if change.kind == "add_genre":
            added[genre_id] = str(change.name)
        elif change.kind == "rename_genre":
            held = added if genre_id in added else renamed
            name = held.get(genre_id, starter_ids.get(genre_id, str(change.name)))
            held[genre_id] = str(change.name)
            if (key := genre_name_key(name)) != change.name_key:
                former[key] = (name, genre_id)
        elif change.kind == "remove_genre":
            if added.pop(genre_id, None) is None:
                removed.add(genre_id)
        elif change.kind == "undo_genre":
            renamed.pop(genre_id, None)
            removed.discard(genre_id)
            former = {key: row for key, row in former.items() if row[1] != genre_id}
        elif change.kind == "undo_name":
            named.pop(str(change.name_key), None)
        else:
            meaning = (
                GenreMeaning(tuple(change.genres or ()))
                if change.kind == "map_name"
                else GenreMeaning(reason=OWNER_LEFT_OUT)
                if change.kind == "leave_out"
                else UNKNOWN
            )
            named[str(change.name_key)] = (str(change.name), meaning)
    genres = tuple(
        GenreRow(
            genre_id,
            renamed.get(genre_id, name),
            name,
            "removed"
            if genre_id in removed
            else "renamed"
            if genre_id in renamed
            else "starter",
        )
        for genre_id, name in starter_ids.items()
    ) + tuple(
        GenreRow(genre_id, name, None, "added") for genre_id, name in added.items()
    )
    live = {row.id: row for row in genres if row.state != "removed"}
    names: dict[str, NameRow] = {
        key: NameRow(row.name, meaning, meaning, False)
        for key, row in starter_names.items()
        for meaning in (_starter_meaning(row),)
    }
    for key, (name, meaning) in named.items():
        starter = names.get(key)
        names[key] = NameRow(
            name if starter is None else starter.name,
            meaning,
            None if starter is None else starter.starter,
            True,
        )
    # A renamed genre keeps its former names, until an answer gives one another
    # meaning; one the list reads that way already needs no row of its own.
    kept_names = set(named)
    for key, (name, genre_id) in former.items():
        starter = names.get(key)
        meaning = GenreMeaning((genre_id,))
        if genre_id in live and (starter is None or starter.meaning != meaning):
            names[key] = NameRow(
                name if starter is None else starter.name,
                meaning,
                None if starter is None else starter.starter,
                True,
            )
            kept_names.add(key)
    # A genre's own name always means that genre.
    for genre_row in live.values():
        key = genre_name_key(genre_row.name)
        prior = names.get(key)
        names[key] = NameRow(
            genre_row.name if prior is None else prior.name,
            GenreMeaning((genre_row.id,)),
            None if prior is None else prior.starter,
            False if prior is None else prior.mine,
        )
    # A genre that is gone leaves the names that meant only it unknown.
    for key, name_row in names.items():
        kept = tuple(genre for genre in name_row.meaning.genres if genre in live)
        if kept != name_row.meaning.genres:
            names[key] = NameRow(
                name_row.name,
                GenreMeaning(kept) if kept else UNKNOWN,
                name_row.starter,
                name_row.mine,
            )
    reader = GenreList(
        tuple(genre_row.name for genre_row in live.values()),
        MappingProxyType(
            {
                key: tuple(live[genre].name for genre in name_row.meaning.genres)
                for key, name_row in names.items()
                if name_row.meaning.kind != "unknown"
            }
        ),
    )
    return EffectiveGenreList(
        reader,
        genres,
        MappingProxyType(names),
        len(kept_names) + len(added) + len(renamed.keys() | removed),
    )


def refuse_genre_list_change(
    effective: EffectiveGenreList, change: GenreListChange
) -> str | None:
    """The closed code a change is refused with, or None when it may be kept.

    The store refuses a stale revision and a full change log itself; this
    reads only what the change does to the list it is made on.
    """
    live_keys = effective.live_genre_keys()
    genre = None if change.genre_id is None else effective.genre(change.genre_id)
    if change.kind in NAME_CHANGES:
        if change.name_key in live_keys:
            return "genre_exists"
        row = effective.names.get(str(change.name_key))
        if change.kind == "undo_name" and (row is None or not row.mine):
            return "invalid"
        if change.kind == "map_name":
            if any(
                (target := effective.genre(genre_id)) is None
                or target.state == "removed"
                for genre_id in change.genres or ()
            ):
                return "invalid"
    elif change.kind == "add_genre":
        if genre is not None:
            return "invalid"
        if change.name_key in live_keys:
            return "genre_exists"
    else:
        if genre is None:
            return "invalid"
        if change.kind == "rename_genre":
            if genre.state == "removed" or genre.name == change.name:
                return "invalid"
            if live_keys.get(str(change.name_key), genre.id) != genre.id:
                return "genre_exists"
        elif change.kind == "remove_genre" and genre.state == "removed":
            return "invalid"
        elif change.kind == "undo_genre" and genre.state not in {"renamed", "removed"}:
            return "invalid"
    return None


@dataclass(frozen=True, slots=True)
class GenreAnswer:
    """The owner's answer for one name, as it is applied to the works that
    hold it: the genres it means, in the order the list shows them, or none
    when the list leaves it out (ADR-0118 decisions 7 and 8)."""

    name_key: str
    genres: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AppliedGenreAnswer:
    """One work an owner request applies an answer to: the request's ledger
    row, the library and list revision it was given at, and the work's place
    in its listing. The decision recorded with it is bound to `answer`."""

    application_id: str
    library: str
    revision: int
    answer: GenreAnswer
    position: int


GENRE_ANSWER_SKIPS: Final = ("changed", "no_other_genre", "full")


class GenreAnswerSkipped(Exception):
    """A work the answer cannot change: it holds no value the answer covers
    (`changed`), it would hold no genre (`no_other_genre`), or more than a
    field takes (`full`)."""

    def __init__(self, outcome: str) -> None:
        if outcome not in GENRE_ANSWER_SKIPS:
            raise ValueError("genre answer skip is invalid")
        super().__init__(outcome)
        self.outcome = outcome


def apply_genre_answer(current: object, answer: GenreAnswer) -> tuple[str, ...]:
    """A work's genres with the answer applied: each value whose key is the
    name's is replaced, where the first of them stood, by the answer's genres,
    or removed when the answer leaves it out.

    An answer genre whose key another value already has is left out, so the
    work's own spelling stays. Nothing else is removed, reordered or
    respelled, and a field is never emptied (ADR-0118 decision 9).
    """
    values = (
        [item for item in current if type(item) is str] if type(current) is list else []
    )
    covered = [genre_name_key(value) == answer.name_key for value in values]
    if not any(covered):
        raise GenreAnswerSkipped("changed")
    kept = {
        genre_name_key(value)
        for value, is_covered in zip(values, covered, strict=True)
        if not is_covered
    }
    result: list[str] = []
    inserted = False
    for value, is_covered in zip(values, covered, strict=True):
        if not is_covered:
            result.append(value)
        elif not inserted:
            inserted = True
            for genre in answer.genres:
                key = genre_name_key(genre)
                if key not in kept:
                    kept.add(key)
                    result.append(genre)
    if not result:
        raise GenreAnswerSkipped("no_other_genre")
    if len(result) > MOST_HELD_GENRES:
        raise GenreAnswerSkipped("full")
    return tuple(result)


def tidy_genres(
    current: Iterable[str], offered: Iterable[str], genre_list: GenreList
) -> tuple[str, ...]:
    """A work's genres tidied through the list, with the offered genres added.

    Each present name is read in its place: a name the list does not know
    stays, one it leaves out is removed, and any other is replaced by its
    genres. A name the list reads as one genre of the same key, such as
    "fantasy" for Fantasy, keeps the spelling it is stored in, so nothing is
    written only to respell it. The offered genres
    the result does not hold follow, in their order. A genre whose key the
    result already holds is not added again, and nothing is reordered. A result with no genre keeps the present names
    (ADR-0118 decision 9).
    """
    present = tuple(current)
    result: list[str] = []
    held: set[str] = set()
    for value in present:
        read = genre_list.read(value)
        if read is not None and [genre_name_key(value)] == list(
            map(genre_name_key, read)
        ):
            read = (value,)
        for genre in (value,) if read is None else read:
            key = genre_name_key(genre)
            if read is None or key not in held:
                held.add(key)
                result.append(genre)
    for genre in offered:
        key = genre_name_key(genre)
        if key not in held:
            held.add(key)
            result.append(genre)
    return tuple(result) if result else present


def replace_genres(
    current: Iterable[str], offered: Iterable[str], genre_list: GenreList
) -> tuple[str, ...]:
    """The genres Replace writes: the offered genres alone, so a present name
    the list does not know is removed too (ADR-0118 decision 9)."""
    return tuple(offered)


def genres_option_reads_held_names(option: str) -> bool:
    """Whether Automatic's genres value under ``option``, with or without an
    audiobook reason such as ``add:audiobook_genres_replace``, reads the names
    the work holds through the list, so a change that reads one of them
    otherwise moves it (#1347 S8).

    Only Tidy and add does: it renames, drops and keeps them. Fill only writes
    only to an empty field, and its audiobook format-word rule reads no list.
    Replace writes the offered genres alone; were it to keep the unknown names
    it now removes, it would read them too and belong here.
    """
    return option.split(":", 1)[0] == "add"


def genre_name_digest(name_key: str) -> str:
    """The token a name travels as and is stored by: its key's digest."""
    return hashlib.sha256(name_key.encode("utf-8")).hexdigest()


def _text_values(rows: object, kind: str, value: str) -> list[str]:
    if type(rows) is not list:
        return []
    return [
        text
        for row in rows
        if type(row) is dict
        and row.get("kind") == kind
        and row.get("state") == "valid"
        and type(text := row.get(value)) is str
    ]


def report_genre_names(
    fields: object, providers: object, local_claims: object
) -> tuple[tuple[str, str], ...]:
    """Each genres value one report's target holds (`held`), and each a list
    reading can read from its sources (`offered`), from the report document's
    own parts: every valid provider genre, every valid Audnexus tag and every
    valid local genre. It is a superset of what the reading admits, so it
    names every value a list change can read differently (#1347)."""
    pairs: set[tuple[str, str]] = set()
    for field in fields if type(fields) is list else ():
        if (
            type(field) is dict
            and field.get("destination") == "genres"
            and field.get("state") == "value"
            and type(field.get("value")) is list
        ):
            pairs.update(
                ("held", value) for value in field["value"] if type(value) is str
            )
    for provider in providers if type(providers) is list else ():
        audnexus = type(provider) is dict and provider.get("authority") == "audnexus"
        # A record only a wider Book matching level reads names its genres too.
        for candidate in (
            row
            for part in ("candidates", "identity_refused_candidates")
            for rows in (provider.get(part) if type(provider) is dict else None,)
            for row in (rows if type(rows) is list else ())
        ):
            claims = candidate.get("claims") if type(candidate) is dict else None
            pairs.update(
                ("offered", value) for value in _text_values(claims, "genre", "value")
            )
            if audnexus:
                pairs.update(
                    ("offered", value) for value in _text_values(claims, "tag", "value")
                )
    pairs.update(
        ("offered", value) for value in _text_values(local_claims, "genre", "canonical")
    )
    return tuple(sorted(pair for pair in pairs if genre_name_key(pair[1])))


def changed_genre_list(
    effective: EffectiveGenreList,
    prior: Iterable[GenreListChange],
    change: GenreListChange,
    *,
    replace: bool = True,
) -> EffectiveGenreList | str:
    """The list after `change`, or the closed code it is refused with.

    Without `replace`, mapping a name the list already reads (to genres or
    left out) is refused, so the owner confirms before a meaning is lost; a
    genre's own name answers `genre_exists` first.
    """
    refused = refuse_genre_list_change(effective, change)
    if refused == "genre_exists":
        return refused
    if (
        change.kind == "map_name"
        and not replace
        and effective.reader.read(str(change.name)) is not None
    ):
        return "name_has_meaning"
    if refused is not None:
        return refused
    after = apply_genre_list_changes((*prior, change))
    keys = [genre_name_key(row.name) for row in after.genres if row.state != "removed"]
    if len(keys) != len(set(keys)):
        # An undo would give two live genres one name.
        return "genre_exists"
    if after.owner_rows > MOST_OWNER_ROWS:
        return "owner_rows_full"
    return after


__all__ = [
    "GENRE_LIST_CHANGES",
    "LEFT_OUT_REASONS",
    "MOST_NAME_LENGTH",
    "MOST_OWNER_ROWS",
    "OWNER_LEFT_OUT",
    "UNKNOWN",
    "EffectiveGenreList",
    "GenreList",
    "GenreListChange",
    "GenreListError",
    "GenreMeaning",
    "GenreRow",
    "NameRow",
    "GENRE_ANSWER_SKIPS",
    "AppliedGenreAnswer",
    "MOST_HELD_GENRES",
    "GenreAnswer",
    "GenreAnswerSkipped",
    "apply_genre_answer",
    "apply_genre_list_changes",
    "changed_genre_list",
    "genre_id_for_owner",
    "genre_id_for_starter",
    "genre_name_digest",
    "genre_name_key",
    "genres_option_reads_held_names",
    "parse_genre_list",
    "refuse_genre_list_change",
    "replace_genres",
    "report_genre_names",
    "starter_effective_list",
    "starter_genre_list",
    "tidy_genres",
]
