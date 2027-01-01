"""Library → Genres: each library's genre list and the owner's changes to it.

A library's list is the shipped list with the owner's changes on top (ADR-0118
decision 3). The store keeps the changes as ledger rows and the genre names
each report holds or is sent; this module counts them through the list's own
reader, bounds every response, and turns a request into one change the store
checks again and keeps in one transaction. A listed name travels as the token
`genre_name_digest` gives it, never as its text; a name the owner types is
refused, never repaired, unless it is in its one canonical spelling.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final, Literal, Protocol

from mechanical_librarian.application.failure_diagnostics import emit_owner_events
from mechanical_librarian.application.genre_answers import (
    GenreAnswerStore,
    genre_answer_offer,
)
from mechanical_librarian.application.review_web import (
    ReviewWebError,
    _decode_cursor,
    _encode_cursor,
    library_work_id,
)
from mechanical_librarian.domain.evidence_bounds import (
    EvidenceValueError,
    validate_projection_text,
)
from mechanical_librarian.domain.genre_list import (
    GENRE_LIST_CHANGES,
    MOST_NAME_LENGTH,
    EffectiveGenreList,
    GenreMeaning,
    genre_name_digest,
    genre_name_key,
)
from mechanical_librarian.domain.validation import owner_text_value

ReviewGenreListSchemaVersion = Literal["review-genre-list-v1"]
ReviewGenreUnknownSchemaVersion = Literal["review-genre-unknown-v1"]
ReviewGenreSearchSchemaVersion = Literal["review-genre-search-v1"]
ReviewGenreWorksSchemaVersion = Literal["review-genre-works-v2"]
GenreListChangeSchemaVersion = Literal["genre-list-change-v1"]
REVIEW_GENRE_LIST_SCHEMA: Final[ReviewGenreListSchemaVersion] = "review-genre-list-v1"
REVIEW_GENRE_UNKNOWN_SCHEMA: Final[ReviewGenreUnknownSchemaVersion] = (
    "review-genre-unknown-v1"
)
REVIEW_GENRE_SEARCH_SCHEMA: Final[ReviewGenreSearchSchemaVersion] = (
    "review-genre-search-v1"
)
REVIEW_GENRE_WORKS_SCHEMA: Final[ReviewGenreWorksSchemaVersion] = (
    "review-genre-works-v2"
)
GENRE_LIST_CHANGE_SCHEMA: Final[GenreListChangeSchemaVersion] = "genre-list-change-v1"
GENRE_UNKNOWN_PER_PAGE: Final = 100
GENRE_SEARCH_NAMES: Final = 40
GENRE_WORKS_SHOWN: Final = 4
GENRE_NAME_LENGTH: Final = MOST_NAME_LENGTH
GENRE_QUERY_LENGTH: Final = 512
# ADR-0118 decision 12 and Q-3: the changes one library's list keeps.
MOST_GENRE_LIST_CHANGES: Final = 20_000
_UNKNOWN_CURSOR = "genre-unknown"


class GenreListRefused(Exception):
    """A request refused with one closed code, before any row is written."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class GenreNameUse:
    """One genres value one work holds (`held`) or a source sends (`offered`)."""

    work: str
    origin: Literal["held", "offered"]
    name: str
    name_key: str


@dataclass(frozen=True, slots=True)
class GenreWork:
    connection: str
    item_id: str
    title: str | None
    authors: tuple[str, ...]
    review_case_id: str | None


