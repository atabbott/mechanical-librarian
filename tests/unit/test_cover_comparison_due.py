"""When a current cover comparison is due to be compared again (#2289, #2292).

`_COVER_DUE_SQL` is read here over the columns it names alone, with the live
reviewer access revision at 7 unless a test moves it, so a failed comparison
can carry what preparation does not store today: a failure with
no access revision while a cover reviewer is ready. A paused reviewer service
(#2279) is read from its pause, and its check from the current cases whose
works a projection reaches, each case on its own item unless a test names
one. Covers are on OpenRouter unless a test says otherwise. The cover
comparisons' daily limit (#2773) is read from its day's row.
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import review_preparation
from mechanical_librarian.adapters.persistence.cover_considerations import (
    SQLiteCoverConsiderationRepository,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    _COVER_DUE_SQL,
    cover_answer_due,
    paused_service_check,
    paused_service_next_check,
)

_REPLAY = "cover_replay_" + "a" * 64
_HOUR = 3600


def _store() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE cover_considerations(consideration_id TEXT PRIMARY KEY,"
        "supersedes_id TEXT,occurred_at INTEGER,document TEXT)"
    )
    connection.execute(
        "CREATE TABLE cover_consideration_events(consideration_id TEXT,kind TEXT,"
        "decision_id TEXT)"
    )
    connection.execute("CREATE TABLE automatic_cover_selections(decision_id TEXT)")
    connection.execute(
        "CREATE TABLE reviewer_access(singleton INTEGER,revision INTEGER)"
    )
    connection.execute("INSERT INTO reviewer_access VALUES(1,7)")
    connection.execute(
        "CREATE TABLE current_cover_considerations(review_case_id TEXT PRIMARY KEY,"
        "consideration_id TEXT)"
    )
    connection.execute(
        "CREATE TABLE reviewer_service_holds(engine TEXT PRIMARY KEY,"
        "access_revision INTEGER,next_check_at INTEGER,held_at INTEGER)"
    )
    connection.execute(
        "CREATE TABLE reviewer_spending_limit(singleton INTEGER,revision INTEGER)"
    )
    connection.execute(
        "CREATE TABLE reviewer_spending_state(reached_month TEXT,"
        "reached_revision INTEGER)"
    )
    connection.execute(
        "CREATE TABLE reviewer_task_requests(task TEXT,day INTEGER,"
        "requests INTEGER,reached_at INTEGER,PRIMARY KEY(task,day))"
    )
    connection.execute(
        "CREATE TABLE review_preparation_work(work_id TEXT PRIMARY KEY,scan_id TEXT,"
        "connection_name TEXT,library_name TEXT,item_id TEXT,file_identity TEXT,"
        "report_id TEXT,proposal_set_id TEXT,review_case_id TEXT,stage TEXT,"
        "state TEXT,outcome TEXT,refresh_requested INTEGER,"
        "failed_retry_at INTEGER DEFAULT 0)"
    )
    connection.execute(
        "CREATE TABLE current_metadata_report_lineages(connection_name TEXT,"
        "library_name TEXT,item_id TEXT PRIMARY KEY,report_id TEXT)"
    )
    connection.execute(
        "CREATE TABLE current_metadata_reports(connection_name TEXT,"
        "library_name TEXT,item_id TEXT PRIMARY KEY,file_identity TEXT,report_id TEXT)"
    )
    for table in ("current_review_case_lineages", "current_review_packages"):
        connection.execute(
            f"CREATE TABLE {table}(connection_name TEXT,library_name TEXT,"
            "item_id TEXT PRIMARY KEY,report_id TEXT,proposal_set_id TEXT,"
            "review_case_id TEXT,checkpoint INTEGER,outcome TEXT)"
        )
    return connection


@pytest.fixture(autouse=True)
def _kept_cases(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """The cases whose ProposalSet has nothing actionable, which a
    projection never reaches; read by ProposalSet id."""
    kept: set[str] = set()
    monkeypatch.setattr(
        review_preparation,
        "_proposal_actionable",
        lambda _connection, proposal_set_id: proposal_set_id not in kept,
    )
    return kept


def _work(
    connection: sqlite3.Connection,
    case: str,
    item: str,
    *,
    stage: str = "complete",
    state: str = "complete",
) -> None:
    """Make ``case`` the current case of ``item``, as its work last left it."""
    report = f"report-{item}-{case}"
    connection.execute(
        "INSERT OR REPLACE INTO review_preparation_work VALUES"
        "(?,'scan','primary','ebooks',?,'file',?,?,?,?,?,?,0,0)",
        (
            item,
            item,
            report,
            f"proposal-{case}",
            case,
            stage,
            state,
            "case" if state == "complete" else None,
        ),
    )
    connection.execute(
        "INSERT OR REPLACE INTO current_metadata_report_lineages "
        "VALUES('primary','ebooks',?,?)",
        (item, report),
    )
    connection.execute(
        "INSERT OR REPLACE INTO current_metadata_reports "
        "VALUES('primary','ebooks',?,'file',?)",
        (item, report),
    )
    for table in ("current_review_case_lineages", "current_review_packages"):
        connection.execute(
            f"INSERT OR REPLACE INTO {table} "  # noqa: S608 - fixed table names
            "VALUES('primary','ebooks',?,?,?,?,1,'admitted')",
            (item, report, f"proposal-{case}", case),
        )


def _fail(
    connection: sqlite3.Connection,
    at: int,
    revision: int | None,
    model: str = "synthetic/reviewer",
    attempt: str | None = None,
    *,
    code: str = "unavailable",
    engine: str = "openrouter",
    case: str = "case-0",
    item: str | None = None,
) -> str:
    """Record a failed comparison by `model` superseding the case's latest
    one, and make it the case's current comparison and the case its item's
    current case, from reviewer ``attempt`` (none: its own)."""
    (count,) = connection.execute(
        "SELECT count(*) FROM cover_considerations"
    ).fetchone()
    previous = connection.execute(
        "SELECT consideration_id FROM current_cover_considerations "
        "WHERE review_case_id=?",
        (case,),
    ).fetchone()
    consideration_id = f"comparison-{count}"
    connection.execute(
        "INSERT INTO cover_considerations VALUES(?,?,?,?)",
        (
            consideration_id,
            None if previous is None else previous[0],
            at,
            json.dumps(
                {
                    "replay_reference": _REPLAY,
                    "reviewer_access_revision": revision,
                    "reviewer_attempt_id": attempt,
                    "reviewer_engine": engine,
                    "reviewer_model": model,
                    "reviewer_failure": {"attempts": [], "code": code},
                }
            ),
        ),
    )
    connection.execute(
        "INSERT OR REPLACE INTO current_cover_considerations VALUES(?,?)",
        (case, consideration_id),
    )
    _work(connection, case, case if item is None else item)
    return consideration_id


def _due(
    connection: sqlite3.Connection,
    consideration_id: str,
    now: int,
    covers: str = "openrouter",
) -> bool:
    """Whether the comparison is due while the cover reviewer is ready at
    revision 7 on the service ``covers``."""
    (due,) = connection.execute(
        "SELECT " + _COVER_DUE_SQL + " FROM cover_considerations consideration "
        "WHERE consideration_id=:id",
        {
            "id": consideration_id,
            "replay": _REPLAY,
            "ready": 7,
            "cover_engine": covers,
            "now": now,
            "check": paused_service_check(connection, (7, covers), now),
        },
    ).fetchone()
    return bool(due)


@pytest.mark.parametrize("revision", [None, 7])
def test_a_failure_at_the_ready_revision_or_none_waits_for_its_pace(
    revision: int | None,
) -> None:
    """A failed answer that recorded no access revision, or the ready one, is
    not due at any discovery before its pace, is due 1, 2, 4, 8 and 16 hours
    after each failure in a row, and never after the sixth.

    Negative control: with the revision half reading `IS NOT :ready`, the
    failure with no revision is due at every discovery."""
    connection = _store()
    at = 1_000
    latest = _fail(connection, at, revision)
    for hours in (1, 2, 4, 8, 16):
        for poll in range(0, hours * _HOUR, 900):
            assert not _due(connection, latest, at + poll), (hours, poll)
        assert _due(connection, latest, at + hours * _HOUR)
        at += hours * _HOUR
        latest = _fail(connection, at, revision)
    assert not _due(connection, latest, at + 10_000 * _HOUR)


def test_a_failure_at_another_recorded_revision_is_due_at_once() -> None:
    connection = _store()
    latest = _fail(connection, 1_000, 6)
    assert _due(connection, latest, 1_000)


def test_a_failure_recorded_after_the_readiness_read_is_not_due_at_once() -> None:
    """S4 (#2292): a reviewer save to revision 8 and a failed Try again at it,
    both landing after preparation read the reviewer ready at 7, leave the
    failure due only by the readiness the save itself queues: the statement
    reads the live revision, so it is not due at once under the stale 7.

    Negative control: with the live revision left unread (main before
    #2292), the failure at 8 reads as another recorded revision and is due
    at once."""
    connection = _store()
    connection.execute("UPDATE reviewer_access SET revision=8")
    latest = _fail(connection, 1_000, 8)
    assert not _due(connection, latest, 1_000)
    assert not _due(connection, latest, 1_000 + _HOUR)


def test_a_copied_failure_neither_counts_nor_restarts_the_wait() -> None:
    """S2 (#2292): a failure at 1,000 copied at 1,300 by a Book matching
    change carries its attempt, so the pace counts one attempt from the
    original failure: due an hour after it, not two hours after the copy.
    A failure of its own after the copy counts as the second attempt.

    Negative control: counting every failed comparison from the latest
    (main before #2292), the copy is not due until 1,300 + 7,200."""
    connection = _store()
    attempt = "cover_reviewer_attempt_" + "1" * 64
    _fail(connection, 1_000, 7, attempt=attempt)
    copy = _fail(connection, 1_300, 7, attempt=attempt)
    assert not _due(connection, copy, 1_000 + _HOUR - 1)
    assert _due(connection, copy, 1_000 + _HOUR)
    second = _fail(
        connection, 1_000 + _HOUR, 7, attempt="cover_reviewer_attempt_" + "2" * 64
    )
    assert not _due(connection, second, 1_000 + 3 * _HOUR - 1)
    assert _due(connection, second, 1_000 + 3 * _HOUR)


@pytest.mark.parametrize(
    ("kind", "automatic", "decided"),
    [
        ("no_action", False, True),
        ("kept_incumbent", False, True),
        ("selected", False, True),
        ("selected", True, False),
    ],
    ids=["left", "kept", "owner_choice", "automatic_fill"],
)
def test_only_an_owner_decision_stops_a_failed_answer_being_asked_again(
    kind: str, automatic: bool, decided: bool
) -> None:
    """A keep, a leave or the owner's choice is never asked again for its
    failed answer; an automatic fill, which a later answer may replace, is
    asked again by its pace. Preparation and the cover store agree.

    Negative control: counting every `selected` event as decided, the
    automatic fill is never due."""
    connection = _store()
    latest = _fail(connection, 1_000, None)
    connection.execute(
        "INSERT INTO cover_consideration_events VALUES(?,?,?)",
        (latest, kind, "synthetic-decision"),
    )
    if automatic:
        connection.execute(
            "INSERT INTO automatic_cover_selections VALUES(?)",
            ("synthetic-decision",),
        )
    assert _due(connection, latest, 1_000 + _HOUR) is not decided
    # The store's own query, read without its admission.
    query: Any = SQLiteCoverConsiderationRepository.cover_consideration_decided
    store = SimpleNamespace(_connection=connection)
    assert query.__wrapped__(store, latest) is decided


def test_a_new_reviewer_starts_its_own_count_of_failures() -> None:
    """Six failures in a row under one model leave a new model's failures
    their own pace: they count from its first failure, not the old model's.

    Negative control: walking the chain across models, the new model's
    first failure is already past the sixth and is never due by its pace."""
    connection = _store()
    at = 1_000
    for _failure in range(6):
        _fail(connection, at, 7)
        at += 20 * _HOUR
    latest = _fail(connection, at, 7, "synthetic/other-reviewer")
    for hours in (1, 2, 4, 8, 16):
        assert not _due(connection, latest, at + hours * _HOUR - 900), hours
        assert _due(connection, latest, at + hours * _HOUR), hours
        at += hours * _HOUR
        latest = _fail(connection, at, 7, "synthetic/other-reviewer")
    assert not _due(connection, latest, at + 10_000 * _HOUR)


def test_a_credit_refusal_is_due_at_once_and_never_counts_toward_the_pace() -> None:
    """With no pause, a refused-for-credit answer is asked again at once, and
    a model failure after one starts its own count.

    Negative control: walking the chain through the credit refusal, the
    model failure after five others and a refusal is past the fifth and is
    never due by its pace."""
    connection = _store()
    at = 1_000
    for _failure in range(5):
        _fail(connection, at, 7)
        at += 20 * _HOUR
    refused = _fail(connection, at, 7, code="quota_exhausted")
    assert _due(connection, refused, at)
    at += 1
    latest = _fail(connection, at, 7)
    assert not _due(connection, latest, at + _HOUR - 1)
    assert _due(connection, latest, at + _HOUR)


_DAY = 86_400


def _capped(connection: sqlite3.Connection, day: int, task: str = "cover_observation"):
    """Record that ``task``'s daily limit refused a question on ``day``."""
    connection.execute(
        "INSERT INTO reviewer_task_requests VALUES(?,?,5000,?)",
        (task, day, day * _DAY + 50),
    )


def test_a_daily_limit_refusal_is_due_once_the_utc_day_has_passed() -> None:
    """A comparison refused at the daily limit waits for no pace: it is not
    due on its own day, however long after, and is due from the next UTC
    midnight (#2773).

    Negative control: an ordinary failure is due by its pace on the day."""
    connection = _store()
    at = 3 * _DAY + 100
    refused = _fail(connection, at, 7, code="daily_limit", case="case-a")
    failed = _fail(connection, at, 7, case="case-b")
    assert not _due(connection, refused, at + 2 * _HOUR)
    assert not _due(connection, refused, 4 * _DAY - 1)
    assert _due(connection, failed, at + _HOUR)
    assert _due(connection, refused, 4 * _DAY)


def test_a_copied_daily_limit_refusal_waits_no_further_day() -> None:
    """A Book matching change that copies the refusal the day after, as while
    the cover service is paused, leaves it due that day (#2292, #2773).

    Negative control: a refusal of its own that day waits for the next."""
    connection = _store()
    refused_at = 3 * _DAY + 100
    copied_at = 4 * _DAY + 100
    for case, attempt in (("case-a", "attempt-1"), ("case-b", "attempt-2")):
        _fail(
            connection,
            refused_at,
            7,
            "synthetic/reviewer",
            attempt,
            code="daily_limit",
            case=case,
        )
    copied, own = (
        _fail(
            connection,
            copied_at,
            7,
            "synthetic/reviewer",
            attempt,
            code="daily_limit",
            case=case,
        )
        for case, attempt in (("case-a", "attempt-1"), ("case-b", "attempt-3"))
    )
    assert _due(connection, copied, copied_at)
    assert not _due(connection, own, copied_at)
    assert _due(connection, own, 5 * _DAY)


def test_while_the_cover_limit_holds_no_failed_answer_is_due() -> None:
    """While the limit refuses cover questions today, no failed answer is
    due: not one past its pace, a credit refusal, one at another revision,
    or a daily limit refusal of an earlier day. The description limit and an
    earlier day's cover limit hold nothing back (#2773)."""
    connection = _store()
    day = 3
    paced = _fail(connection, day * _DAY, 7, case="case-a")
    credit = _fail(connection, day * _DAY, 7, code="quota_exhausted", case="case-b")
    other = _fail(connection, day * _DAY, 6, case="case-c")
    yesterday = _fail(connection, day * _DAY - 10, 7, code="daily_limit", case="case-d")
    answers = (paced, credit, other, yesterday)
    now = day * _DAY + 2 * _HOUR
    assert [_due(connection, value, now) for value in answers] == [True] * 4
    _capped(connection, day, "description_rewrite")
    _capped(connection, day - 1)
    assert [_due(connection, value, now) for value in answers] == [True] * 4
    _capped(connection, day)
    assert [_due(connection, value, now) for value in answers] == [False] * 4
    assert [_due(connection, value, now + _DAY) for value in answers] == [True] * 4


def test_a_daily_limit_refusal_never_counts_toward_the_pace() -> None:
    """A model failure after a daily limit refusal starts its own count.

    Negative control: after a model failure it is the second in a row and
    waits two hours."""
    connection = _store()
    at = 3 * _DAY
    _fail(connection, at, 7, code="daily_limit", case="case-a")
    after_limit = _fail(connection, at + 10, 7, case="case-a")
    _fail(connection, at, 7, case="case-b")
    after_failure = _fail(connection, at + 10, 7, case="case-b")
    assert _due(connection, after_limit, at + 10 + _HOUR)
    assert not _due(connection, after_failure, at + 10 + _HOUR)
    assert _due(connection, after_failure, at + 10 + 2 * _HOUR)


def test_a_paused_services_check_waits_while_the_cover_limit_holds() -> None:
    """The check of a paused cover service is not due while the limit holds,
    so it is never spent on a question the limit refuses (#2279, #2773)."""
    connection = _store()
    day = 3
    oldest = _fail(connection, day * _DAY, 7, code="quota_exhausted")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,?)",
        (day * _DAY + 10,),
    )
    assert _due(connection, oldest, day * _DAY + 100)
    _capped(connection, day)
    assert not _due(connection, oldest, day * _DAY + 100)


def test_while_a_service_is_paused_only_its_oldest_failed_answer_is_due_at_its_check() -> (
    None
):
    """While the cover service is paused every failed answer waits, a model
    failure at another revision and one another service gave included; at
    its check only the oldest one the owner has not decided is due. A pause
    at another revision is no pause.

    Negative control: without the check term every failed answer is due at
    the check."""
    connection = _store()
    decided = _fail(connection, 900, 7, code="quota_exhausted", case="case-a")
    connection.execute(
        "INSERT INTO cover_consideration_events VALUES(?,?,?)",
        (decided, "kept_incumbent", "synthetic-decision"),
    )
    oldest = _fail(connection, 1_000, 7, code="quota_exhausted", case="case-b")
    other_revision = _fail(connection, 1_100, 6, case="case-c")
    credit = _fail(connection, 1_200, 7, code="spend_limit_reached", case="case-d")
    elsewhere = _fail(
        connection, 1_300, 7, code="quota_exhausted", engine="anthropic", case="case-e"
    )
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,5000)"
    )
    paused = (oldest, other_revision, credit)
    for now in (1_300, 4_999):
        assert [_due(connection, value, now) for value in paused] == [False] * 3
        assert not _due(connection, elsewhere, now)
    assert [_due(connection, value, 5_000) for value in (*paused, elsewhere)] == [
        True,
        False,
        False,
        False,
    ]
    assert not _due(connection, decided, 5_000)
    connection.execute("UPDATE reviewer_service_holds SET access_revision=6")
    assert [_due(connection, value, 1_300) for value in paused] == [True] * 3


