"""Exact-current SQLite authority for owner-managed reviewer access."""

from __future__ import annotations

import calendar
import sqlite3
import time
from collections.abc import Collection
from threading import RLock
from typing import Literal, cast

from mechanical_librarian.adapters.persistence.description_advice import (
    request_description_preparation,
    retry_description_preparations,
)
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.regeneration_notice import (
    ReviewerRequestCounting,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    paused_service_next_check,
    release_spending_covers,
    spending_cover_members,
)
from mechanical_librarian.application.reviewer_access import (
    CreditRefusal,
    HoldReason,
    LimitedTask,
    OpenedQuestion,
    QuestionRefusal,
    ReviewerAccessRepositoryError,
    ReviewerDailyLimit,
    ReviewerHold,
    SpendingGroup,
    SpendingLimit,
    SpendingMonth,
    SpendingRelease,
)
from mechanical_librarian.application.reviewer_spending import (
    MAX_QUESTION_COST,
    REPORT_CEILING,
)
from mechanical_librarian.domain.reviewer_access import (
    REVIEWER_ACCESS_SCHEMA,
    ReviewerAccessDocument,
    ReviewerEngine,
)
from mechanical_librarian.domain.validation import credential

# Each engine's one write-only key (ADR-0109 s5).
_SECRET_FIELDS: dict[ReviewerEngine, str] = {
    "anthropic": "anthropic.api_key",
    "openai": "openai.api_key",
    "openrouter": "openrouter.api_key",
}
_ENGINES_BY_FIELD = {field: engine for engine, field in _SECRET_FIELDS.items()}
_TASKS = (
    "cover_observation",
    "description_rewrite",
    "cover_taste_build",
    "cover_taste_judge",
)
# The tasks whose day records when its limit first refused a question (#2773).
_DAILY_LIMITED = ("cover_observation", "description_rewrite")
ReviewerKeys = dict[ReviewerEngine, str]
# The live access revision; a pause at any other is no pause (#2279).
_LIVE_REVISION = "COALESCE((SELECT revision FROM reviewer_access WHERE singleton=1),1)"
# Nanodollars in a dollar of the monthly limit (ADR-0120).
_NANO = 1_000_000_000
# What the month ``?`` used, in nanodollars: its settled charges, reported
# and unconfirmed, and the worst case of each charge still open (ADR-0120).
_USED_SQL = (
    "SELECT COALESCE((SELECT SUM(reported+unconfirmed) FROM reviewer_spending "
    "WHERE month=:month),0)+COALESCE((SELECT SUM(COALESCE(worst_case,0)) "
    "FROM reviewer_open_charges WHERE month=:month),0)"
)
# Whether preparation is busy: a scan or a work under way (ADR-0120).
_BUSY_SQL = (
    "SELECT EXISTS (SELECT 1 FROM review_preparation_scans "
    "WHERE state IN ('queued','discovering','processing')) OR EXISTS "
    "(SELECT 1 FROM review_preparation_work "
    "WHERE state IN ('queued','running','delayed'))"
)


def _month(now: int) -> str:
    """The UTC calendar month of ``now``, as a charge belongs to it."""
    return time.strftime("%Y-%m", time.gmtime(now))


def _hold_pace(refusals: int) -> int:
    """Seconds until a paused service's next question: 1, 2, 4, 8 and 16
    hours after successive refusals, then a day (#2279)."""
    return 86_400 if refusals > 5 else 3_600 << (refusals - 1)


class ReviewerAccessStoreError(ReviewerAccessRepositoryError):
    """Value-free reviewer-access persistence failure."""


