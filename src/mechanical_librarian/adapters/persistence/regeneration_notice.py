"""The upgrade notice's state, read from the ledger (ADR-0108; contract S14).

The latest `derived_regenerations` row names the regeneration, its epoch and
`decision_ordinal_hwm`: an owner answer at or below that ordinal was given
before it, and its audit counts the writes it kept for their read-back
(#2200). Each such answer's first final `carry_outcomes` row of that epoch
is its book's first new case: carried is kept, the other final outcomes are
asked again where the field has decision actions there. A record answer from
before with no final row of that epoch is not yet checked while a new case
can still come for it: its library is configured, and either has not
completed a scan, or its work is still preparing, or reached a case whose
check is still provisional. The scan tables are derived, so every scan they
hold ran after the latest regeneration; a completed scan whose discovery
succeeded leaves exactly the works it listed. A work it left out, or one
that ended without a case (nothing to decide, only evidence, or a failure it
does not retry), has no new case to check, so the answer stops counting; a
later scan that makes a case runs the check then, and its outcome is final.
The one dismissal per regeneration is `regeneration_notice_dismissals`.
The destinations a build writes for the first time are those a consent
carry added at any regeneration since the last dismissed one, up to the
latest (#2184), whatever has happened to the consents since: a later carry
retires the added row and keeps it.

What the notice lists as set aside is the `regeneration_set_aside` rows of
every regeneration since the last dismissed one, up to the latest, in run
order and then each run's order, a work two runs listed once (#2195), each
work's title read from the record and its case from the current lineage
(#2155). A dismissal names the latest regeneration by its id and its finish
second, since restoring the database and running the same build again can
give the next run the id an earlier one had (#2232). `reviewer_requests` is derived, so it counts only what
preparation asked the reviewer since the regeneration: each question with no
kept answer, counted once in its own short write as it is sent, whatever
then becomes of its attempt (#2189).

What the notice lists as reset is read from the same runs' audit rows: each
run's ledger formats before and after name the migration steps it ran, and
those steps' words say what they reset (#2156). A step resets only once the
owner confirmed it, so a run that crossed one reset it; nothing more is
stored.

What the notice names as a changed option is read from the same runs: a run
that crossed the derived version from which an option means something new,
while a configured library's current resolution sends that option to
Automatic (#1347).
"""

from __future__ import annotations

import json
import sqlite3
from typing import Final, cast

from mechanical_librarian.adapters.persistence import ledger_migrations
from mechanical_librarian.adapters.persistence.genre_lists import (
    current_library_resolution,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    answer_written_sql,
)
from mechanical_librarian.adapters.persistence.review_sql import result_ignored_sql
from mechanical_librarian.adapters.persistence.transactions import ConnectionScoped
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.regeneration_notice import (
    RegenerationNotice,
    RegenerationNoticeDismissalInvalid,
    SetAsideKind,
    SetAsideWork,
)
from mechanical_librarian.application.reviewer_answers import ReviewerAnswerTask
from mechanical_librarian.domain.question_check import PROVISIONAL_CARRY_OUTCOMES