def test_a_pause_of_a_service_covers_left_leaves_its_answers_to_the_cover_service() -> (
    None
):
    """Failed answers Anthropic gave before covers moved to OpenAI are asked
    of OpenAI by the normal rule while Anthropic is paused, as for its
    descriptions: one given at another revision at once, credit refusals
    included, and one that recorded none by its pace. Anthropic's pause
    gives them no check.

    Negative control: keying the pause on the service that gave the answer,
    as before, the old Anthropic credit refusals wait for Anthropic's check
    and are never due while it waits."""
    connection = _store()
    refused = [
        _fail(connection, at, 6, code="quota_exhausted", engine="anthropic", case=case)
        for at, case in ((1_000, "case-a"), (1_100, "case-b"))
    ]
    timed_out = _fail(
        connection, 1_200, None, code="timed_out", engine="anthropic", case="case-c"
    )
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('anthropic',7,9000)"
    )
    assert paused_service_check(connection, (7, "openai"), 1_300) is None
    assert [_due(connection, value, 1_300, "openai") for value in refused] == [
        True,
        True,
    ]
    assert not _due(connection, timed_out, 1_200 + _HOUR - 1, "openai")
    assert _due(connection, timed_out, 1_200 + _HOUR, "openai")


def test_a_projection_reads_the_check_only_when_it_can_decide_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`cover_answer_due` reads the paused cover service's check only for a
    case whose answer failed while the pause lets a question through, and
    answers as it would reading the check every time.

    Negative control: reading the check for every projection while a pause
    exists, the answered case and the waiting pause read it too."""
    connection = _store()
    oldest = _fail(connection, 1_000, 7, code="quota_exhausted", case="case-a")
    _fail(connection, 1_100, 7, code="quota_exhausted", case="case-b")
    connection.execute(
        "INSERT INTO cover_considerations VALUES('answered',NULL,1200,?)",
        (json.dumps({"replay_reference": _REPLAY, "reviewer_engine": "openrouter"}),),
    )
    connection.execute(
        "INSERT INTO current_cover_considerations VALUES('case-c','answered')"
    )
    _work(connection, "case-c", "case-c")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,5000)"
    )
    connection.execute(
        "ALTER TABLE review_preparation_work ADD COLUMN cover_reask INTEGER DEFAULT 0"
    )
    read: list[object] = []

    def counted(*arguments: Any) -> str | None:
        read.append(arguments[1])
        return paused_service_check(*arguments)

    monkeypatch.setattr(review_preparation, "paused_service_check", counted)

    def due(case: str, now: int) -> bool:
        return cover_answer_due(connection, case, case, _REPLAY, (7, "openrouter"), now)

    assert [due(case, 4_999) for case in ("case-a", "case-b", "case-c")] == [False] * 3
    assert not due("case-c", 5_000)
    assert read == []
    assert [due(case, 5_000) for case in ("case-a", "case-b")] == [True, False]
    assert read == [(7, "openrouter")] * 2
    assert [due(case, 5_000) for case in ("case-a", "case-b")] == [
        _due(connection, value, 5_000) for value in (oldest, "comparison-1")
    ]


_ITEM = "item-earlier"
_UNREACHED = "UPDATE review_preparation_work SET "


@pytest.mark.parametrize(
    ("change", "reached"),
    [
        (lambda connection, _kept: _work(connection, "new-case", _ITEM), False),
        (
            lambda connection, _kept: connection.execute(
                "UPDATE current_review_case_lineages SET outcome='retired' "
                "WHERE item_id=?",
                (_ITEM,),
            ),
            False,
        ),
        (lambda _connection, kept: kept.add("proposal-earlier-case"), False),
        (
            lambda connection, _kept: connection.execute(
                _UNREACHED + "refresh_requested=1 WHERE item_id=?", (_ITEM,)
            ),
            False,
        ),
        (
            lambda connection, _kept: connection.execute(
                _UNREACHED + "stage='extraction',state='failed' WHERE item_id=?",
                (_ITEM,),
            ),
            False,
        ),
        (
            lambda connection, _kept: connection.execute(
                "UPDATE current_review_case_lineages SET outcome='superseded' "
                "WHERE item_id=?",
                (_ITEM,),
            ),
            True,
        ),
        (
            lambda connection, _kept: connection.execute(
                _UNREACHED + "stage='projection',state='running' WHERE item_id=?",
                (_ITEM,),
            ),
            True,
        ),
        (
            lambda connection, _kept: connection.execute(
                _UNREACHED + "stage='projection',state='failed' WHERE item_id=?",
                (_ITEM,),
            ),
            True,
        ),
        (
            lambda connection, _kept: connection.execute(
                _UNREACHED + "stage='projection',state='failed',failed_retry_at=5001 "
                "WHERE item_id=?",
                (_ITEM,),
            ),
            False,
        ),
        (
            lambda connection, _kept: connection.execute(
                _UNREACHED + "stage='projection',state='failed',failed_retry_at=NULL "
                "WHERE item_id=?",
                (_ITEM,),
            ),
            False,
        ),
    ],
    ids=[
        "item_has_a_new_case",
        "case_retired",
        "case_kept",
        "awaiting_a_fresh_read",
        "failed_before_projection",
        "case_superseded",
        "projecting",
        "projection_failed",
        "projection_failed_and_not_due",
        "projection_failed_until_the_owner_asks",
    ],
)
def test_a_paused_service_checks_its_oldest_answer_a_projection_reaches(
    _kept_cases: set[str],
    change: Any,
    reached: bool,
) -> None:
    """A paused service's check is its oldest failed answer of a current
    case (admitted or superseded) whose work a projection reaches: complete,
    or projecting, or whose projection failed and is due its retry. An
    answer of an item's earlier case, whose comparison pointer stays after
    the item gets a new case, of a retired case, of a case kept with nothing
    actionable, or of a work waiting to be read afresh, failed before
    projection or not due its retry, never holds the check, so the newer
    answer of a current case is asked.

    Negative control: with every current comparison a candidate, as
    before, the first five cases and the last two fail: the unreached answer
    keeps the check and the current case's answer is never due."""
    connection = _store()
    earlier = _fail(
        connection, 500, 6, code="timed_out", case="earlier-case", item=_ITEM
    )
    current = _fail(connection, 1_000, 7, code="quota_exhausted", case="current-case")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,5000)"
    )
    change(connection, _kept_cases)
    assert not _due(connection, current, 4_999)
    assert [_due(connection, value, 5_000) for value in (earlier, current)] == [
        reached,
        not reached,
    ]


