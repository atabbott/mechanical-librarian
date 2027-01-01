"""Library → Genres: the owner's answer for a name, applied to the works that
hold it, at most 200 a press (#1347, ADR-0118 decisions 7, 8 and 11).

One request records one ordinary owner decision for each work it reaches,
through `RecordHumanDecision.run` and every guard an answer on the case page
passes, each in its own write transaction. The work's genres are its present
genres with the name replaced in place by the genre or genres it means, or
removed when the list leaves it out; the store refuses a pinned work, one
whose genres the owner answered and one changed in Audiobookshelf inside the
transaction, and writes the row that binds the decision to the answer beside
it (ADR-0085 Amendment 10). The request's own ledger row names the answer,
the list revision and the spellings it covered; resent with the same key it
resumes the works that have no row yet, so no work is decided twice. Writes
stay with the continuous applier.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Final, Literal, Protocol, TypeVar

from mechanical_librarian.application.failure_diagnostics import emit_owner_events
from mechanical_librarian.application.review_web import ReviewWebError
from mechanical_librarian.domain.activity_records import genre_answer_words
from mechanical_librarian.domain.genre_list import (
    AppliedGenreAnswer,
    EffectiveGenreList,
    GenreAnswer,
    genre_name_digest,
    genre_name_key,
)
from mechanical_librarian.domain.review_case import ReviewCase, current_offer
from mechanical_librarian.domain.search_fold import search_fold

GenreAnswerApplicationSchemaVersion = Literal["genre-answer-application-v1"]
GENRE_ANSWER_APPLICATION_SCHEMA: Final[GenreAnswerApplicationSchemaVersion] = (
    "genre-answer-application-v1"
)
# The most works one press reaches (ADR-0118 decision 8).
MOST_APPLIED_WORKS: Final = 200
GENRE_ANSWER_OUTCOMES: Final = (
    "chosen",
    "no_case",
    "changed",
    "no_permission",
    "pinned",
    "owner_answer",
    "library_edit",
    "preparing",
    "no_other_genre",
    "full",
)
# How each refusal of one work's decision is counted (contract 3.1): a hold
# by its own name, a work being prepared again, and every other refusal the
# decision path gives an owner request as changed since it was listed.
_HELD = frozenset({"pinned", "owner_answer", "library_edit", "no_other_genre", "full"})
_PREPARING = frozenset({"genre_list_changed", "link_changed"})
_CHANGED = frozenset(
    {
        "changed",
        "stale",
        "offer_changed",
        "digest_mismatch",
        "invalid",
        "unsupported",
        "owner_value_invalid",
        "owner_value_unchanged",
        "not_found",
    }
)
_LIST_MOVED = "genre_answer_list_changed"
# A work another send of the same key reached first (#1347 S-1).
_ALREADY_REACHED = "already_reached"

T = TypeVar("T")
Work = tuple[str, str]


class GenreAnswerRefused(Exception):
    """A request refused whole with one closed code, before any row is written."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class GenreAnswerApplicationRow:
    """One application as its ledger row holds it."""

    application_id: str
    library: str
    revision: int
    name: str
    name_key: str
    genres: tuple[str, ...] | None
    group_digest: str
    listed: int
    idempotency_digest: str
    request_digest: str
    created_at: int

    @property
    def answer(self) -> GenreAnswer:
        return GenreAnswer(self.name_key, self.genres or ())


@dataclass(frozen=True, slots=True)
class GenreAnswerWorkState:
    """One work an application reached: its outcome and, when chosen, where
    its write stands (`changed`, `writing`, `stopped_connection`,
    `not_changed`) and its latest plan."""

    work: Work
    outcome: str
    write: str | None
    plan_id: str | None