@dataclass(frozen=True, slots=True)
class GenreListChangeRequest:
    """One change as the owner asked for it; the store resolves a token and
    checks it against the list at the revision it names."""

    library: str
    revision: int
    change: str
    name: str | None = None
    name_token: str | None = None
    genre_id: str | None = None
    genres: tuple[str, ...] | None = None
    replace: bool = False

    def digest(self) -> str:
        return hashlib.sha256(
            json.dumps(
                {
                    "library": self.library,
                    "revision": self.revision,
                    "change": self.change,
                    "name": self.name,
                    "name_token": self.name_token,
                    "genre_id": self.genre_id,
                    "genres": None if self.genres is None else list(self.genres),
                    "replace": self.replace,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("ascii")
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class GenreListChangeOutcome:
    revision: int
    replayed: bool
    restarted: int


class GenreListStore(GenreAnswerStore, Protocol):
    def read_genre_name_uses(self, library: str) -> tuple[GenreNameUse, ...]: ...
    def read_genre_works(
        self, library: str, name_token: str, limit: int, offset: int = 0
    ) -> tuple[int, tuple[GenreWork, ...]]: ...
    def record_genre_list_change(
        self,
        request: GenreListChangeRequest,
        idempotency_digest: str,
        created_at: int,
    ) -> GenreListChangeOutcome: ...


Labels = Mapping[tuple[str, str], str]


@dataclass(slots=True)
class _Name:
    """One name key's uses in a library, and the form it is shown by."""

    forms: Counter[str] = field(default_factory=Counter)
    held: set[str] = field(default_factory=set)
    sent: set[str] = field(default_factory=set)

    def shown(self) -> str:
        return min(self.forms, key=lambda form: (-self.forms[form], form))

    def works(self) -> int:
        return len(self.held | self.sent)


def _uses(uses: tuple[GenreNameUse, ...]) -> dict[str, _Name]:
    names: dict[str, _Name] = {}
    for use in uses:
        name = names.setdefault(use.name_key, _Name())
        name.forms[use.name] += 1
        (name.held if use.origin == "held" else name.sent).add(use.work)
    return names


def _meaning(meaning: GenreMeaning) -> dict[str, object]:
    if meaning.kind == "genres":
        return {"kind": "genres", "genres": list(meaning.genres)}
    if meaning.kind == "left_out":
        return {"kind": "left_out", "reason": meaning.reason}
    return {"kind": "unknown"}


@dataclass(frozen=True, slots=True)
class _Reading:
    """One library's list and its names, read once for one response."""

    revision: int
    effective: EffectiveGenreList
    names: dict[str, _Name]

    def unknown(self) -> list[tuple[str, _Name]]:
        """The names no reading knows, most used first, then by code point."""
        unknown = [
            (key, name)
            for key, name in self.names.items()
            if self.effective.reader.read(name.shown()) is None
        ]
        return sorted(unknown, key=lambda item: (-item[1].works(), item[1].shown()))

    def known(self) -> list[tuple[str, str, GenreMeaning, bool, int]]:
        """The names the list knows, a live genre's own name aside."""
        genres = self.effective.live_genre_keys()
        return [
            (key, row.name, row.meaning, row.mine, self._works(key))
            for key, row in sorted(self.effective.names.items())
            if key not in genres
        ]

    def _works(self, key: str) -> int:
        name = self.names.get(key)
        return 0 if name is None else name.works()

    def genre_works(self) -> dict[str, int]:
        """The works holding or sent any value whose reading has each genre."""
        by_name = {
            row.name: row.id for row in self.effective.genres if row.state != "removed"
        }
        works: dict[str, set[str]] = {genre: set() for genre in by_name.values()}
        for name in self.names.values():
            for genre in self.effective.reader.read(name.shown()) or ():
                works[by_name[genre]] |= name.held | name.sent
        return {genre: len(items) for genre, items in works.items()}


def _unknown_row(key: str, name: _Name) -> dict[str, object]:
    return {
        "token": genre_name_digest(key),
        "name": name.shown(),
        "held": len(name.held),
        "offered": len(name.sent - name.held),
    }


def _typed_name(value: str) -> str:
    if len(value) > GENRE_NAME_LENGTH:
        raise GenreListRefused("name_too_long")
    try:
        validate_projection_text(value, "genre name", GENRE_NAME_LENGTH)
    except EvidenceValueError:
        raise GenreListRefused("name_unsafe") from None
    if not owner_text_value(value):
        raise GenreListRefused("name_unsafe")
    if not genre_name_key(value):  # only marks the list does not count
        raise GenreListRefused("invalid")
    return value


_NAMED = frozenset({"map_name", "leave_out", "make_unknown", "undo_name", "add_genre"})


def _shaped(request: GenreListChangeRequest) -> None:
    """Refuse a request whose fields do not fit its change (precedence 5)."""
    named = (request.name is None) != (request.name_token is None)
    if request.change not in GENRE_LIST_CHANGES or (
        request.genres is not None
        and (
            not 1 <= len(request.genres) <= 2
            or len(set(request.genres)) != len(request.genres)
        )
    ):
        raise GenreListRefused("invalid")
    if request.change in _NAMED:
        fits = named and request.genre_id is None
    elif request.change == "rename_genre":
        fits = (
            request.genre_id is not None
            and request.name is not None
            and request.name_token is None
        )
    else:
        fits = (
            request.genre_id is not None
            and request.name is None
            and request.name_token is None
        )
    if not fits or (request.genres is not None) != (request.change == "map_name"):
        raise GenreListRefused("invalid")


class GenreLists:
    """Reads one library's genre list and keeps the owner's changes to it."""

    def __init__(
        self,
        store: GenreListStore,
        clock: Callable[[], float],
        consented: Callable[[str, str], bool] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        # Whether a library has genres consent, which a press's unplanned
        # writes are counted by; without a writer none has.
        self._consented = consented or (lambda _connection, _library: False)

    @staticmethod
    def _library(labels: Labels, library: str | None) -> str | None:
        configured = {name: label for (_, name), label in labels.items()}
        if library is None:
            return (
                min(configured, key=lambda name: (configured[name], name))
                if configured
                else None
            )
        if library not in configured:
            raise GenreListRefused("library_unknown")
        return library

    def _read(self, library: str) -> _Reading:
        revision, effective = self._store.read_genre_list(library)
        return _Reading(
            revision, effective, _uses(self._store.read_genre_name_uses(library))
        )

    @staticmethod
    def _libraries(labels: Labels) -> list[dict[str, str]]:
        return sorted(
            (
                {"library": library, "label": label}
                for (_, library), label in labels.items()
            ),
            key=lambda item: (item["label"], item["library"]),
        )

    def summary(self, labels: Labels, library: str | None) -> dict[str, object]:
        chosen = self._library(labels, library)
        libraries = self._libraries(labels)
        if chosen is None:
            return {
                "schema_version": REVIEW_GENRE_LIST_SCHEMA,
                "library": None,
                "libraries": libraries,
                "revision": 0,
                "owner_rows": 0,
                "genres": [],
                "names": [],
                "unknown": {"total": 0, "names": [], "cursor": None},
            }
        reading = self._read(chosen)
        works = reading.genre_works()
        unknown = reading.unknown()
        return {
            "schema_version": REVIEW_GENRE_LIST_SCHEMA,
            "library": chosen,
            "libraries": libraries,
            "revision": reading.revision,
            "owner_rows": reading.effective.owner_rows,
            "genres": [
                {
                    "id": row.id,
                    "name": row.name,
                    "starter_name": row.starter_name,
                    "state": row.state,
                    "works": works.get(row.id, 0),
                }
                for row in reading.effective.genres
            ],
            "names": [
                {
                    "token": genre_name_digest(key),
                    "name": name,
                    "meaning": _meaning(meaning),
                    "starter": None
                    if (starter := reading.effective.names[key].starter) is None
                    else _meaning(starter),
                    "mine": mine,
                    "works": count,
                }
                for key, name, meaning, mine, count in reading.known()
            ],
            "unknown": self._unknown_page(chosen, reading, unknown, 0),
        }

    @staticmethod
    def _unknown_page(
        library: str,
        reading: _Reading,
        unknown: list[tuple[str, _Name]],
        offset: int,
    ) -> dict[str, object]:
        end = offset + GENRE_UNKNOWN_PER_PAGE
        return {
            "total": len(unknown),
            "names": [_unknown_row(key, name) for key, name in unknown[offset:end]],
            "cursor": f"{reading.revision}."
            + _encode_cursor(end, _UNKNOWN_CURSOR, library, str(reading.revision))
            if end < len(unknown)
            else None,
        }

    def unknown(
        self, labels: Labels, library: str, cursor: str | None, name: str | None = None
    ) -> dict[str, object]:
        chosen = self._library(labels, library)
        assert chosen is not None
        reading = self._read(chosen)
        offset = 0
        if cursor is not None:
            revision, dot, rest = cursor.partition(".")
            if not dot or re.fullmatch(r"[0-9]{1,5}", revision) is None:
                raise GenreListRefused("invalid")
            if int(revision) != reading.revision:
                raise GenreListRefused("genre_list_changed")
            try:
                offset = _decode_cursor(
                    rest, _UNKNOWN_CURSOR, chosen, str(reading.revision)
                )
            except ReviewWebError:
                raise GenreListRefused("invalid") from None
        if name is not None:
            if cursor is not None or re.fullmatch(r"[0-9a-f]{64}", name) is None:
                raise GenreListRefused("invalid")
            unknown = [
                (key, value)
                for key, value in reading.unknown()
                if genre_name_digest(key) == name
            ]
        else:
            unknown = reading.unknown()
        page = self._unknown_page(chosen, reading, unknown, offset)
        return {
            "schema_version": REVIEW_GENRE_UNKNOWN_SCHEMA,
            "library": chosen,
            "revision": reading.revision,
            **page,
        }

    def search(self, labels: Labels, library: str, query: str) -> dict[str, object]:
        text = query.strip()
        if not 1 <= len(text) <= GENRE_QUERY_LENGTH:
            raise GenreListRefused("invalid")
        chosen = self._library(labels, library)
        assert chosen is not None
        reading = self._read(chosen)
        folded = genre_name_key(text)
        live = reading.effective.live_genre_keys()
        genres = [
            row.id
            for row in reading.effective.genres
            if row.state != "removed" and folded in genre_name_key(row.name)
        ]
        found: list[tuple[str, str, GenreMeaning, bool, int]] = [
            item for item in reading.known() if folded in item[0]
        ]
        found += [
            (key, name.shown(), GenreMeaning(), False, name.works())
            for key, name in reading.unknown()
            if folded in key and key not in reading.effective.names
        ]
        found.sort(key=lambda item: (item[0] != folded, -item[4], item[1]))
        exact = next((item for item in found if item[0] == folded), None)
        return {
            "schema_version": REVIEW_GENRE_SEARCH_SCHEMA,
            "library": chosen,
            "revision": reading.revision,
            "genres": genres,
            "names": [
                {
                    "token": genre_name_digest(key),
                    "name": name,
                    "meaning": _meaning(meaning),
                    "mine": mine,
                    "works": count,
                }
                for key, name, meaning, mine, count in found[:GENRE_SEARCH_NAMES]
            ],
            "names_total": len(found),
            "exact_genre_id": live.get(folded),
            "exact_token": None if exact is None else genre_name_digest(exact[0]),
        }

    def works(
        self, labels: Labels, library: str, token: str, page: int = 1
    ) -> dict[str, object]:
        chosen = self._library(labels, library)
        assert chosen is not None
        total, works = self._store.read_genre_works(
            chosen, token, GENRE_WORKS_SHOWN, (page - 1) * GENRE_WORKS_SHOWN
        )
        return {
            "schema_version": REVIEW_GENRE_WORKS_SCHEMA,
            "library": chosen,
            "total": total,
            "works": [
                {
                    "connection": work.connection,
                    "item_id": work.item_id,
                    "title": work.title or "Untitled",
                    "authors": list(work.authors),
                    "review_case_id": work.review_case_id,
                    "work_id": library_work_id(work.connection, chosen, work.item_id),
                }
                for work in works[:GENRE_WORKS_SHOWN]
            ],
            # Expanding the list never changes which works Apply would reach.
            "apply": None
            if page > 1
            else genre_answer_offer(
                self._store,
                chosen,
                token,
                total,
                self._consented,
                int(self._clock()),
            ),
        }

    def change(
        self,
        labels: Labels,
        request: GenreListChangeRequest,
        idempotency_key: str,
    ) -> dict[str, object]:
        """Keep one change, or refuse it with one closed code; one event either way."""
        outcome: GenreListChangeOutcome | None = None
        code = "failed"
        try:
            _shaped(request)
            if request.name is not None:
                _typed_name(request.name)
            self._library(labels, request.library)
            outcome = self._store.record_genre_list_change(
                request,
                hashlib.sha256(
                    f"{GENRE_LIST_CHANGE_SCHEMA}\0{idempotency_key}".encode()
                ).hexdigest(),
                int(self._clock()),
            )
            code = "replayed" if outcome.replayed else "recorded"
        except GenreListRefused as refused:
            code = refused.code
            raise
        finally:
            emit_owner_events(
                genre_list_change_event,
                action=request.change,
                outcome=code,
                restarted=0 if outcome is None else outcome.restarted,
            )
        return {
            "schema_version": GENRE_LIST_CHANGE_SCHEMA,
            "library": request.library,
            "revision": outcome.revision,
            "replayed": outcome.replayed,
            "restarted": outcome.restarted,
        }


def genre_list_change_event(
    *, action: str, outcome: str, restarted: int
) -> tuple[dict[str, object]]:
    """One genre list change's kind, closed outcome and works prepared again.
    Never a name, a genre or a library."""
    return (
        {
            "event": "genre_list_change",
            "action": action,
            "outcome": outcome,
            "restarted": restarted,
        },
    )


__all__ = [
    "GENRE_LIST_CHANGE_SCHEMA",
    "GENRE_NAME_LENGTH",
    "GENRE_QUERY_LENGTH",
    "GENRE_SEARCH_NAMES",
    "GENRE_UNKNOWN_PER_PAGE",
    "GENRE_WORKS_SHOWN",
    "MOST_GENRE_LIST_CHANGES",
    "REVIEW_GENRE_LIST_SCHEMA",
    "REVIEW_GENRE_SEARCH_SCHEMA",
    "REVIEW_GENRE_UNKNOWN_SCHEMA",
    "REVIEW_GENRE_WORKS_SCHEMA",
    "GenreListChangeOutcome",
    "GenreListChangeRequest",
    "GenreListChangeSchemaVersion",
    "GenreListRefused",
    "GenreListStore",
    "GenreLists",
    "GenreNameUse",
    "GenreWork",
    "ReviewGenreListSchemaVersion",
    "ReviewGenreSearchSchemaVersion",
    "ReviewGenreUnknownSchemaVersion",
    "ReviewGenreWorksSchemaVersion",
    "genre_list_change_event",
]