def test_a_librarys_check_is_its_own_oldest_failed_answer() -> None:
    """A discovery or projection names its own library, so an older failed
    answer in a library no discovery reaches, removed from Settings or
    unanswered, never holds the check of another; every library's answers
    count when none is named, and only the listed ones' for the owner.

    Negative control: with the oldest answer of the whole store the check,
    as before, the listed library's answer is never its check."""
    connection = _store()
    removed = _fail(connection, 500, 7, code="quota_exhausted", case="removed-case")
    connection.execute("UPDATE review_preparation_work SET library_name='old'")
    for table in (
        "current_metadata_report_lineages",
        "current_metadata_reports",
        "current_review_case_lineages",
        "current_review_packages",
    ):
        connection.execute(
            f"UPDATE {table} SET library_name='old'"  # noqa: S608 - fixed table names
        )
    listed = _fail(connection, 1_000, 7, code="quota_exhausted", case="listed-case")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,5000)"
    )
    connection.execute(
        "ALTER TABLE review_preparation_work ADD COLUMN cover_reask INTEGER DEFAULT 0"
    )

    def check(*libraries: tuple[str, str]) -> str | None:
        return paused_service_check(
            connection, (7, "openrouter"), 5_000, libraries or None
        )

    assert check() == removed
    assert check(("primary", "old")) == removed
    assert check(("primary", "ebooks")) == listed
    assert check(("primary", "comics")) is None
    assert cover_answer_due(
        connection, "listed-case", "listed-case", _REPLAY, (7, "openrouter"), 5_000
    )