@dataclass(frozen=True, slots=True)
class GenreAnswerRequest:
    """One press as the screen sends it: the works it listed, in order."""

    library: str
    revision: int
    name_token: str
    group_digest: str
    works: tuple[tuple[str, str, str | None], ...]

    def digest(self) -> str:
        return hashlib.sha256(
            json.dumps(
                {
                    "library": self.library,
                    "revision": self.revision,
                    "name_token": self.name_token,
                    "group_digest": self.group_digest,
                    "works": [list(work) for work in self.works],
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("ascii")
        ).hexdigest()


class GenreAnswerStore(Protocol):
    def read_genre_list(self, library: str) -> tuple[int, EffectiveGenreList]: ...
    def read_genre_answer_listing(
        self,
        library: str,
        token: str,
        name_key: str,
        genres: tuple[str, ...] | None,
        limit: int,
    ) -> tuple[int, tuple[tuple[str, str, str | None], ...]]: ...
    def read_genre_held_forms(self, library: str, token: str) -> tuple[str, ...]: ...
    def genre_answer_application(
        self,
        *,
        idempotency_digest: str | None = None,
        application_id: str | None = None,
    ) -> GenreAnswerApplicationRow | None: ...
    def latest_genre_answer_application(
        self, library: str, name_key: str, genres: tuple[str, ...] | None
    ) -> GenreAnswerApplicationRow | None: ...
    def begin_genre_answer_application(
        self, application: GenreAnswerApplicationRow
    ) -> None: ...
    def record_genre_answer_skip(
        self,
        application_id: str,
        work: Work,
        position: int,
        review_case_id: str | None,
        outcome: str,
        recorded_at: int,
    ) -> None: ...
    def genre_answer_work_states(
        self, application_id: str
    ) -> tuple[GenreAnswerWorkState, ...]: ...
    def genre_answer_work_outcome(
        self, application_id: str, work: Work
    ) -> tuple[str, str | None] | None: ...
    def genre_answer_hold(
        self, connection: str, library: str, item: str
    ) -> str | None: ...
    def current_work_review_case(
        self, connection: str, library: str, item: str
    ) -> str | None: ...
    def get_review_case(self, review_case_id: str) -> str: ...
    def review_case_level_offer(self, review_case_id: str) -> str | None: ...
    def review_case_genre_list_current(self, review_case_id: str) -> bool: ...
    def genres_ignored(self, library: str) -> bool: ...
    def field_effect_paused(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class _Applicable:
    revision: int
    name: str
    answer: GenreAnswer
    genres: tuple[str, ...] | None


def applicable_answer(
    revision: int, effective: EffectiveGenreList, token: str
) -> _Applicable | None:
    """The owner's own answer a token names, when it can be applied: it maps
    the name to genres or leaves it out, and no genre it means is the name
    itself (contract 2.2)."""
    key = next(
        (key for key in effective.names if genre_name_digest(key) == token), None
    )
    if key is None:
        return None
    row = effective.names[key]
    if not row.mine or row.meaning.kind not in {"genres", "left_out"}:
        return None
    names: list[str] = []
    for genre_id in row.meaning.genres:
        genre = effective.genre(genre_id)
        if genre is None or genre_name_key(genre.name) == key:
            return None
        names.append(genre.name)
    genres = tuple(names)
    return _Applicable(revision, row.name, GenreAnswer(key, genres), genres or None)


def group_digest(library: str, token: str, revision: int, forms: Iterable[str]) -> str:
    """The digest of the exact spellings a choice covers (contract 4.2)."""
    return hashlib.sha256(
        json.dumps(
            {
                "schema": "genre-group-v1",
                "library": library,
                "token": token,
                "revision": revision,
                "forms": sorted(set(forms)),
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()


# Activity's search takes at most this many characters, as typed and folded.
_ACTIVITY_SEARCH_LENGTH: Final = 128
_DAY: Final = 86_400


def activity_address(
    application: GenreAnswerApplicationRow, now: int
) -> dict[str, object]:
    """Where Activity shows this press's own row, by the means its page has:
    the row's own words as its search, and the days that reach back to it.

    The words are the start of the row's change as Activity reads it, without
    its count of works, which moves while the press runs, and cut to what the
    search takes; a cut start of the words still finds the row."""
    words = genre_answer_words(application.name, application.genres)
    while len(words) > _ACTIVITY_SEARCH_LENGTH or (
        len(search_fold(words)) > _ACTIVITY_SEARCH_LENGTH
    ):
        words = words[:-1]
    # A day to spare, so the row is still in reach when the link is followed.
    age = max(0, now - application.created_at)
    return {"q": words.strip(), "range_days": 30 if age < 29 * _DAY else 90}


def status(
    application: GenreAnswerApplicationRow,
    states: tuple[GenreAnswerWorkState, ...],
    current_revision: int,
    consented: Callable[[str, str], bool],
    now: int,
) -> dict[str, object]:
    """An application's counts: decided and skipped works, and where each
    chosen work's write stands; one with no write planned yet is writing only
    while its library has genres consent. `activity` is where Activity shows
    the press's own row."""
    outcomes = [state.outcome for state in states]
    consent: dict[str, bool] = {}

    def standing(connection: str) -> bool:
        if connection not in consent:
            consent[connection] = consented(connection, application.library)
        return consent[connection]

    writes = [
        ("writing" if standing(state.work[0]) else "not_changed")
        if state.write == "unplanned"
        else state.write
        for state in states
        if state.outcome == "chosen"
    ]
    finished = len(states) == application.listed
    return {
        "application_id": application.application_id,
        "listed": application.listed,
        "finished": finished,
        "stopped": None
        if finished or current_revision == application.revision
        else "genre_list_changed",
        "chosen": len(writes),
        "changed": writes.count("changed"),
        "writing": writes.count("writing"),
        "stopped_connection": writes.count("stopped_connection"),
        "not_changed": writes.count("not_changed"),
        "skipped": {
            "pinned": outcomes.count("pinned"),
            "yours": outcomes.count("owner_answer") + outcomes.count("library_edit"),
            "no_permission": outcomes.count("no_permission"),
            "full": outcomes.count("full"),
            "no_other_genre": outcomes.count("no_other_genre"),
            "changed": outcomes.count("changed"),
            "preparing": outcomes.count("preparing"),
            "no_case": outcomes.count("no_case"),
        },
        "activity": activity_address(application, now),
    }


def genre_answer_offer(
    store: GenreAnswerStore,
    library: str,
    token: str,
    total: int,
    consented: Callable[[str, str], bool],
    now: int,
) -> dict[str, object] | None:
    """What Apply offers for a name: null unless its answer can be applied
    and some work holds it or a press of that answer is still to report
    (contract 5): once its last work is written the name may be held by
    none, and the press's result still reads."""
    revision, effective = store.read_genre_list(library)
    applicable = applicable_answer(revision, effective, token)
    if applicable is None:
        return None
    latest = store.latest_genre_answer_application(
        library, applicable.answer.name_key, applicable.genres
    )
    if total == 0 and latest is None:
        return None
    listing_total, works = (
        store.read_genre_answer_listing(
            library,
            token,
            applicable.answer.name_key,
            applicable.genres,
            MOST_APPLIED_WORKS,
        )
        if total
        else (0, ())
    )
    return {
        "revision": revision,
        "group_digest": group_digest(
            library, token, revision, store.read_genre_held_forms(library, token)
        ),
        "listing_total": listing_total,
        "works": [
            {"connection": connection, "item_id": item, "review_case_id": case}
            for connection, item, case in works
        ],
        "latest": None
        if latest is None
        else status(
            latest,
            store.genre_answer_work_states(latest.application_id),
            revision,
            consented,
            now,
        ),
    }


def work_idempotency_key(application_id: str, work: Work) -> str:
    """The per-work decision key: the same request always reaches the same
    decision, so a resumed work is replayed, never decided twice."""
    return (
        "genre-apply."
        + hashlib.sha256(
            f"{application_id}\0{work[0]}\0{work[1]}".encode()
        ).hexdigest()[:48]
    )


class Section(Protocol):
    """Runs one unit of work under the caller's serialized gate."""

    def __call__(self, call: Callable[[], T]) -> T: ...


class RecordDecision(Protocol):
    def __call__(
        self,
        review_case_id: str,
        *,
        proposal_id: str,
        target_fingerprint: str,
        destination: str,
        actor: str,
        outcome: str,
        selected_value: dict[str, object] | None,
        idempotency_key: str,
        applied: AppliedGenreAnswer | None = None,
    ) -> dict[str, object]: ...


@dataclass(frozen=True, slots=True)
class GenreAnswerOutcome:
    """A press's answer and the cases it decided, for the caller's
    announcements."""

    response: dict[str, object]
    chosen_cases: tuple[str, ...]


@dataclass(slots=True)
class _Counts:
    """What a press has listed and committed so far, for its owner event: a
    press that fails part way still says how far it got."""

    listed: int
    chosen: int = 0
    skipped: int = 0

    def read(
        self,
        application: GenreAnswerApplicationRow,
        states: tuple[GenreAnswerWorkState, ...],
    ) -> None:
        self.listed = application.listed
        self.chosen = sum(state.outcome == "chosen" for state in states)
        self.skipped = len(states) - self.chosen


class GenreAnswers:
    """Applies the owner's answer for a name to the works a press listed."""

    def __init__(
        self,
        store: GenreAnswerStore,
        record: RecordDecision,
        consented: Callable[[str, str], bool],
        clock: Callable[[], float],
    ) -> None:
        self._store = store
        self._record = record
        self._consented = consented
        self._clock = clock

    def apply(
        self,
        labels: Mapping[tuple[str, str], str],
        request: GenreAnswerRequest,
        idempotency_key: str,
        section: Section,
        announce: Callable[[str | None], None] = lambda _case: None,
    ) -> GenreAnswerOutcome:
        """Record the press, then decide each listed work it has not reached,
        each in its own serialized section. What it commits is announced as it
        commits: the case of a chosen work, None for the press itself or a
        skipped work. One owner event either way, with what was committed."""
        code = "failed"
        counts = _Counts(len(request.works))
        try:
            outcome = self._apply(
                labels, request, idempotency_key, section, announce, counts
            )
            replayed = outcome.response["replayed"]
            code = (
                "stopped"
                if outcome.response["stopped"] is not None
                else "replayed"
                if replayed
                else "recorded"
            )
            return outcome
        except GenreAnswerRefused as refused:
            code = refused.code
            raise
        finally:
            emit_owner_events(
                genre_answer_event,
                action="apply",
                outcome=code,
                listed=counts.listed,
                chosen=counts.chosen,
                skipped=counts.skipped,
            )

    def _apply(
        self,
        labels: Mapping[tuple[str, str], str],
        request: GenreAnswerRequest,
        idempotency_key: str,
        section: Section,
        announce: Callable[[str | None], None],
        counts: _Counts,
    ) -> GenreAnswerOutcome:
        if request.library not in {library for _, library in labels}:
            raise GenreAnswerRefused("library_unknown")
        idempotency_digest = hashlib.sha256(
            f"{GENRE_ANSWER_APPLICATION_SCHEMA}\0{idempotency_key}".encode()
        ).hexdigest()
        request_digest = request.digest()

        def begin() -> tuple[GenreAnswerApplicationRow, bool]:
            existing = self._store.genre_answer_application(
                idempotency_digest=idempotency_digest
            )
            if existing is not None:
                if (
                    existing.request_digest != request_digest
                    or existing.library != request.library
                ):
                    raise GenreAnswerRefused("idempotency_conflict")
                return existing, True
            revision, effective = self._store.read_genre_list(request.library)
            if request.revision != revision:
                raise GenreAnswerRefused("genre_list_changed")
            applicable = applicable_answer(revision, effective, request.name_token)
            if applicable is None:
                raise GenreAnswerRefused("not_applicable")
            if request.group_digest != group_digest(
                request.library,
                request.name_token,
                revision,
                self._store.read_genre_held_forms(request.library, request.name_token),
            ):
                raise GenreAnswerRefused("genre_group_changed")
            if self._store.genres_ignored(request.library):
                raise GenreAnswerRefused("genres_ignored")
            if self._store.field_effect_paused():
                raise GenreAnswerRefused("writes_paused")
            application = GenreAnswerApplicationRow(
                hashlib.sha256(
                    f"genre-answer-application-v1\0{idempotency_digest}".encode()
                ).hexdigest(),
                request.library,
                revision,
                applicable.name,
                applicable.answer.name_key,
                applicable.genres,
                request.group_digest,
                len(request.works),
                idempotency_digest,
                request_digest,
                int(self._clock()),
            )
            self._store.begin_genre_answer_application(application)
            return application, False

        application, replayed = section(begin)
        if not replayed:
            announce(None)
        states = section(
            lambda: self._store.genre_answer_work_states(application.application_id)
        )
        counts.read(application, states)
        reached = {state.work for state in states}
        chosen: list[str] = []
        for position, (connection, item, listed) in enumerate(request.works):
            if (connection, item) in reached:
                continue
            decided = section(
                partial(
                    self._decide,
                    application,
                    position,
                    (connection, item),
                    listed,
                )
            )
            if decided is _LIST_MOVED:
                break
            if decided is _ALREADY_REACHED:
                continue
            if decided is None:
                counts.skipped += 1
            else:
                counts.chosen += 1
                chosen.append(decided)
            # The write worker hears of it now, so a press that fails later
            # leaves no committed choice waiting unannounced.
            announce(decided)

        def read_status() -> dict[str, object]:
            revision, _ = self._store.read_genre_list(application.library)
            states = self._store.genre_answer_work_states(application.application_id)
            counts.read(application, states)
            return status(
                application,
                states,
                revision,
                self._consented,
                int(self._clock()),
            )

        current = section(read_status)
        return GenreAnswerOutcome(
            {
                "schema_version": GENRE_ANSWER_APPLICATION_SCHEMA,
                **current,
                "replayed": replayed,
            },
            tuple(chosen),
        )

    def _decide(
        self,
        application: GenreAnswerApplicationRow,
        position: int,
        work: Work,
        listed: str | None,
    ) -> str | None:
        """Decide one work in the caller's section: its case id when chosen,
        the list-moved marker to stop, otherwise None with its skip row."""
        library = application.library
        # Another send of the same key may have reached this work between
        # this send's sections: it is decided once, by whichever came first.
        reached = self._store.genre_answer_work_outcome(
            application.application_id, work
        )
        if reached is not None:
            return _ALREADY_REACHED
        # A list that moved since the press began leaves this work and the
        # rest unreached: none is counted as skipped for another reason.
        revision, _ = self._store.read_genre_list(library)
        if revision != application.revision:
            return _LIST_MOVED
        current = self._store.current_work_review_case(work[0], library, work[1])
        at = int(self._clock())

        def skip(outcome: str, case: str | None) -> None:
            self._store.record_genre_answer_skip(
                application.application_id, work, position, case, outcome, at
            )

        if current is None:
            skip("no_case", None)
            return None
        if current != listed:
            skip("changed", listed)
            return None
        # Read for each work: the owner may take the permission back while
        # the press runs.
        if not self._consented(work[0], library):
            skip("no_permission", current)
            return None
        # A hold is counted before the work is found preparing or its value
        # is computed (contract 3.1); the write transaction reads it again.
        held = self._store.genre_answer_hold(work[0], library, work[1])
        if held is not None:
            skip(held, current)
            return None
        # A genres question read before the last list change is answered once
        # its work is prepared again (contract 2.3); the screen offers it then.
        if not self._store.review_case_genre_list_current(current):
            skip("preparing", current)
            return None
        envelope = json.loads(self._store.get_review_case(current))
        if type(envelope) is not dict or type(envelope.get("case")) is not dict:
            skip("changed", current)
            return None
        case = ReviewCase.create_from_data(envelope["case"])
        proposal = next(
            (
                value
                for value in current_offer(
                    case, self._store.review_case_level_offer(current)
                )
                if value["destination"] == "genres"
            ),
            None,
        )
        if proposal is None:
            skip("changed", current)
            return None
        try:
            self._record(
                current,
                proposal_id=str(proposal["proposal_id"]),
                target_fingerprint=case.target_fingerprint,
                destination="genres",
                actor="owner",
                outcome="owner_entered",
                selected_value=None,
                idempotency_key=work_idempotency_key(application.application_id, work),
                applied=AppliedGenreAnswer(
                    application.application_id,
                    library,
                    application.revision,
                    application.answer,
                    position,
                ),
            )
        except ReviewWebError as refused:
            if refused.code == _LIST_MOVED:
                return _LIST_MOVED
            if refused.code in _HELD:
                skip(refused.code, current)
            elif refused.code in _PREPARING or (
                refused.code == "offer_changed"
                and refused.reason == "unreconciled_case"
            ):
                skip("preparing", current)
            elif refused.code in _CHANGED:
                skip("changed", current)
            else:
                raise
            return None
        return current

    def retry(
        self,
        application_id: str,
        retry: Callable[[str], None],
        section: Section,
    ) -> dict[str, object]:
        """Try once more each write of the application that stopped because
        its Audiobookshelf did not answer, through the owner's own retry."""
        code = "failed"
        counts = _Counts(0)
        try:
            application = section(
                lambda: self._store.genre_answer_application(
                    application_id=application_id
                )
            )
            if application is None:
                raise GenreAnswerRefused("not_found")
            if section(self._store.field_effect_paused):
                raise GenreAnswerRefused("writes_paused")
            states = section(
                lambda: self._store.genre_answer_work_states(application_id)
            )
            counts.read(application, states)
            for state in states:
                if state.write == "stopped_connection" and state.plan_id is not None:
                    retry(state.plan_id)

            def read_status() -> dict[str, object]:
                revision, _ = self._store.read_genre_list(application.library)
                return status(
                    application,
                    self._store.genre_answer_work_states(application_id),
                    revision,
                    self._consented,
                    int(self._clock()),
                )

            current = section(read_status)
            code = "recorded"
            return {
                "schema_version": GENRE_ANSWER_APPLICATION_SCHEMA,
                **current,
                "replayed": False,
            }
        except GenreAnswerRefused as refused:
            code = refused.code
            raise
        finally:
            emit_owner_events(
                genre_answer_event,
                action="retry",
                outcome=code,
                listed=counts.listed,
                chosen=counts.chosen,
                skipped=counts.skipped,
            )


def genre_answer_event(
    *, action: str, outcome: str, listed: int, chosen: int, skipped: int
) -> tuple[dict[str, object]]:
    """One press's or retry's closed outcome and bounded counts. Never a
    name, a genre, a library or a work."""
    return (
        {
            "event": "genre_answer_apply",
            "action": action,
            "outcome": outcome,
            "listed": listed,
            "chosen": chosen,
            "skipped": skipped,
        },
    )


__all__ = [
    "GENRE_ANSWER_APPLICATION_SCHEMA",
    "GENRE_ANSWER_OUTCOMES",
    "MOST_APPLIED_WORKS",
    "GenreAnswerApplicationRow",
    "GenreAnswerApplicationSchemaVersion",
    "GenreAnswerOutcome",
    "GenreAnswerRefused",
    "GenreAnswerRequest",
    "GenreAnswerStore",
    "GenreAnswerWorkState",
    "GenreAnswers",
    "applicable_answer",
    "genre_answer_event",
    "genre_answer_offer",
    "group_digest",
    "status",
    "work_idempotency_key",
]
