"""Validated stored documents held by their exact text (#1231, #2115)."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from collections.abc import Callable
from threading import Lock
from typing import TypeVar, cast

from mechanical_librarian.domain.genre_list import EffectiveGenreList, GenreList
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import (
    LevelFills,
    ProposalSet,
    evaluate_report,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet

# Report text one store holds: twice the 2,300-work synthetic library's reports.
ACTIVITY_DOCUMENT_CHARACTERS = 48 * 1024 * 1024
# Case, proposal and outcome text, and evaluations, held apart from reports so
# a walk over review documents never evicts the reports Activity reuses.
REVIEW_DOCUMENT_CHARACTERS = 8 * 1024 * 1024

_T = TypeVar("_T")
_MISSING = object()


class _Bucket:
    """Entries least recently used first, within ``bound`` characters."""

    __slots__ = ("bound", "characters", "entries")

    def __init__(self, bound: int) -> None:
        self.bound = bound
        self.characters = 0
        self.entries: OrderedDict[tuple[object, ...], tuple[object, int]] = (
            OrderedDict()
        )


class ActivityDocuments:
    """What each exact stored document validated as, for the readers holding it.

    An entry is keyed by the SHA-256 of the document's exact text, so only that
    text finds it, and the text itself is not kept. Every held value is deeply
    immutable and is handed out as it is. A refusal is never held, so the same
    text is parsed again and refuses exactly as before; a value that is not a
    ``str`` is parsed without the store. Reports are held within
    ``report_characters`` of their text; cases, proposal sets, outcome sets and
    evaluations share ``review_characters``, so evicting them never evicts a
    report. Beyond either bound the least recently used entries are dropped.
    Each parser is looked up when it is called.
    """

    def __init__(
        self,
        report_characters: int = ACTIVITY_DOCUMENT_CHARACTERS,
        review_characters: int = REVIEW_DOCUMENT_CHARACTERS,
    ) -> None:
        self._lock = Lock()
        self._reports = _Bucket(report_characters)
        self._reviewed = _Bucket(review_characters)

    def report(self, document: str) -> MetadataReport:
        return self._parsed(self._reports, "report", document, MetadataReport.from_json)

    def proposal(self, document: str) -> ProposalSet:
        return self._parsed(self._reviewed, "proposal", document, ProposalSet.from_json)

    def outcome(self, document: str) -> ShadowOutcomeSet:
        return self._parsed(
            self._reviewed, "outcome", document, ShadowOutcomeSet.from_json
        )

    def case(self, document: str) -> ReviewCase:
        """A case, and the proposal set it validated under that set's own text."""
        key = self._key(self._reviewed, "case", document)
        if key is not None:
            held = self._held(self._reviewed, key)
            if held is not _MISSING:
                return cast(ReviewCase, held)
        value = ReviewCase.from_json(document)
        if key is not None:
            self._hold(self._reviewed, key, value, len(document))
            proposal = self._key(self._reviewed, "proposal", value.proposal_document)
            if proposal is not None:
                self._hold(
                    self._reviewed,
                    proposal,
                    value.proposal_set,
                    len(value.proposal_document),
                )
        return value

    def evaluation(
        self,
        report_document: str,
        report: MetadataReport,
        resolved_policy_id: str | None,
        policy_destinations: dict[str, str] | None,
        *,
        derived_epoch: int,
        genre_list_revision: int,
        genre_list: GenreList,
        reads_held_genres: bool,
        level_fills: LevelFills | None = None,
    ) -> str:
        """``evaluate_report(...).to_json()`` of one live set.

        The caller passes the ``report`` that ``report_document`` parsed to;
        the report is keyed by that text. The policy id, the destinations, the
        epoch, the revision of the report's library list `genre_list` is and
        the level fills and whether the policy reads held genres, which the
        caller reads on every call, complete the key. An
        input of any other type is evaluated without the store, so it refuses
        as before; a refusal is never held.
        """
        key = self._key(self._reviewed, "evaluation", report_document)
        if (
            key is None
            or (resolved_policy_id is not None and type(resolved_policy_id) is not str)
            or type(derived_epoch) is not int
            or type(genre_list_revision) is not int
            or type(reads_held_genres) is not bool
            or (level_fills is not None and type(level_fills) is not LevelFills)
            or (
                policy_destinations is not None
                and (
                    type(policy_destinations) is not dict
                    or any(
                        type(name) is not str or type(value) is not str
                        for name, value in policy_destinations.items()
                    )
                )
            )
        ):
            return evaluate_report(
                report,
                resolved_policy_id,
                policy_destinations,
                derived_epoch=derived_epoch,
                genre_list=genre_list,
                level_fills=level_fills,
                reads_held_genres=reads_held_genres,
            ).to_json()
        memo = (
            *key,
            resolved_policy_id,
            None
            if policy_destinations is None
            else tuple(sorted(policy_destinations.items())),
            derived_epoch,
            genre_list_revision,
            reads_held_genres,
            level_fills,
        )
        held = self._held(self._reviewed, memo)
        if held is not _MISSING:
            return cast(str, held)
        value = evaluate_report(
            report,
            resolved_policy_id,
            policy_destinations,
            derived_epoch=derived_epoch,
            genre_list=genre_list,
            level_fills=level_fills,
            reads_held_genres=reads_held_genres,
        ).to_json()
        self._hold(self._reviewed, memo, value, len(value))
        return value

    def genre_list(
        self,
        key: tuple[str, int, str],
        build: Callable[[], EffectiveGenreList],
    ) -> EffectiveGenreList:
        """One library's list at one revision, bound to the digest of the
        rows it folds; a build that refuses is never held (#1347)."""
        memo = ("genre_list", *key)
        held = self._held(self._reviewed, memo)
        if held is not _MISSING:
            return cast(EffectiveGenreList, held)
        value = build()
        # About what the list's names and genres would take as text.
        self._hold(
            self._reviewed, memo, value, 64 * (len(value.names) + len(value.genres))
        )
        return value

    def genre_list_content(
        self,
        connection: object,
        library: str,
        revision: int,
        read: Callable[[], str],
    ) -> str:
        """The digest of the rows one connection's list folds at a revision,
        read once for that connection (#1347). The rows a revision reaches
        never change in one database, and the entry holds the connection, so
        its id names no other while the entry lasts."""
        memo = ("genre_list_rows", id(connection), library, revision)
        held = self._held(self._reviewed, memo)
        if held is not _MISSING:
            bound, content = cast(tuple[object, str], held)
            if bound is connection:
                return content
        content = read()
        self._hold(self._reviewed, memo, (connection, content), 64)
        return content

    def forget_genre_list_contents(self, connection: object) -> None:
        """Drop what one connection read of its genre lists, after it wrote a
        change: a rolled-back row's revision may be written again."""
        with self._lock:
            entries = self._reviewed.entries
            for key in [
                key
                for key in entries
                if key[0] == "genre_list_rows" and key[1] == id(connection)
            ]:
                self._reviewed.characters -= entries.pop(key)[1]

    def _parsed(
        self, bucket: _Bucket, kind: str, document: str, parse: Callable[[str], _T]
    ) -> _T:
        key = self._key(bucket, kind, document)
        if key is None:
            return parse(document)
        held = self._held(bucket, key)
        if held is not _MISSING:
            return cast(_T, held)
        value = parse(document)
        self._hold(bucket, key, value, len(document))
        return value

    @staticmethod
    def _key(bucket: _Bucket, kind: str, document: object) -> tuple[str, str] | None:
        # Text the bucket could never hold is not hashed.
        if type(document) is not str or len(document) > bucket.bound:
            return None
        return kind, hashlib.sha256(
            document.encode("utf-8", "surrogatepass")
        ).hexdigest()

    def _held(self, bucket: _Bucket, key: tuple[object, ...]) -> object:
        with self._lock:
            entry = bucket.entries.get(key)
            if entry is None:
                return _MISSING
            bucket.entries.move_to_end(key)
            return entry[0]

    def _hold(
        self, bucket: _Bucket, key: tuple[object, ...], value: object, characters: int
    ) -> None:
        if characters > bucket.bound:
            return
        with self._lock:
            if key in bucket.entries:
                return
            bucket.entries[key] = (value, characters)
            bucket.characters += characters
            while bucket.characters > bucket.bound:
                bucket.characters -= bucket.entries.popitem(last=False)[1][1]