def test_a_check_that_failed_unsent_waits_for_its_own_pace() -> None:
    """A due check that failed before it was sent leaves the pause due; the
    latest such failure is then the check, 1, 2, 4, 8 and 16 hours after one
    to five in a row and a day after each later one, and no other answer is
    asked meanwhile (#2831). One the owner's Scan now adds to another cover
    is the latest in its turn.

    Negative control: with the oldest answer always the check (main before
    #2831), the first poll after the failure asks case-b."""
    connection = _store()
    _fail(connection, 1_000, 7, code="quota_exhausted", case="case-a")
    waiting = _fail(connection, 1_100, 7, code="quota_exhausted", case="case-b")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,5000)"
    )
    ready = (7, "openrouter")
    at = 5_000
    for hours in (1, 2, 4, 8, 16, 24, 24):
        unsent = _fail(connection, at, 7, code="unreachable", case="case-a")
        due = at + hours * _HOUR
        assert paused_service_next_check(connection, ready, at) == (unsent, due)
        for now in (at, due - 1):
            assert paused_service_check(connection, ready, now) is None
            assert not _due(connection, unsent, now)
            assert not _due(connection, waiting, now)
        assert _due(connection, unsent, due)
        assert not _due(connection, waiting, due)
        at = due
    latest = _fail(connection, at + 60, 7, code="unreachable", case="case-b")
    assert paused_service_next_check(connection, ready, at + 60) == (
        latest,
        at + 60 + _HOUR,
    )