_PROVISIONAL = ",".join(
    f"'{outcome}'" for outcome in sorted(PROVISIONAL_CARRY_OUTCOMES)
)
_LATEST_SQL = (
    "SELECT regeneration.regeneration_id,regeneration.derived_epoch_after,"
    "regeneration.finished_at,regeneration.decision_ordinal_hwm,"
    # An audit row written before the run kept sent writes for their
    # read-back has no such count (#2200).
    "COALESCE(json_extract(regeneration.counts_document,"
    "'$.writes_kept_for_readback'),0),EXISTS("
    "SELECT 1 FROM regeneration_notice_dismissals dismissal "
    "WHERE dismissal.regeneration_id=regeneration.regeneration_id) "
    "FROM derived_regenerations regeneration "
    "ORDER BY regeneration.regeneration_id DESC LIMIT 1"
)
# Each answer given before the regeneration, at its first final outcome of
# the regeneration's epoch: kept, and asked again on a field with decision
# actions, or over a value that was still to be written and was lost
# (`lost_answer_sql`, #3013); the notice counts no other field there is
# nothing to answer on.
_FIRST_CASES_SQL = (
    "WITH earlier(decision_id) AS (SELECT decision_id FROM human_decisions "
    "WHERE ordinal<=:hwm UNION ALL SELECT decision_id "
    "FROM owner_authored_descriptions WHERE ordinal<=:hwm), "
    "checked AS (SELECT outcome.review_case_id,outcome.destination,"
    "outcome.answer_id,outcome.outcome,ROW_NUMBER() OVER (PARTITION BY outcome.answer_id "
    "ORDER BY outcome.checked_at,outcome.review_case_id,outcome.episode) place "
    "FROM carry_outcomes outcome WHERE outcome.derived_epoch=:epoch "
    f"AND outcome.outcome NOT IN ({_PROVISIONAL}) "
    "AND outcome.answer_id IN (SELECT decision_id FROM earlier)) "
    "SELECT COALESCE(SUM(checked.outcome='carried'),0),"
    "COALESCE(SUM(checked.outcome IN ('question_changed','target_changed',"
    "'asked_again','invalid') AND EXISTS (SELECT 1 FROM review_case_field_facts "
    "facts JOIN review_cases rc ON rc.review_case_id=facts.review_case_id "
    "WHERE facts.review_case_id=checked.review_case_id "
    "AND facts.destination=checked.destination "
    "AND (facts.has_owner_decision_actions=1 OR (checked.destination<>'cover' "
    "AND checked.outcome<>'question_changed' AND EXISTS (SELECT 1 "
    "FROM human_decisions lost WHERE lost.decision_id=checked.answer_id) "
    "AND NOT " + result_ignored_sql("rc", "facts.destination") + ")))),0) "
    "FROM checked WHERE checked.place=1"
)
# The record's answers from before the regeneration that the check runs on
# and no new case has settled yet, while one can still come: the library is
# configured, and has no completed scan (a library's one scan row leaves
# `completed` when its next scan is requested), or the work is still
# preparing, or its row reached a case. A cover is checked only if it is a
# choice not yet written, and only at a complete comparison, which a case
# may never get, so a case alone does not keep it counting (#2154); a
# current case with a complete comparison does, since its check is retried
# there until it writes an outcome.
_NOT_YET_CHECKED_SQL = (
    "SELECT COUNT(*) FROM owner_field_answers record WHERE record.ordinal<=:hwm "
    "AND (record.destination<>'cover' OR (record.outcome='accept' AND NOT "
    + answer_written_sql("record.answer_id")
    + ")) AND record.pin_fingerprint IS NULL "
    "AND record.outcome<>'pin' AND NOT EXISTS (SELECT 1 FROM carry_outcomes "
    "outcome WHERE outcome.answer_id=record.answer_id "
    f"AND outcome.derived_epoch=:epoch AND outcome.outcome NOT IN ({_PROVISIONAL})) "
    "AND EXISTS (SELECT 1 FROM json_each(:configured) configured "
    "WHERE json_extract(configured.value,'$[0]')=record.connection_name "
    "AND json_extract(configured.value,'$[1]')=record.library_name) "
    "AND (NOT EXISTS (SELECT 1 FROM review_preparation_scans scan "
    "WHERE scan.connection_name=record.connection_name "
    "AND scan.library_name=record.library_name "
    "AND scan.state IN ('completed','completed_with_failures') "
    "AND scan.discovery_failure IS NULL) "
    "OR EXISTS (SELECT 1 FROM review_preparation_work work "
    "WHERE work.connection_name=record.connection_name "
    "AND work.library_name=record.library_name AND work.item_id=record.item_id "
    "AND (work.state IN ('queued','delayed','running') OR (work.outcome='case' "
    "AND record.destination<>'cover'))) "
    "OR (record.destination='cover' AND EXISTS (SELECT 1 "
    "FROM current_review_case_lineages lineage "
    "JOIN current_cover_considerations current "
    "ON current.review_case_id=lineage.review_case_id "
    "JOIN cover_considerations consideration "
    "ON consideration.consideration_id=current.consideration_id "
    "WHERE lineage.connection_name=record.connection_name "
    "AND lineage.library_name=record.library_name "
    "AND lineage.item_id=record.item_id "
    "AND json_extract(consideration.currentness_document,'$.provider_fetching')=0 "
    "AND NOT (record.review_case_id=lineage.review_case_id AND record.episode="
    "COALESCE((SELECT episode.decision_floor FROM review_case_episodes episode "
    "WHERE episode.review_case_id=lineage.review_case_id),0)))))"
)


