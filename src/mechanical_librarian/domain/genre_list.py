"""Read the genre names sources send through a genre list (ADR-0118, #1347).

A genre list gives each known name one meaning: one genre on the list, two
when the name states both, or none when the list leaves it out. A name the
list does not know means nothing yet. Names are compared by the closed fold in
`genre_name_key`, never by distance, and a name means the same whichever
source sends it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType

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


def parse_genre_list(text: str) -> GenreList:
    """Read a genre list's text, refusing any name given two meanings."""
    genres: list[str] = []
    meanings: dict[str, tuple[str, ...]] = {}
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
        names = [name.strip() for name in rest.split(";") if name.strip()]
        if key.startswith("-"):
            meaning: tuple[str, ...] = ()
        elif two:
            meaning = tuple(part.strip() for part in key.split(" + "))
            if len(meaning) != 2 or not set(meaning) <= set(genres):
                raise GenreListError("a two-genre name states an unlisted genre")
        else:
            meaning = (key.strip(),)
            genres.append(key.strip())
            names.insert(0, key.strip())
        for name in names:
            folded = genre_name_key(name)
            if folded in meanings:
                raise GenreListError("a genre list gives one name twice")
            meanings[folded] = meaning
    return GenreList(tuple(genres), MappingProxyType(meanings))


@cache
def starter_genre_list() -> GenreList:
    """The shipped list every library starts from."""
    return parse_genre_list(STARTER_GENRE_LIST_TEXT)


__all__ = [
    "GenreList",
    "GenreListError",
    "genre_name_key",
    "parse_genre_list",
    "starter_genre_list",
]