@pytest.mark.parametrize(
    ("at", "revision", "code"),
    [
        (4_999, 7, "timed_out"),
        (5_000, 6, "unreachable"),
        (5_000, None, "unreachable"),
        (5_000, 7, "quota_exhausted"),
        (5_000, 7, "daily_limit"),
    ],
    ids=["before_due", "other_revision", "no_revision", "credit", "daily_limit"],
)
def test_an_answer_that_is_no_unsent_check_delays_no_check(
    at: int, revision: int | None, code: str
) -> None:
    """Only a failure of the ready reviewer's own since the check fell due,
    for no credit or daily limit, is a check that was never sent: after any
    other, the oldest failed answer is still the check at once (#2831)."""
    connection = _store()
    oldest = _fail(connection, 1_000, 7, code="quota_exhausted", case="case-a")
    _fail(connection, at, revision, code=code, case="case-b")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,5000)"
    )
    assert paused_service_next_check(connection, (7, "openrouter"), 5_000) == (
        oldest,
        5_000,
    )


def test_a_copied_or_kept_failure_is_no_unsent_check(_kept_cases: set[str]) -> None:
    """A Book matching change that copies an older failure once the check is
    due is no attempt of its own, and a kept case's unsent failure is asked
    by nothing, so neither delays the check (#2831).

    Negative controls: reading the copy's own time, or a kept case's answer,
    the oldest answer is not the check at once."""
    connection = _store()
    oldest = _fail(connection, 1_000, 7, code="quota_exhausted", case="case-a")
    for at in (2_000, 5_100):
        _fail(connection, at, 7, code="timed_out", case="case-b", attempt="one")
    _fail(connection, 5_200, 7, code="unreachable", case="case-c")
    _kept_cases.add("proposal-case-c")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,5000)"
    )
    assert paused_service_next_check(connection, (7, "openrouter"), 5_300) == (
        oldest,
        5_000,
    )