# The destinations granted because a build added them, by any regeneration
# after the last dismissed one, up to the latest.
_ADDED_DESTINATIONS_SQL = (
    "SELECT DISTINCT json_extract(document,'$.consent.destination') "
    "FROM field_effect_consents "
    "WHERE json_extract(document,'$.basis.kind')='upgrade_added' "
    "AND json_extract(document,'$.basis.derived_epoch')>COALESCE(("
    "SELECT MAX(regeneration.derived_epoch_after) "
    "FROM derived_regenerations regeneration "
    "JOIN regeneration_notice_dismissals dismissal "
    "ON dismissal.regeneration_id=regeneration.regeneration_id),0) "
    "AND json_extract(document,'$.basis.derived_epoch')<=:epoch ORDER BY 1"
)
# The regenerations since the last dismissed one, up to the latest: their
# ids are above this one's.
_LAST_DISMISSED = (
    "COALESCE((SELECT MAX(regeneration_id) FROM regeneration_notice_dismissals),0)"
)
# The works those regenerations set aside, in run order and each run's own
# order, each with the record's title for that field and the work's current
# case, if any.
_SET_ASIDE_SQL = (
    "SELECT aside.kind,aside.connection_name,aside.library_name,aside.item_id,"
    "aside.destination,record.display_title,lineage.review_case_id "
    "FROM regeneration_set_aside aside LEFT JOIN owner_field_answers record "
    "ON record.connection_name=aside.connection_name "
    "AND record.library_name=aside.library_name "
    "AND record.item_id=aside.item_id AND record.destination=aside.destination "
    "LEFT JOIN current_review_case_lineages lineage "
    "ON lineage.connection_name=aside.connection_name "
    "AND lineage.library_name=aside.library_name AND lineage.item_id=aside.item_id "
    f"WHERE aside.regeneration_id>{_LAST_DISMISSED} "
    "AND aside.regeneration_id<=:regeneration AND aside.kind<>'policy_settled' "
    "ORDER BY aside.regeneration_id,aside.position"
)
_POLICY_SETTLED_SQL = (
    "SELECT EXISTS(SELECT 1 FROM regeneration_set_aside "
    f"WHERE regeneration_id>{_LAST_DISMISSED} "
    "AND regeneration_id<=:regeneration AND kind='policy_settled')"
)
# The ledger formats each of those regenerations migrated from and to, in
# run order.
_FORMATS_SQL = (
    "SELECT ledger_format_version_before,ledger_format_version_after "
    f"FROM derived_regenerations WHERE regeneration_id>{_LAST_DISMISSED} "
    "AND regeneration_id<=:regeneration ORDER BY regeneration_id"
)
_REVIEWER_REQUESTS_SQL = "SELECT COALESCE(SUM(requests),0) FROM reviewer_requests"
# The derived version from which Add missing values for genres is Tidy and
# add (#1347): a regeneration that crossed it changed what the option does.
GENRES_ADD_TIDIES_FROM: Final = 79
# Whether one of those regenerations crossed it; the notice then names it
# for a configured library whose current resolution has genres on Tidy and
# add with Automatic deciding them.
_GENRES_ADD_TIDIES_SQL = (
    "SELECT EXISTS(SELECT 1 FROM derived_regenerations "
    f"WHERE regeneration_id>{_LAST_DISMISSED} "
    "AND regeneration_id<=:regeneration "
    f"AND derived_version_before<{GENRES_ADD_TIDIES_FROM} "
    f"AND derived_version_after>={GENRES_ADD_TIDIES_FROM})"
)


class ReviewerRequestCounting(ConnectionScoped):
    """The upgrade notice's count of questions preparation sent (#2155)."""

    def count_reviewer_request(self, task: ReviewerAnswerTask) -> None:
        """Count one question sent the reviewer with no kept answer, in its
        own transaction, as it is sent (#2189)."""
        transaction = self._transaction("count_reviewer_request")
        try:
            transaction.begin()
            self._connection.execute(
                "INSERT INTO reviewer_requests(task,requests) VALUES(?,1) "
                "ON CONFLICT(task) DO UPDATE SET requests=requests+1",
                (task,),
            )
            transaction.commit()
        except sqlite3.Error as error:
            transaction.rollback()
            raise MetadataReportError(
                "reviewer request count is unavailable"
            ) from error
        except BaseException:
            transaction.rollback()
            raise