class ReviewerAccessStore(ReviewerRequestCounting):
    """One current document plus one write-only key per engine, and the
    count of questions sent to the reviewer it selects."""

    def __init__(
        self, connection: sqlite3.Connection, lock: RLock | None = None
    ) -> None:
        super().__init__(connection, serialization_lock=lock)

    def read(self) -> tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]:
        """The document and which engines have a key, never a key itself."""

        def read() -> tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]:
            document, keys = self._snapshot()
            return document, frozenset(keys)

        return self._serialized(read)

    def snapshot(self) -> tuple[ReviewerAccessDocument, ReviewerKeys]:
        """Capture the document and every key in one SQLite read boundary."""

        return self._serialized(self._snapshot)

    def revision_is_current(self, revision: int) -> bool:
        def check() -> bool:
            try:
                return self._connection.execute(
                    "SELECT 1 FROM reviewer_access WHERE singleton=1 AND revision=?",
                    (revision,),
                ).fetchone() is not None or (
                    revision == 1
                    and self._connection.execute(
                        "SELECT 1 FROM reviewer_access"
                    ).fetchone()
                    is None
                )
            except sqlite3.Error as error:
                raise ReviewerAccessStoreError(
                    "reviewer access is unavailable"
                ) from error

        return self._serialized(check)

    def replace(
        self,
        document: ReviewerAccessDocument,
        expected_revision: int,
        secret: tuple[ReviewerEngine, str] | None = None,
        clear: ReviewerEngine | None = None,
    ) -> tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]:
        """Write the next document, at most one engine's key saved or
        cleared with it; a cleared engine runs no task afterwards."""
        if (
            type(expected_revision) is not int
            or document.revision != expected_revision + 1
            or (
                secret is not None
                and (
                    type(secret) is not tuple
                    or len(secret) != 2
                    or secret[0] not in _SECRET_FIELDS
                    or type(secret[1]) is not str
                    or not credential(secret[1])
                )
            )
            or (clear is not None and clear not in _SECRET_FIELDS)
            or (secret is not None and clear is not None)
            or (
                clear is not None
                and any(
                    getattr(getattr(document, task), "engine", None) == clear
                    for task in _TASKS
                )
            )
        ):
            raise ReviewerAccessStoreError("reviewer access is invalid")

        transaction = self._transaction("replace_reviewer_access")
        try:
            transaction.begin()
            current, _ = self._snapshot()
            if current.revision != expected_revision:
                raise ReviewerAccessStoreError("reviewer access is stale")
            cursor = self._connection.execute(
                "UPDATE reviewer_access SET revision=?,document=? WHERE singleton=1 AND revision=?",
                (
                    document.revision,
                    _canonical_json(document.model_dump()),
                    expected_revision,
                ),
            )
            if cursor.rowcount == 0:
                if (
                    expected_revision != 1
                    or self._connection.execute(
                        "SELECT 1 FROM reviewer_access WHERE singleton=1"
                    ).fetchone()
                    is not None
                ):
                    raise ReviewerAccessStoreError("reviewer access is stale")
                self._connection.execute(
                    "INSERT INTO reviewer_access(singleton,revision,document) VALUES(1,?,?)",
                    (document.revision, _canonical_json(document.model_dump())),
                )
            if clear is not None:
                self._connection.execute(
                    "DELETE FROM reviewer_access_secrets WHERE field_id=?",
                    (_SECRET_FIELDS[clear],),
                )
            elif secret is not None:
                self._connection.execute(
                    "INSERT INTO reviewer_access_secrets(field_id,value) VALUES(?,?) "
                    "ON CONFLICT(field_id) DO UPDATE SET value=excluded.value",
                    (_SECRET_FIELDS[secret[0]], secret[1]),
                )
            # A description selection, before or after, asks for preparation.
            if (
                current.description_rewrite is not None
                or document.description_rewrite is not None
            ):
                request_description_preparation(self._connection, int(time.time()))
            _, keys = self._snapshot()
            transaction.commit()
            return document, frozenset(keys)
        except ReviewerAccessStoreError:
            transaction.rollback()
            raise
        except sqlite3.Error as error:
            transaction.rollback()
            raise ReviewerAccessStoreError("reviewer access is unavailable") from error
        except BaseException as error:
            transaction.rollback()
            raise error from None

    def holds(self) -> tuple[ReviewerHold, ...]:
        """Each paused service at the live access revision (#2279)."""

        def read() -> tuple[ReviewerHold, ...]:
            rows = self._paused(
                "SELECT engine,reason,refusals,next_check_at "
                "FROM reviewer_service_holds WHERE access_revision="
                + _LIVE_REVISION
                + " ORDER BY engine",
                (),
            ).fetchall()
            return tuple(ReviewerHold(*row) for row in rows)

        return self._serialized(read)

    def cover_check_at(
        self,
        revision: int,
        engine: ReviewerEngine,
        now: int,
        libraries: Collection[tuple[str, str]] | None,
    ) -> int | None:
        """When the failed cover answer that is the check of the cover
        service ``engine``, paused at ``revision``, is asked; None while no
        such answer, in one of ``libraries`` when given, waits on it (#2279)."""

        def read() -> int | None:
            try:
                check = paused_service_next_check(
                    self._connection, (revision, engine), now, libraries
                )
            except sqlite3.Error as error:
                raise ReviewerAccessStoreError(
                    "reviewer access is unavailable"
                ) from error
            return None if check is None else check[1]

        return self._serialized(read)

    def record_refusal(
        self,
        engine: ReviewerEngine,
        reason: CreditRefusal,
        revision: int,
        now: int,
        *,
        checked: bool,
    ) -> None:
        """Pause the service at ``revision``, or, for the checked question,
        count one more refusal. A refusal at an older revision, or of a
        question sent before the pause began, changes nothing."""

        def record() -> None:
            transaction = self._transaction("record_reviewer_refusal")
            try:
                transaction.begin()
                live = self._paused("SELECT " + _LIVE_REVISION, ()).fetchone()[0]
                row = self._paused(
                    "SELECT access_revision,refusals FROM reviewer_service_holds "
                    "WHERE engine=?",
                    (engine,),
                ).fetchone()
                paused = row is not None and row[0] == live
                if revision == live and (not paused or checked):
                    refusals = row[1] + 1 if paused else 1
                    self._paused(
                        "INSERT INTO reviewer_service_holds(engine,reason,"
                        "access_revision,refusals,next_check_at) VALUES(?,?,?,?,?) "
                        "ON CONFLICT(engine) DO UPDATE SET reason=excluded.reason,"
                        "access_revision=excluded.access_revision,"
                        "refusals=excluded.refusals,"
                        "next_check_at=excluded.next_check_at,held_at=NULL",
                        (
                            engine,
                            reason,
                            revision,
                            refusals,
                            now + _hold_pace(refusals),
                        ),
                    )
                transaction.commit()
            except BaseException:
                transaction.rollback()
                raise

        self._serialized(record)

    def release_hold(
        self,
        engine: ReviewerEngine,
        revision: int,
        now: int,
        *,
        confirmed: bool = True,
    ) -> bool:
        """End the service's pause after an answer at ``revision``, and ask
        once more each current case whose description failed on it (#2279);
        whether a pause ended. An answer whose cost went unconfirmed leaves a
        pause for unconfirmed charges; its settlement paced it (ADR-0120
        decision 10)."""

        def release() -> bool:
            transaction = self._transaction("release_reviewer_hold")
            try:
                transaction.begin()
                if not confirmed and (
                    self._paused(
                        "SELECT 1 FROM reviewer_service_holds WHERE engine=? "
                        "AND reason='unconfirmed_charges' AND access_revision="
                        + _LIVE_REVISION,
                        (engine,),
                    ).fetchone()
                    is not None
                ):
                    transaction.commit()
                    return False
                released = (
                    self._paused(
                        "DELETE FROM reviewer_service_holds WHERE engine=? "
                        "AND access_revision=? AND access_revision=" + _LIVE_REVISION,
                        (engine, revision),
                    ).rowcount
                    == 1
                )
                failed = (
                    self._paused(
                        "SELECT p.review_case_id FROM current_description_advice p "
                        "JOIN description_advice_attempts a "
                        "ON a.attempt_id=p.attempt_id WHERE a.engine=? "
                        "AND a.state='failed' "
                        "AND a.failure IN ('unavailable','unconfirmed_charges') "
                        "ORDER BY p.review_case_id",
                        (engine,),
                    ).fetchall()
                    if released
                    else []
                )
                retry_description_preparations(
                    self._connection, now, (case_id for (case_id,) in failed)
                )
                transaction.commit()
                return released
            except BaseException:
                transaction.rollback()
                raise

        return self._serialized(release)

    # --- Daily limits (#2773) ---------------------------------------------------

    def at_limit(self, task: LimitedTask, now: int, limit: int) -> bool:
        """Whether ``task`` is at ``limit`` today, recording the refusal of a
        question that will not be sent; nothing is counted."""
        if task not in _DAILY_LIMITED:
            raise ReviewerAccessStoreError("reviewer access is invalid")
        self._valid_day(now, limit)

        def limited() -> bool:
            # A refusal recorded inside a caller's transaction would be lost
            # with it.
            if self._connection.in_transaction:
                raise ReviewerAccessStoreError("reviewer access is unavailable")
            transaction = self._transaction("reviewer_daily_limit")
            try:
                transaction.begin()
                capped = self._capped(task, now, limit)
                transaction.commit()
                return capped
            except BaseException:
                transaction.rollback()
                raise

        return self._serialized(limited)

    @staticmethod
    def _valid_day(now: int, limit: int) -> None:
        if type(now) is not int or now < 0 or type(limit) is not int or limit < 1:
            raise ReviewerAccessStoreError("reviewer access is invalid")

    def _capped(self, task: LimitedTask, now: int, limit: int) -> bool:
        """Whether today refuses another question of ``task``: its limit, or
        a taste day stopped by an unknown charge. A cover or description day
        records when it first refused one (#2773)."""
        day = now // 86_400
        row = self._paused(
            "SELECT requests,stopped FROM reviewer_task_requests "
            "WHERE task=? AND day=?",
            (task, day),
        ).fetchone()
        requests, stopped = (0, None) if row is None else row
        if requests >= limit and task in _DAILY_LIMITED:
            self._paused(
                "UPDATE reviewer_task_requests SET "
                "reached_at=COALESCE(reached_at,?) WHERE task=? AND day=?",
                (now, task, day),
            )
        return requests >= limit or stopped is not None

    # --- What each question costs (ADR-0120) ---------------------------------

    def open_question(
        self,
        task: LimitedTask,
        engine: ReviewerEngine,
        model: str,
        revision: int,
        now: int,
        limit: int,
        worst_case: int | None,
        *,
        early: bool,
        exempt: bool = False,
    ) -> OpenedQuestion | QuestionRefusal:
        """Just before a question is sent, in one committed transaction:
        hold it while a monthly limit is set and no read may ask, unless it
        is ``exempt``; refuse it at its daily limit; take a paused service's
        due check, or refuse it while the check is not due, unless it may go
        ``early`` without one; refuse it at the monthly limit; then count it
        and open its charge at ``worst_case``. A refusal changes no count,
        check or charge."""
        self._valid_day(now, limit)
        if (
            task not in _TASKS
            or engine not in _SECRET_FIELDS
            or type(model) is not str
            or not 1 <= len(model) <= 256
            or type(revision) is not int
            or type(exempt) is not bool
            or (
                worst_case is not None
                and (
                    type(worst_case) is not int
                    or not 0 <= worst_case <= MAX_QUESTION_COST
                )
            )
        ):
            raise ReviewerAccessStoreError("reviewer access is invalid")

        def opened() -> OpenedQuestion | QuestionRefusal:
            # A charge inside a caller's transaction would be lost with it.
            if self._connection.in_transaction:
                raise ReviewerAccessStoreError("reviewer access is unavailable")
            transaction = self._transaction("open_reviewer_question")
            try:
                transaction.begin()
                refusal = self._open(
                    task, engine, model, revision, now, limit, worst_case, early, exempt
                )
                transaction.commit()
                return refusal
            except BaseException:
                transaction.rollback()
                raise

        return self._serialized(opened)

    def _open(
        self,
        task: LimitedTask,
        engine: ReviewerEngine,
        model: str,
        revision: int,
        now: int,
        limit: int,
        worst_case: int | None,
        early: bool,
        exempt: bool,
    ) -> OpenedQuestion | QuestionRefusal:
        """The gate's frozen order: held while no read may ask, the daily
        limit, a paused service, then the monthly limit; a refusal writes only
        its own mark (ADR-0120)."""
        if self._held(task, exempt):
            return "spending_held"
        if self._capped(task, now, limit):
            return "daily_limit"
        hold = self._paused(
            "SELECT reason,refusals,next_check_at FROM reviewer_service_holds "
            "WHERE engine=? AND access_revision=? AND access_revision="
            + _LIVE_REVISION,
            (engine, revision),
        ).fetchone()
        checked = hold is not None and hold[2] <= now
        if hold is not None and not checked and not early:
            return cast("HoldReason", hold[0])
        if worst_case is None:
            # The lookup listed no usable price: the model's mark, asked
            # or refused (the settled no-price reading).
            self._paused(
                "INSERT INTO reviewer_question_bounds(task,engine,model,worst_case) "
                "VALUES(?,?,?,NULL) ON CONFLICT(task,engine,model) DO UPDATE SET "
                "worst_case=NULL",
                (task, engine, model),
            )
        if self._over_the_limit(now, worst_case):
            return "spending_limit"
        if checked:
            self._paused(
                "UPDATE reviewer_service_holds SET next_check_at=? WHERE engine=?",
                (now + _hold_pace(hold[1]), engine),
            )
        if worst_case is not None:
            self._paused(
                "INSERT INTO reviewer_question_bounds(task,engine,model,worst_case) "
                "VALUES(?,?,?,?) ON CONFLICT(task,engine,model) DO UPDATE SET "
                "worst_case=max(coalesce(worst_case,0),excluded.worst_case)",
                (task, engine, model, worst_case),
            )
        self._paused(
            "INSERT INTO reviewer_task_requests(task,day,requests) VALUES(?,?,1) "
            "ON CONFLICT(task,day) DO UPDATE SET requests=requests+1",
            (task, now // 86_400),
        )
        cursor = self._paused(
            "INSERT INTO reviewer_open_charges(month,task,engine,model,"
            "worst_case,opened_at) VALUES(?,?,?,?,?,?)",
            (_month(now), task, engine, model, worst_case, now),
        )
        return OpenedQuestion(cast(int, cursor.lastrowid), checked)

    def _over_the_limit(self, now: int, worst_case: int | None) -> bool:
        """Whether a monthly limit is set and refuses this question: one with
        no usable price; one whose worst case is more than the whole limit,
        recorded as the month's largest; or one that does not fit what is
        left, recording the first such refusal of the month and limit."""
        limit = self._limit()
        if limit.limit is None:
            return False
        if worst_case is None:
            return True
        month = _month(now)
        ceiling = limit.limit * _NANO
        if worst_case > ceiling:
            self._state()
            self._paused(
                "UPDATE reviewer_spending_state SET too_large=CASE WHEN "
                "too_large_month IS :month AND too_large_revision IS :revision "
                "THEN max(too_large,:worst) ELSE :worst END,"
                "too_large_month=:month,too_large_revision=:revision",
                {"month": month, "revision": limit.revision, "worst": worst_case},
            )
            return True
        if self._used(month) + worst_case <= ceiling:
            return False
        self._state()
        self._paused(
            "UPDATE reviewer_spending_state SET reached_at=:now,"
            "reached_month=:month,reached_revision=:revision "
            "WHERE reached_month IS NOT :month OR reached_revision IS NOT :revision",
            {"now": now, "month": month, "revision": limit.revision},
        )
        return True

    def _limit(self) -> SpendingLimit:
        row = self._paused(
            "SELECT limit_dollars,revision FROM reviewer_spending_limit "
            "WHERE singleton=1",
            (),
        ).fetchone()
        return SpendingLimit(None, 0) if row is None else SpendingLimit(*row)

    def _used(self, month: str) -> int:
        return int(self._paused(_USED_SQL, {"month": month}).fetchone()[0])

    def _state(self) -> None:
        """The limit's derived state row, every default until written."""
        self._paused(
            "INSERT INTO reviewer_spending_state(singleton) VALUES(1) "
            "ON CONFLICT(singleton) DO NOTHING",
            (),
        )

    def settle_question(
        self,
        charge_id: int,
        cost: int | None,
        *,
        question: str | None = None,
        now: int | None = None,
        checked: bool = False,
    ) -> bool | None:
        """Close an open charge into its month's total: the reported
        ``cost``, or its worst case when the service confirmed none or
        reported more than ten of them or than any question costs; a charge
        already closed is left. The read's count and cost take it, and,
        while a monthly limit is set, the digest of ``question`` joins its
        service's run of unconfirmed charges. Left unconfirmed, the
        ``checked`` question of a pause for unconfirmed charges paces it on.
        Whether the service confirmed it; None when already closed
        (ADR-0120 decision 10)."""
        if (
            type(charge_id) is not int
            or (cost is not None and (type(cost) is not int or cost < 0))
            or (
                question is not None
                and (
                    type(question) is not str
                    or len(question) != 64
                    or question.strip("0123456789abcdef")
                )
            )
            or (now is not None and (type(now) is not int or now < 0))
            or type(checked) is not bool
        ):
            raise ReviewerAccessStoreError("reviewer access is invalid")
        return self._close(
            "settle_reviewer_charge",
            charge_id,
            cost,
            settle=True,
            question=question,
            now=int(time.time()) if now is None else now,
            checked=checked,
        )

    def release_question(self, charge_id: int) -> None:
        """Close an open charge for a question that cost nothing."""
        if type(charge_id) is not int:
            raise ReviewerAccessStoreError("reviewer access is invalid")
        self._close("release_reviewer_charge", charge_id, None, settle=False)

    def settle_open_charges(self) -> None:
        """Settle each charge still open, cut off by the last stop, at its
        worst case in the month it was opened (ADR-0120)."""

        def settle() -> None:
            ids = [
                charge_id
                for (charge_id,) in self._paused(
                    "SELECT charge_id FROM reviewer_open_charges ORDER BY charge_id",
                    (),
                )
            ]
            for charge_id in ids:
                self._close("settle_reviewer_charge", charge_id, None, settle=True)

        self._serialized(settle)

    def _close(
        self,
        name: str,
        charge_id: int,
        cost: int | None,
        *,
        settle: bool,
        question: str | None = None,
        now: int = 0,
        checked: bool = False,
    ) -> bool | None:
        def close() -> bool | None:
            confirmed: bool | None = None
            transaction = self._transaction(name)
            try:
                transaction.begin()
                row = self._paused(
                    "DELETE FROM reviewer_open_charges WHERE charge_id=? "
                    "RETURNING month,task,engine,model,worst_case",
                    (charge_id,),
                ).fetchone()
                if row is not None and settle:
                    month, task, engine, model, worst_case = row
                    counted, confirmed = self._add_to_month(
                        month, task, engine, model, worst_case, cost
                    )
                    self._state()
                    self._paused(
                        "UPDATE reviewer_spending_state SET "
                        "read_questions=read_questions+1,read_cost=read_cost+?",
                        (counted,),
                    )
                    held = (
                        self._paused(
                            "SELECT refusals FROM reviewer_service_holds "
                            "WHERE engine=? AND reason='unconfirmed_charges' "
                            "AND access_revision=" + _LIVE_REVISION,
                            (engine,),
                        ).fetchone()
                        if checked and not confirmed
                        else None
                    )
                    if held is not None:
                        self._paused(
                            "UPDATE reviewer_service_holds SET refusals=?,"
                            "next_check_at=? WHERE engine=?",
                            (held[0] + 1, now + _hold_pace(held[0] + 1), engine),
                        )
                    self._unconfirmed_run(engine, question, confirmed, now)
                transaction.commit()
            except BaseException:
                transaction.rollback()
                raise
            return confirmed

        return self._serialized(close)

    def _add_to_month(
        self,
        month: str,
        task: str,
        engine: str,
        model: str,
        worst_case: int | None,
        cost: int | None,
    ) -> tuple[int, bool]:
        """Add the charge to its month; what it counted and whether the
        service confirmed it."""
        if cost is not None and (
            cost > MAX_QUESTION_COST
            or (worst_case is not None and cost > REPORT_CEILING * worst_case)
        ):
            cost = None
        reported = 0 if cost is None else cost
        unconfirmed = int(cost is None and worst_case is not None)
        unpriced = int(cost is None and worst_case is None)
        counted = reported + unconfirmed * (worst_case or 0)
        self._paused(
            "INSERT INTO reviewer_spending(month,task,engine,model,questions,"
            "reported,unconfirmed_questions,unconfirmed,unpriced_questions) "
            "VALUES(?,?,?,?,1,?,?,?,?) ON CONFLICT(month,task,engine,model) "
            "DO UPDATE SET questions=questions+1,"
            "reported=reported+excluded.reported,"
            "unconfirmed_questions=unconfirmed_questions"
            "+excluded.unconfirmed_questions,"
            "unconfirmed=unconfirmed+excluded.unconfirmed,"
            "unpriced_questions=unpriced_questions+excluded.unpriced_questions",
            (
                month,
                task,
                engine,
                model,
                reported,
                unconfirmed,
                unconfirmed * (worst_case or 0),
                unpriced,
            ),
        )
        return counted, cost is not None

    def _unconfirmed_run(
        self, engine: ReviewerEngine, question: str | None, confirmed: bool, now: int
    ) -> None:
        """A confirmed answer ends its service's run of unconfirmed charges.
        While a monthly limit is set and no pause of any reason stands, an
        unconfirmed one adds its question's digest, once; the third
        different one in a row pauses the service at the live access
        revision, from ``now``, and ends the run (ADR-0120 decision 10)."""
        if confirmed:
            self._paused(
                "DELETE FROM reviewer_unconfirmed_runs WHERE engine=?", (engine,)
            )
            return
        if (
            question is None
            or self._limit().limit is None
            or self._paused(
                "SELECT 1 FROM reviewer_service_holds WHERE engine=? "
                "AND access_revision=" + _LIVE_REVISION,
                (engine,),
            ).fetchone()
            is not None
        ):
            return
        run = self._paused(
            "SELECT first,second FROM reviewer_unconfirmed_runs WHERE engine=?",
            (engine,),
        ).fetchone()
        if run is None:
            self._paused(
                "INSERT INTO reviewer_unconfirmed_runs(engine,first) VALUES(?,?)",
                (engine, question),
            )
        elif question in run:
            return
        elif run[1] is None:
            self._paused(
                "UPDATE reviewer_unconfirmed_runs SET second=? WHERE engine=?",
                (question, engine),
            )
        else:
            self._paused(
                "INSERT INTO reviewer_service_holds(engine,reason,access_revision,"
                "refusals,next_check_at,held_at) VALUES(?,'unconfirmed_charges',"
                + _LIVE_REVISION
                + ",1,?,?) ON CONFLICT(engine) DO UPDATE SET "
                "reason=excluded.reason,access_revision=excluded.access_revision,"
                "refusals=1,next_check_at=excluded.next_check_at,"
                "held_at=excluded.held_at",
                (engine, now + _hold_pace(1), now),
            )
            self._paused(
                "DELETE FROM reviewer_unconfirmed_runs WHERE engine=?", (engine,)
            )

    # --- The monthly limit (ADR-0120) ------------------------------------------

    def spending_limit(self) -> SpendingLimit:
        """The monthly limit and its revision; none and 0 before one is set."""
        return self._serialized(self._limit)

    def set_spending_limit(
        self, limit: int | None, expected_revision: int, now: int
    ) -> SpendingMonth:
        """Set, change or remove the limit at the next revision, refused when
        ``expected_revision`` is no longer current, and the month of ``now``
        as it committed. Nothing else changes: no pause ends, no answer goes
        stale and no scan starts (decision 1)."""
        if (
            (limit is not None and (type(limit) is not int or not 1 <= limit <= 10_000))
            or type(expected_revision) is not int
            or expected_revision < 0
            or type(now) is not int
            or now < 0
        ):
            raise ReviewerAccessStoreError("reviewer access is invalid")

        def write() -> SpendingMonth:
            transaction = self._transaction("set_reviewer_spending_limit")
            try:
                transaction.begin()
                if self._limit().revision != expected_revision:
                    raise ReviewerAccessStoreError("reviewer spending limit is stale")
                self._paused(
                    "INSERT INTO reviewer_spending_limit(singleton,limit_dollars,"
                    "revision,changed_at) VALUES(1,?,?,?) ON CONFLICT(singleton) "
                    "DO UPDATE SET limit_dollars=excluded.limit_dollars,"
                    "revision=excluded.revision,changed_at=excluded.changed_at",
                    (limit, expected_revision + 1, now),
                )
                month = self._spending_month(now)
                transaction.commit()
                return month
            except BaseException:
                transaction.rollback()
                raise

        return self._serialized(write)

    def spending_held(self, task: LimitedTask) -> bool:
        """Whether a question of ``task`` that is not exempt is held: a
        monthly limit is set and no read may ask. Read only."""
        if task not in _TASKS:
            raise ReviewerAccessStoreError("reviewer access is invalid")
        return self._serialized(lambda: self._held(task, False))

    def _held(self, task: LimitedTask, exempt: bool) -> bool:
        # A taste build is the owner's, or the cadence's, and only limited.
        if exempt or task == "cover_taste_build" or self._limit().limit is None:
            return False
        row = self._paused(
            "SELECT asking FROM reviewer_spending_state WHERE singleton=1", ()
        ).fetchone()
        return row is None or row[0] == 0

    def spending_used_up(self, now: int) -> bool:
        """Whether a monthly limit is set and already used up: a question was
        refused for not fitting it this month, or the month used all of it.
        Read only (decision 2, before any lookup)."""

        def read() -> bool:
            limit = self._limit()
            if limit.limit is None:
                return False
            month = _month(now)
            reached = self._paused(
                "SELECT 1 FROM reviewer_spending_state WHERE reached_month=? "
                "AND reached_revision=?",
                (month, limit.revision),
            ).fetchone()
            return reached is not None or self._used(month) >= limit.limit * _NANO

        return self._serialized(read)

    def spending_month(self, now: int) -> SpendingMonth:
        """The month of ``now``: its figures and where the limit stands."""
        return self._serialized(lambda: self._spending_month(now))

    def _spending_month(self, now: int) -> SpendingMonth:
        limit = self._limit()
        month = _month(now)
        totals = self._paused(
            "SELECT COALESCE(SUM(unconfirmed_questions),0),"
            "COALESCE(SUM(unconfirmed),0),COALESCE(SUM(unpriced_questions),0) "
            "FROM reviewer_spending WHERE month=?",
            (month,),
        ).fetchone()
        state = self._paused(
            "SELECT CASE WHEN reached_month IS :month AND reached_revision "
            "IS :revision THEN reached_at END,CASE WHEN too_large_month IS "
            ":month AND too_large_revision IS :revision THEN too_large END,"
            "read_questions,read_cost FROM reviewer_spending_state",
            {"month": month, "revision": limit.revision},
        ).fetchone()
        reached_at, too_large, questions, cost = (
            (None, None, 0, 0) if state is None else state
        )
        left_out = spending_cover_members(self._connection, None)[1] + int(
            self._paused(
                "SELECT count(*) FROM current_description_advice p "
                "JOIN description_advice_attempts a "
                "ON a.attempt_id=p.attempt_id "
                "WHERE a.state='failed' AND a.failure='spending_limit'",
                (),
            ).fetchone()[0]
        )
        if (
            reached_at is None
            and left_out
            and limit.limit is not None
            and self._used(month) >= limit.limit * _NANO
        ):
            # Refused as already used up, before any lookup (decision 2):
            # the limit stopped questions at the first left out this month.
            reached_at = self._paused(
                "SELECT MIN(at) FROM (SELECT c.occurred_at at FROM "
                "current_cover_considerations p JOIN cover_considerations c "
                "ON c.consideration_id=p.consideration_id WHERE json_extract("
                "c.document,'$.reviewer_failure.code')='spending_limit' UNION ALL "
                "SELECT a.updated_at FROM current_description_advice p JOIN "
                "description_advice_attempts a ON a.attempt_id=p.attempt_id "
                "WHERE a.state='failed' AND a.failure='spending_limit') "
                "WHERE at>=?",
                (calendar.timegm(time.strptime(month, "%Y-%m")),),
            ).fetchone()[0]
        busy = bool(self._paused(_BUSY_SQL, ()).fetchone()[0])
        return SpendingMonth(
            limit,
            month,
            self._used(month),
            int(totals[0]),
            int(totals[1]),
            int(totals[2]),
            reached_at,
            too_large,
            left_out,
            (questions, cost) if busy and questions else None,
            frozenset(
                self._paused(
                    "SELECT task,engine,model FROM reviewer_question_bounds "
                    "WHERE worst_case IS NULL",
                    (),
                ).fetchall()
            ),
        )

    def spending_wake(self, now: int, weighed: object) -> SpendingGroup | None:
        """At each background wake (ADR-0120 S8): a read begins when
        preparation turns busy, and starts its count again; it ends when
        preparation turns idle, which closes the window. An idle wake also
        closes a window opened while idle. The group as an idle wake finds
        it; None while a read goes on, or when nothing it is weighed on
        moved since ``weighed``, the marker of the group last weighed. Only
        a wake that writes takes the write lock; one that finds nothing
        changed reads a few rows, whatever the library's size."""

        def wake() -> SpendingGroup | None:
            busy, was_busy, asking = self._wake_state()
            if busy == was_busy and not (asking and not busy):
                if busy or self._marker(now) == weighed:
                    return None
                return self._group(now, False)
            transaction = self._transaction("spending_wake")
            try:
                transaction.begin()
                busy, was_busy, asking = self._wake_state()
                ended = was_busy and not busy
                if busy and not was_busy:
                    self._mark_busy(True)
                elif not busy and (was_busy or asking):
                    self._paused(
                        "UPDATE reviewer_spending_state SET busy=0,asking=0,"
                        "asking_since=NULL",
                        (),
                    )
                group = None if busy else self._group(now, ended)
                transaction.commit()
                return group
            except BaseException:
                transaction.rollback()
                raise

        return self._serialized(wake)

    def _wake_state(self) -> tuple[bool, bool, bool]:
        """Whether preparation is busy, was at the last wake, and a window
        is open."""
        row = self._paused(
            "SELECT (" + _BUSY_SQL + "),busy,asking FROM "
            "(SELECT 1) LEFT JOIN reviewer_spending_state",
            (),
        ).fetchone()
        return bool(row[0]), bool(row[1]), bool(row[2])

    def _marker(self, now: int) -> tuple[object, ...]:
        """What the group and its weighing rest on, read from a bounded
        number of rows: the month, the limit and the answer, the state, the
        month's figures and estimates, and the newest comparison, decision
        and description attempt. Anything that changes the group while
        preparation is idle moves it; a read moves it at its end."""
        return (
            _month(now),
            *self._paused(
                "SELECT (SELECT revision||':'||COALESCE(answer,'')||':'||"
                "COALESCE(answered_at,'') FROM reviewer_spending_limit),"
                "(SELECT evaluated_month||':'||evaluated_revision||':'||"
                "COALESCE(released_at,'') FROM reviewer_spending_state),"
                "(SELECT total(questions)||':'||total(reported+unconfirmed) "
                "FROM reviewer_spending),"
                "(SELECT count(*)||':'||total(worst_case) FROM "
                "reviewer_question_bounds),"
                "(SELECT max(rowid) FROM cover_considerations),"
                "(SELECT max(rowid) FROM cover_consideration_events),"
                "(SELECT max(rowid) FROM description_advice_attempts)",
                (),
            ).fetchone(),
        )

    def spending_group(self, now: int) -> SpendingGroup:
        """The group as it stands, read only."""
        return self._serialized(lambda: self._group(now, False))

    def settle_spending_group(
        self, now: int, token: tuple[object, ...], release: SpendingRelease
    ) -> bool | None:
        """Settle the group as the application weighed it: record the month
        and limit it was weighed under, and release it, everything or all
        but what a release without a press leaves out, in one transaction;
        nothing at all once the limit, the month or the group moved since
        (``token``). Whether it released; None when it moved (ADR-0120 S9)."""

        def settle() -> bool | None:
            transaction = self._transaction("settle_spending_group")
            try:
                transaction.begin()
                group = self._group(now, False)
                if group.token != token:
                    transaction.rollback()
                    return None
                if release != "none":
                    self._release(now, group, everything=release == "all")
                self._evaluated(group)
                transaction.commit()
                return release != "none"
            except BaseException:
                transaction.rollback()
                raise

        return self._serialized(settle)

    def press_spending(self, expected_revision: int, now: int) -> SpendingMonth:
        """The owner's press, Ask until the limit: answer 'ask' for this
        month and limit, and release the whole group under it, refused when
        ``expected_revision`` is no longer the limit's (ADR-0120 S9)."""

        def press() -> SpendingMonth:
            transaction = self._transaction("press_spending")
            try:
                transaction.begin()
                limit = self._limit()
                if limit.revision != expected_revision:
                    raise ReviewerAccessStoreError("reviewer spending limit is stale")
                self._answer("ask", now, pressed=True)
                group = self._group(now, False)
                self._release(now, group, everything=True, pressed=True)
                self._evaluated(group)
                month = self._spending_month(now)
                transaction.commit()
                return month
            except BaseException:
                transaction.rollback()
                raise

        return self._serialized(press)

    def answer_spending(self, answer: Literal["ask", "without"], now: int) -> None:
        """The owner's answer at a click that starts paid work, kept for this
        month and limit while a limit is set: 'ask' opens the window once the
        click's work is queued, 'without' closes any window open, so the
        click's questions are held. With no limit nothing changes (ADR-0120
        decision 12)."""

        def write() -> None:
            transaction = self._transaction("answer_spending")
            try:
                transaction.begin()
                if self._limit().limit is not None:
                    self._answer(answer, now, pressed=False)
                    if answer == "ask":
                        self._window(now)
                    else:
                        self._paused(
                            "UPDATE reviewer_spending_state SET asking=0,"
                            "asking_since=NULL",
                            (),
                        )
                transaction.commit()
            except BaseException:
                transaction.rollback()
                raise

        self._serialized(write)

    def _answer(
        self, answer: Literal["ask", "without"], now: int, *, pressed: bool
    ) -> None:
        self._paused(
            "UPDATE reviewer_spending_limit SET answer=?,answer_month=?,"
            "answer_revision=revision,answered_at=?,pressed=? "
            "WHERE singleton=1 AND limit_dollars IS NOT NULL",
            (answer, _month(now), now, int(pressed)),
        )

    def _window(self, now: int) -> None:
        """Open the window a read asks under, and keep whether preparation
        is busy as it opens: one opened while idle closes at the next wake."""
        self._state()
        self._paused(
            "UPDATE reviewer_spending_state SET asking=1,asking_since=?", (now,)
        )
        self._mark_busy(bool(self._paused(_BUSY_SQL, ()).fetchone()[0]))

    def _mark_busy(self, busy: bool) -> None:
        """Keep whether preparation is busy; a read that begins starts its
        count and cost again."""
        self._state()
        if busy:
            self._paused(
                "UPDATE reviewer_spending_state SET busy=1,read_questions=0,"
                "read_cost=0 WHERE busy=0",
                (),
            )
        else:
            self._paused("UPDATE reviewer_spending_state SET busy=0", ())

    def _release(
        self,
        now: int,
        group: SpendingGroup,
        *,
        everything: bool,
        pressed: bool = False,
    ) -> None:
        """Ask the group again under an open window, and keep a release
        without a press while a limit is set."""
        released = (
            None if everything else self._released_at(group.month, group.limit.revision)
        )
        release_spending_covers(self._connection, now, released)
        retry_description_preparations(
            self._connection,
            now,
            [
                case_id
                for (case_id,) in self._paused(
                    "SELECT p.review_case_id FROM current_description_advice p "
                    "JOIN description_advice_attempts a "
                    "ON a.attempt_id=p.attempt_id WHERE a.state='failed' "
                    "AND a.failure IN ('spending_held','spending_limit') "
                    "AND NOT COALESCE(a.failure='spending_limit' "
                    "AND a.updated_at>=?,0) ORDER BY p.review_case_id",
                    (released,),
                )
            ],
        )
        self._window(now)
        if not pressed and group.limit.limit is not None:
            self._paused(
                "UPDATE reviewer_spending_state SET released_at=?,"
                "released_month=?,released_revision=?",
                (now, group.month, group.limit.revision),
            )

    def _evaluated(self, group: SpendingGroup) -> None:
        current = (group.month, group.limit.revision, group.limit.limit)
        if group.evaluated != current:
            self._state()
            self._paused(
                "UPDATE reviewer_spending_state SET evaluated_month=?,"
                "evaluated_revision=?,evaluated_limit=?",
                current,
            )

    def _released_at(self, month: str, revision: int) -> int | None:
        """The last release without a press under this month and limit."""
        row = self._paused(
            "SELECT released_at FROM reviewer_spending_state WHERE "
            "released_month=? AND released_revision=?",
            (month, revision),
        ).fetchone()
        return None if row is None else int(row[0])

    def _works(self) -> int:
        """The works of each library's latest scan, as Settings names them."""
        return int(
            self._paused(
                "SELECT COALESCE(SUM(s.total),0) FROM review_preparation_scans s "
                "WHERE s.scan_id=(SELECT latest.scan_id FROM "
                "review_preparation_scans latest WHERE "
                "latest.connection_name=s.connection_name AND "
                "latest.library_name=s.library_name ORDER BY "
                "latest.requested_at DESC,latest.scan_id DESC LIMIT 1)",
                (),
            ).fetchone()[0]
        )

    def _group(self, now: int, ended: bool) -> SpendingGroup:
        limit = self._limit()
        month = _month(now)
        state = self._paused(
            "SELECT evaluated_month,evaluated_revision,evaluated_limit,"
            "reached_month IS :month AND reached_revision IS :revision,busy,"
            "asking FROM reviewer_spending_state",
            {"month": month, "revision": limit.revision},
        ).fetchone()
        (
            evaluated_month,
            evaluated_revision,
            evaluated_limit,
            reached,
            busy,
            asking,
        ) = (None, 0, None, 0, 0, 0) if state is None else state
        answer = self._paused(
            "SELECT answer,pressed FROM reviewer_spending_limit WHERE "
            "singleton=1 AND answer_month=? AND answer_revision=revision",
            (month,),
        ).fetchone()
        released = self._released_at(month, limit.revision)
        cover_held, cover_limited, cover_excluded = spending_cover_members(
            self._connection, released
        )
        descriptions = dict.fromkeys(
            (("spending_held", 0), ("spending_limit", 0), ("spending_limit", 1)), 0
        )
        for failure, late, count in self._paused(
            "SELECT a.failure,COALESCE(a.updated_at>=?,0),count(*) "
            "FROM current_description_advice p JOIN description_advice_attempts a "
            "ON a.attempt_id=p.attempt_id WHERE a.state='failed' AND a.failure "
            "IN ('spending_held','spending_limit') GROUP BY 1,2",
            (released,),
        ):
            descriptions[(failure, late if failure == "spending_limit" else 0)] += count
        description_excluded = descriptions[("spending_limit", 1)]
        return SpendingGroup(
            limit,
            month,
            self._used(month),
            None
            if evaluated_month is None
            else (str(evaluated_month), int(evaluated_revision), evaluated_limit),
            ended,
            bool(busy),
            bool(asking),
            (
                cover_held + cover_limited - cover_excluded,
                descriptions[("spending_held", 0)]
                + descriptions[("spending_limit", 0)],
            ),
            (cover_excluded, description_excluded),
            cover_held + descriptions[("spending_held", 0)],
            bool(reached),
            None if answer is None else answer[0],
            answer is not None and bool(answer[1]),
            self._works(),
            {
                (task, engine, model): (int(amount), int(questions))
                for task, engine, model, amount, questions in self._paused(
                    "SELECT task,engine,model,SUM(reported+unconfirmed),"
                    "SUM(questions-unpriced_questions) FROM reviewer_spending "
                    "GROUP BY task,engine,model",
                    (),
                )
            },
            {
                (task, engine, model): worst_case
                for task, engine, model, worst_case in self._paused(
                    "SELECT task,engine,model,worst_case FROM reviewer_question_bounds",
                    (),
                )
            },
            self._marker(now),
        )

    def limits_reached(self, now: int) -> tuple[ReviewerDailyLimit, ...]:
        """Each limited task that refused a request on the UTC day of
        ``now``: its count and when it was first refused."""

        def read() -> tuple[ReviewerDailyLimit, ...]:
            rows = self._paused(
                "SELECT task,requests,reached_at FROM reviewer_task_requests "
                "WHERE day=? AND reached_at IS NOT NULL ORDER BY task",
                (now // 86_400,),
            ).fetchall()
            return tuple(ReviewerDailyLimit(*row) for row in rows)

        return self._serialized(read)

    def resume_limited_descriptions(self, now: int) -> bool:
        """After the UTC midnight that ends a day the description limit
        refused requests on, ask once more each current case whose
        description was started that day and refused at the limit, and record
        the day as resumed; whether a day was. One that was sent and failed
        waits for the owner's retry (#2798). One refused before midnight may
        be recorded after it, so a day waits until every attempt started by
        then has ended, and an hour at most: a fault can leave one running
        until the next start."""

        def resume() -> bool:
            transaction = self._transaction("resume_limited_descriptions")
            try:
                transaction.begin()
                days = self._paused(
                    "SELECT day,reached_at FROM reviewer_task_requests "
                    "WHERE task='description_rewrite' AND day<? "
                    "AND reached_at IS NOT NULL AND resumed_at IS NULL "
                    "AND (?>=(day+1)*86400+3600 OR NOT EXISTS ("
                    "SELECT 1 FROM description_advice_attempts a "
                    "WHERE a.state IN ('requested','running') "
                    "AND a.created_at<(day+1)*86400)) ORDER BY day",
                    (now // 86_400, now),
                ).fetchall()
                cases: set[str] = set()
                for day, reached_at in days:
                    cases.update(
                        case_id
                        for (case_id,) in self._paused(
                            "SELECT p.review_case_id FROM current_description_advice p "
                            "JOIN description_advice_attempts a "
                            "ON a.attempt_id=p.attempt_id "
                            "WHERE a.state='failed' AND a.failure='daily_limit' "
                            "AND a.created_at<?",
                            ((day + 1) * 86_400,),
                        )
                    )
                    self._paused(
                        "UPDATE reviewer_task_requests SET resumed_at=? "
                        "WHERE task='description_rewrite' AND day=?",
                        (max(now, reached_at), day),
                    )
                retry_description_preparations(self._connection, now, sorted(cases))
                transaction.commit()
                return bool(days)
            except BaseException:
                transaction.rollback()
                raise

        return self._serialized(resume)

    def _paused(
        self, statement: str, parameters: tuple[object, ...] | dict[str, object]
    ) -> sqlite3.Cursor:
        try:
            return self._connection.execute(statement, parameters)
        except sqlite3.Error as error:
            raise ReviewerAccessStoreError("reviewer access is unavailable") from error

    def _snapshot(self) -> tuple[ReviewerAccessDocument, ReviewerKeys]:
        """Read the document and every key row from one SQLite statement."""
        try:
            rows = self._connection.execute(
                "SELECT r.revision,r.document,s.field_id,s.value,"
                "(SELECT COUNT(*) FROM reviewer_access) "
                "FROM (SELECT 1) AS anchor "
                "LEFT JOIN reviewer_access AS r ON r.singleton=1 "
                "LEFT JOIN reviewer_access_secrets AS s ON 1=1 "
                "ORDER BY s.field_id"
            ).fetchall()
            if not rows:
                raise ReviewerAccessStoreError("reviewer access is unavailable")
            revision, payload = rows[0][0], rows[0][1]
            reviewer_rows = rows[0][4]
            secret_rows = [(row[2], row[3]) for row in rows if row[2] is not None]
            if type(reviewer_rows) is not int or reviewer_rows not in {0, 1}:
                raise ReviewerAccessStoreError("reviewer access is unavailable")
            keys: ReviewerKeys = {}
            for field_id, key in secret_rows:
                engine = (
                    _ENGINES_BY_FIELD.get(field_id) if type(field_id) is str else None
                )
                if (
                    engine is None
                    or engine in keys
                    or type(key) is not str
                    or not credential(key)
                ):
                    raise ReviewerAccessStoreError("reviewer access is unavailable")
                keys[engine] = key
            if revision is None and payload is None:
                if reviewer_rows != 0 or keys:
                    raise ReviewerAccessStoreError("reviewer access is unavailable")
                return (
                    ReviewerAccessDocument(
                        schema_version=REVIEWER_ACCESS_SCHEMA, revision=1
                    ),
                    keys,
                )
            if type(revision) is not int or type(payload) is not str:
                raise ReviewerAccessStoreError("reviewer access is unavailable")
            document = ReviewerAccessDocument.model_validate_json(payload)
            if (
                document.revision != revision
                or _canonical_json(document.model_dump()) != payload
            ):
                raise ReviewerAccessStoreError("reviewer access is unavailable")
            return document, keys
        except (sqlite3.Error, ValueError) as error:
            if isinstance(error, ReviewerAccessStoreError):
                raise
            raise ReviewerAccessStoreError("reviewer access is unavailable") from error


__all__ = ["ReviewerAccessStore", "ReviewerAccessStoreError", "ReviewerKeys"]