def test_failures_from_before_the_check_fell_due_lengthen_no_unsent_wait() -> None:
    """Only the attempts since the check fell due are unsent checks, so a
    cover the same model failed five times before the pause waits one hour
    after its first unsent check, not a day (#2831).

    Negative control: counting the whole run of failures, it waits a day."""
    connection = _store()
    for at in range(1_000, 1_500, 100):
        _fail(connection, at, 7, code="timed_out", case="case-a")
    unsent = _fail(connection, 5_000, 7, code="unreachable", case="case-a")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,5000)"
    )
    assert paused_service_next_check(connection, (7, "openrouter"), 5_000) == (
        unsent,
        5_000 + _HOUR,
    )


@pytest.mark.parametrize("unsent", [1, 5])
def test_a_copy_since_the_check_fell_due_counts_no_unsent_check(unsent: int) -> None:
    """A Book matching change that copies an earlier failure once the check
    is due adds no unsent check, so the checks that then fail unsent wait as
    if the copy were not there: an hour after the first, 16 after the fifth
    (#2835).

    Negative control: counting each comparison made since the check fell due
    by its own time, the copy's attempt counts and each wait is the next
    longer one."""
    connection = _store()
    for at in (2_000, 5_100):
        _fail(connection, at, 7, code="timed_out", attempt="one")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,5000)"
    )
    at = 5_100
    for _check in range(unsent):
        at += 100
        latest = _fail(connection, at, 7, code="unavailable")
    assert paused_service_next_check(connection, (7, "openrouter"), at) == (
        latest,
        at + (_HOUR << (unsent - 1)),
    )