class SQLiteRegenerationNoticeStore(ConnectionScoped):
    """`RegenerationNoticeStore` over the application database."""

    def read_regeneration_notice(
        self, configured: frozenset[tuple[str, str]]
    ) -> RegenerationNotice | None:
        transaction = self._transaction("read_regeneration_notice", deferred=True)
        try:
            transaction.begin()
            latest = self._connection.execute(_LATEST_SQL).fetchone()
            notice = None
            if latest is not None:
                regeneration_id, epoch, finished_at, hwm, readback, dismissed = latest
                bounds = {"epoch": epoch, "hwm": hwm}
                kept, asked_again = self._connection.execute(
                    _FIRST_CASES_SQL, bounds
                ).fetchone()
                (not_yet_checked,) = self._connection.execute(
                    _NOT_YET_CHECKED_SQL,
                    {**bounds, "configured": json.dumps(sorted(configured))},
                ).fetchone()
                added = tuple(
                    destination
                    for (destination,) in self._connection.execute(
                        _ADDED_DESTINATIONS_SQL, bounds
                    )
                )
                listed = {"regeneration": regeneration_id}
                # A work two runs set aside is listed once, where it first
                # was.
                set_aside = tuple(
                    dict.fromkeys(
                        SetAsideWork(
                            cast(SetAsideKind, kind),
                            connection,
                            library,
                            item_id,
                            destination,
                            title,
                            case,
                        )
                        for (
                            kind,
                            connection,
                            library,
                            item_id,
                            destination,
                            title,
                            case,
                        ) in self._connection.execute(_SET_ASIDE_SQL, listed).fetchall()
                    )
                )
                (settled,) = self._connection.execute(
                    _POLICY_SETTLED_SQL, listed
                ).fetchone()
                (requests,) = self._connection.execute(
                    _REVIEWER_REQUESTS_SQL
                ).fetchone()
                reset = tuple(
                    dict.fromkeys(
                        word
                        for before, after in self._connection.execute(
                            _FORMATS_SQL, listed
                        )
                        for step in ledger_migrations.steps_from(before, after) or ()
                        for word in step.reset_words
                    )
                )
                (crossed,) = self._connection.execute(
                    _GENRES_ADD_TIDIES_SQL, listed
                ).fetchone()
                tidies = crossed and any(
                    resolved is not None
                    and dict(resolved.options).get("genres") == "add"
                    and dict(resolved.destinations).get("genres") == "automatic"
                    for resolved in (
                        current_library_resolution(self._connection, library)
                        for library in sorted({library for _, library in configured})
                    )
                )
                notice = RegenerationNotice(
                    regeneration_id=regeneration_id,
                    derived_epoch=epoch,
                    finished_at=finished_at,
                    kept=kept,
                    asked_again=asked_again,
                    not_yet_checked=not_yet_checked,
                    added_destinations=added,
                    dismissed=bool(dismissed),
                    set_aside=set_aside,
                    set_aside_total=len(set_aside),
                    policy_check_settled=bool(settled),
                    reviewer_requests=requests,
                    writes_kept_for_readback=readback,
                    reset=reset,
                    changed_options=("genres_add_tidies",) if tidies else (),
                )
            transaction.commit()
            return notice
        except sqlite3.Error as error:
            transaction.rollback()
            raise MetadataReportError("regeneration notice is unavailable") from error
        except BaseException:
            transaction.rollback()
            raise

    def dismiss_regeneration_notice(
        self, regeneration_id: int, finished_at: int, dismissed_at: int
    ) -> bool:
        if (
            type(regeneration_id) is not int
            or regeneration_id < 1
            or type(finished_at) is not int
            or finished_at < 0
            or type(dismissed_at) is not int
            or dismissed_at < 0
        ):
            raise RegenerationNoticeDismissalInvalid
        transaction = self._transaction("dismiss_regeneration_notice")
        try:
            transaction.begin()
            latest = self._connection.execute(
                "SELECT regeneration_id,finished_at FROM derived_regenerations "
                "ORDER BY regeneration_id DESC LIMIT 1"
            ).fetchone()
            # Only the latest regeneration's notice is shown, and its finish
            # tells it from an earlier run with the same id (#2232); the
            # ledger's own rule is checked here so the write never leaves a
            # store that would not open (`regeneration_notice_dismissals`).
            if (
                latest is None
                or latest[0] != regeneration_id
                or latest[1] != finished_at
                or dismissed_at < finished_at
            ):
                raise RegenerationNoticeDismissalInvalid
            dismissed = (
                self._connection.execute(
                    "INSERT INTO regeneration_notice_dismissals(regeneration_id,"
                    "dismissed_at) VALUES(?,?) "
                    "ON CONFLICT(regeneration_id) DO NOTHING",
                    (regeneration_id, dismissed_at),
                ).rowcount
                == 1
            )
            transaction.commit()
            return dismissed
        except sqlite3.Error as error:
            transaction.rollback()
            raise MetadataReportError("regeneration notice is unavailable") from error
        except BaseException:
            transaction.rollback()
            raise


__all__ = ["ReviewerRequestCounting", "SQLiteRegenerationNoticeStore"]