def test_the_next_check_of_several_libraries_is_the_earliest_of_theirs() -> None:
    """Each library's poll asks its own check, so with one library's check
    failed unsent the next check is the other's, at once, and with both
    failed it is the one whose pace ends first (#2831).

    Negative control: reading the latest unsent check of all of them, the
    owner is shown the first library's time while the other's check goes."""
    connection = _store()
    ready = (7, "openrouter")
    both = {("primary", "ebooks"), ("primary", "comics")}

    def fail(at: int, library: str, code: str) -> str:
        failed = _fail(connection, at, 7, code=code, case=f"case-{library}")
        for table in (
            "review_preparation_work",
            "current_metadata_report_lineages",
            "current_metadata_reports",
            "current_review_case_lineages",
            "current_review_packages",
        ):
            connection.execute(
                f"UPDATE {table} SET library_name=? "  # noqa: S608 - fixed names
                "WHERE item_id=?",
                (library, f"case-{library}"),
            )
        return failed

    fail(1_000, "ebooks", "quota_exhausted")
    comics = fail(1_100, "comics", "quota_exhausted")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) VALUES('openrouter',7,5000)"
    )
    ebooks = fail(5_000, "ebooks", "unreachable")
    for libraries in (both, None):
        assert paused_service_next_check(connection, ready, 5_000, libraries) == (
            comics,
            5_000,
        )
    fail(5_100, "comics", "unreachable")
    for libraries in (both, None):
        assert paused_service_next_check(connection, ready, 5_100, libraries) == (
            ebooks,
            5_000 + _HOUR,
        )


# --- The monthly limit (ADR-0120, #2278) --------------------------------------


def _limit_reached(connection: sqlite3.Connection, month: str, revision: int) -> None:
    """A monthly limit at ``revision`` that refused a question in ``month``."""
    connection.execute("DELETE FROM reviewer_spending_limit")
    connection.execute("INSERT INTO reviewer_spending_limit VALUES(1,?)", (revision,))
    connection.execute("DELETE FROM reviewer_spending_state")
    connection.execute(
        "INSERT INTO reviewer_spending_state VALUES(?,?)", (month, revision)
    )


@pytest.mark.parametrize("code", ["spending_limit", "spending_held"])
def test_a_spending_refusal_is_never_due_by_its_pace(code: str) -> None:
    """One left out at the monthly limit, or held, waits for a release or
    the owner, however long; a model failure after it starts its own count
    (decision 17).

    Negative control: an ordinary failure beside it is due by its pace."""
    connection = _store()
    at = 3 * _DAY
    refused = _fail(connection, at, 7, code=code, case="case-a")
    failed = _fail(connection, at, 7, case="case-b")
    assert _due(connection, failed, at + _HOUR)
    for now in (at + _HOUR, at + 16 * _HOUR, at + 40 * _DAY):
        assert not _due(connection, refused, now)
    after = _fail(connection, at + 10, 7, case="case-a")
    assert _due(connection, after, at + 10 + _HOUR)


def test_while_the_monthly_limit_is_reached_no_failed_answer_is_due() -> None:
    """While the limit refused a question this UTC month under its live
    revision, no failed answer is due, a paused service's check included;
    a new month or another limit revision lets them be due again (decisions
    14 and 17)."""
    connection = _store()
    now = 3 * _DAY + 2 * _HOUR
    paced = _fail(connection, 3 * _DAY, 7, case="case-a")
    credit = _fail(connection, 3 * _DAY, 7, code="quota_exhausted", case="case-b")
    other = _fail(connection, 3 * _DAY, 6, case="case-c")
    answers = (paced, credit, other)
    assert [_due(connection, value, now) for value in answers] == [True] * 3
    _limit_reached(connection, "1969-12", 2)
    assert [_due(connection, value, now) for value in answers] == [True] * 3
    _limit_reached(connection, "1970-01", 2)
    assert [_due(connection, value, now) for value in answers] == [False] * 3
    assert [_due(connection, value, 31 * _DAY) for value in answers] == [True] * 3
    connection.execute("UPDATE reviewer_spending_limit SET revision=3")
    assert [_due(connection, value, now) for value in answers] == [True] * 3
    connection.execute("UPDATE reviewer_spending_limit SET revision=2")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) "
        "VALUES('openrouter',7,?)",
        (3 * _DAY + 10,),
    )
    assert not _due(connection, credit, now)


def test_scan_now_still_asks_an_answer_left_out_at_the_limit() -> None:
    """The owner's Scan now or Retry marks the work, and its projection asks
    the answer left out at the monthly limit, even while the limit holds
    (decision 17); so does a release.

    Negative control: unmarked, it is not asked."""
    connection = _store()
    at = 3 * _DAY
    _fail(connection, at, 7, code="spending_limit", case="case-a")
    connection.execute(
        "ALTER TABLE review_preparation_work ADD COLUMN cover_reask INTEGER DEFAULT 0"
    )
    _limit_reached(connection, "1970-01", 2)

    def asked() -> bool:
        return cover_answer_due(
            connection, "case-a", "case-a", _REPLAY, (7, "openrouter"), at + _HOUR
        )

    assert not asked()
    connection.execute("UPDATE review_preparation_work SET cover_reask=1")
    assert asked()


def test_a_pause_for_unconfirmed_charges_checks_an_answer_from_since_it_began() -> None:
    """A pause for unconfirmed charges asks, at its check, an answer that
    waited since the pause began rather than an older one (decision 10).

    Negative control: a pause with no start asks the oldest."""
    connection = _store()
    oldest = _fail(connection, 1_000, 7, code="quota_exhausted", case="case-a")
    since = _fail(connection, 3_000, 7, code="unconfirmed_charges", case="case-b")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) "
        "VALUES('openrouter',7,5000)"
    )
    assert paused_service_check(connection, (7, "openrouter"), 5_000) == oldest
    connection.execute("UPDATE reviewer_service_holds SET held_at=2000")
    assert paused_service_check(connection, (7, "openrouter"), 5_000) == since
    assert _due(connection, since, 5_000) and not _due(connection, oldest, 5_000)


def test_a_pause_for_unconfirmed_charges_checks_an_answer_it_refused() -> None:
    """At its check, a pause for unconfirmed charges asks an answer it
    refused unsent rather than one of the three that were charged, even one
    attempted as it began (decision 10)."""
    connection = _store()
    refused = _fail(connection, 3_000, 7, code="unconfirmed_charges", case="case-a")
    charged = _fail(connection, 4_000, 7, code="timed_out", case="case-b")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at,"
        "held_at) VALUES('openrouter',7,5000,4000)"
    )
    assert paused_service_check(connection, (7, "openrouter"), 5_000) == refused
    assert _due(connection, refused, 5_000) and not _due(connection, charged, 5_000)


@pytest.mark.parametrize("code", ("spending_limit", "spending_held"))
def test_an_answer_held_by_the_monthly_limit_is_no_pauses_check(code: str) -> None:
    """A cover refused at the monthly limit, or held, spends no paused
    service's check, even as the oldest (decision 17)."""
    connection = _store()
    _fail(connection, 1_000, 7, code=code, case="case-a")
    later = _fail(connection, 3_000, 7, code="quota_exhausted", case="case-b")
    connection.execute(
        "INSERT INTO reviewer_service_holds(engine,access_revision,next_check_at) "
        "VALUES('openrouter',7,5000)"
    )
    assert paused_service_check(connection, (7, "openrouter"), 5_000) == later
