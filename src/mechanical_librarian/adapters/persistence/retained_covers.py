"""Bindings and removal obligations for retained originals (#1363, ADR-0093).

A binding is an append-only row written before an automatic cover write that
replaces a populated cover: it binds the original's digest to that plan and
its decision. The copy stays while the plan is verified. A plan that ends any
other way gets a removal obligation in the same transaction as its terminal
state, and the obligation is retried until the bytes are gone.
"""

from __future__ import annotations

import json
import re
import sqlite3

from mechanical_librarian.adapters.persistence.regeneration_backup import (
    KeptFiles,
    database_kept_files,
)
from mechanical_librarian.adapters.persistence.transactions import (
    ConnectionScoped,
    local_operation,
)
from mechanical_librarian.adapters.retained_covers import (
    MAXIMUM_ORIGINAL_BYTES,
    MAXIMUM_RETAINED_BYTES,
    MAXIMUM_RETAINED_ENTRIES,
    MAXIMUM_STORED_BYTES,
    MAXIMUM_STORED_ENTRIES,
)
from mechanical_librarian.domain.field_effect import (
    FieldEffectError,
    FieldEffectOperation,
)

_DIGEST = re.compile(r"[0-9a-f]{64}")
# The bounded review list of automatic switches: the most recent this many
# verified switches keep their originals, while their originals together take
# no more than this many bytes. Leaving the list releases the original, so
# continuous switching settles well below the store's bound of 2,000 entries
# and 2 GiB, however large the covers are (#1363, ADR-0093, #1418).
MAXIMUM_LISTED_SWITCHES = 1000
MAXIMUM_LISTED_BYTES = 3 * MAXIMUM_RETAINED_BYTES // 4
# A removal that failed on each of its three attempts is tried again once
# this long after its last failure, so a passing fault does not hold its
# place in the store for good (#1418).
STUCK_REMOVAL_RETRY_SECONDS = 24 * 60 * 60
# Another binding of the same digest that has no removal still needs the file,
# whether its write is pending or verified.
_SHARED_SQL = (
    "EXISTS (SELECT 1 FROM retained_cover_bindings other "
    "WHERE other.original_digest=binding.original_digest "
    "AND other.plan_id<>binding.plan_id AND NOT EXISTS ("
    "SELECT 1 FROM retained_cover_removals ended WHERE ended.plan_id=other.plan_id))"
)


def schedule_retained_cover_removal(
    connection: sqlite3.Connection, plan_id: str, changed_at: int
) -> None:
    """Oblige removal of a bound original whose plan ended unverified.

    Runs inside the caller's terminal transition, so a plan never ends without
    its obligation. A plan with no binding retained nothing and gets none.
    """
    connection.execute(
        "INSERT INTO retained_cover_removals(plan_id,reason,state,attempt,updated_at) "
        "SELECT plan_id,'unverified','pending',0,? FROM retained_cover_bindings "
        "WHERE plan_id=? ON CONFLICT(plan_id) DO NOTHING",
        (changed_at, plan_id),
    )


def release_unlisted_retained_covers(
    connection: sqlite3.Connection, plan_id: str, changed_at: int
) -> None:
    """List the newly verified switch and release the ones it pushed off.

    Runs inside the transaction that verifies ``plan_id``. The switch takes the
    next listing sequence, so the list keeps the order of verification even
    when switches verify in the same second; verified switches past the list
    bound are released through the same retryable obligation as an unverified
    end. A plan with no binding retained nothing and is not listed.
    """
    connection.execute(
        "INSERT INTO retained_cover_listings(plan_id,sequence) "
        "SELECT plan_id,(SELECT coalesce(max(sequence),0)+1 FROM "
        "retained_cover_listings) FROM retained_cover_bindings WHERE plan_id=? "
        "AND NOT EXISTS (SELECT 1 FROM retained_cover_listings WHERE plan_id=?)",
        (plan_id, plan_id),
    )
    # Newest first, a switch stays listed while it is among the newest
    # `MAXIMUM_LISTED_SWITCHES` and the originals up to it fit in
    # `MAXIMUM_LISTED_BYTES`; the newest always stays, as one original is at
    # most 8 MiB. An original two switches share counts once per switch, so
    # the budget errs toward releasing sooner.
    connection.execute(
        "INSERT INTO retained_cover_removals(plan_id,reason,state,attempt,updated_at) "
        "SELECT plan_id,'released','pending',0,? FROM (SELECT listing.plan_id,"
        "row_number() OVER newest AS position,"
        "sum(binding.byte_count) OVER newest AS running "
        "FROM retained_cover_listings listing "
        "JOIN retained_cover_bindings binding USING(plan_id) WHERE NOT EXISTS ("
        "SELECT 1 FROM retained_cover_removals removal "
        "WHERE removal.plan_id=listing.plan_id) "
        "WINDOW newest AS (ORDER BY listing.sequence DESC)) "
        "WHERE position>? OR running>?",
        (changed_at, MAXIMUM_LISTED_SWITCHES, MAXIMUM_LISTED_BYTES),
    )


def release_kept_retained_covers(
    connection: sqlite3.Connection,
    connection_name: str,
    library: str,
    work_id: str,
    changed_at: int,
) -> None:
    """Release a work's listed originals once the owner keeps its cover.

    Runs inside the transaction that records the owner's Keep, so keeping a
    decision frees its copy before the switch leaves the list (Amendment 5).
    Only listed switches are released: a listing exists only for a verified
    switch, and a pending plan's copy is never released here.
    """
    connection.execute(
        "INSERT INTO retained_cover_removals(plan_id,reason,state,attempt,updated_at) "
        "SELECT listing.plan_id,'released','pending',0,? "
        "FROM retained_cover_listings listing "
        "JOIN retained_cover_bindings binding ON binding.plan_id=listing.plan_id "
        "WHERE binding.connection_name=? AND binding.library_name=? "
        "AND binding.work_id=? AND NOT EXISTS (SELECT 1 FROM retained_cover_removals "
        "removal WHERE removal.plan_id=listing.plan_id)",
        (changed_at, connection_name, library, work_id),
    )


def release_put_back_retained_cover(
    connection: sqlite3.Connection, decision_id: str, changed_at: int
) -> None:
    """Release the original an owner's Put back has just written back.

    Runs inside the transaction that verifies the Put back's write. The owner's
    cover-selection authority names the switch it undid, so only that
    switch's copy is released, through the same retryable obligation. A Put
    back that ends any other way keeps the copy (#1363, D5).
    """
    connection.execute(
        "INSERT INTO retained_cover_removals(plan_id,reason,state,attempt,updated_at) "
        "SELECT listing.plan_id,'released','pending',0,? "
        "FROM owner_cover_selections selection "
        "JOIN retained_cover_listings listing "
        "ON listing.plan_id=json_extract(selection.document,'$.retained_plan_id') "
        "WHERE selection.decision_id=? "
        "AND json_extract(selection.document,'$.candidate_kind')='retained' "
        "ON CONFLICT(plan_id) DO NOTHING",
        (changed_at, decision_id),
    )


def live_retained_cover(
    connection: sqlite3.Connection, connection_name: str, library: str, work_id: str
) -> tuple[str, str, str] | None:
    """The newest original kept for a work: its digest, plan and decision.

    Only a verified plan's copy with no removal counts, so a write that is
    pending, or ended without landing, offers nothing to put back. The
    newest is the highest listing sequence, as the release rule orders it,
    so switches verified in the same second or after a clock step keep
    their order. Report assembly, the consideration and the owner's Put back
    all read this one statement, so they agree on what is live.
    """
    row = connection.execute(
        "SELECT binding.original_digest,binding.plan_id,binding.decision_id "
        "FROM retained_cover_bindings binding JOIN field_effects effect "
        "USING(plan_id) JOIN retained_cover_listings listing USING(plan_id) "
        "WHERE binding.connection_name=? "
        "AND binding.library_name=? AND binding.work_id=? "
        "AND effect.state='verified' AND NOT EXISTS (SELECT 1 FROM "
        "retained_cover_removals removal WHERE removal.plan_id=binding.plan_id) "
        "ORDER BY listing.sequence DESC LIMIT 1",
        (connection_name, library, work_id),
    ).fetchone()
    return None if row is None else (str(row[0]), str(row[1]), str(row[2]))


# A binding with no removal can still be put back, or belongs to a write
# still in progress: a restore point's list names only these.
_IN_USE_SQL = (
    "SELECT binding.original_digest FROM retained_cover_bindings binding "
    "WHERE NOT EXISTS (SELECT 1 FROM retained_cover_removals removal "
    "WHERE removal.plan_id=binding.plan_id) GROUP BY binding.original_digest"
)
# What takes room: those, and a removal that ran out of attempts, which holds
# its file until its daily retry succeeds. A list never names that one, so
# the retry can reach it while a restore point is held.
_BINDING_IN_USE_SQL = (
    "NOT EXISTS (SELECT 1 FROM retained_cover_removals removal "
    "WHERE removal.plan_id=binding.plan_id "
    "AND NOT (removal.state='pending' AND removal.attempt>=3))"
)
# Each digest not yet removed, once, with its size and whether it is in use:
# what the folder holds as far as the database knows.
_STORED_SQL = (
    "SELECT max(binding.byte_count) AS byte_count,"
    "max(CASE WHEN " + _BINDING_IN_USE_SQL + " THEN 1 ELSE 0 END) AS in_use "
    "FROM retained_cover_bindings binding WHERE NOT EXISTS (SELECT 1 FROM "
    "retained_cover_removals removal WHERE removal.plan_id=binding.plan_id "
    "AND removal.state='completed') GROUP BY binding.original_digest"
)


def retained_covers_in_use(connection: sqlite3.Connection) -> frozenset[str]:
    """The digests of originals the database can still put back, or that a
    write in progress needs.

    A restore point's list names only these, so a copy never holds an
    original it has already released, whose removal it holds too (#1418). A database that cannot answer
    raises `OSError`, which leaves the copy without a list, keeping every
    file.
    """
    try:
        return frozenset(
            str(row[0]) for row in connection.execute(_IN_USE_SQL).fetchall()
        )
    except sqlite3.Error as error:
        raise OSError("retained covers unreadable") from error


def retained_cover_store_has_room(connection: sqlite3.Connection) -> bool:
    """Whether one more original of the largest size would fit the store's bound.

    Counts each digest still in use once, as the store keeps it once: one
    that can be put back, one a write in progress needs, and one whose
    removal ran out of attempts. A released original waiting only for its
    removal, including one a kept restore point's list names, does not
    count: it leaves within seconds, or when the restore point does (#1418).
    Every digest not yet removed must also fit the folder's own guard, so a
    restore point holding more than one list, or one with no readable list,
    turns switches into suggestions rather than writes the guard refuses. A
    switch is admitted only while it fits, so the write-time retention check
    stays a race guard rather than a routine stop (#1363 Q7).
    """
    entries, total, in_use, in_use_total = connection.execute(
        "SELECT count(*),coalesce(sum(byte_count),0),coalesce(sum(in_use),0),"
        "coalesce(sum(in_use*byte_count),0) FROM (" + _STORED_SQL + ")"
    ).fetchone()
    return (
        int(in_use) < MAXIMUM_RETAINED_ENTRIES
        and int(in_use_total) <= MAXIMUM_RETAINED_BYTES - MAXIMUM_ORIGINAL_BYTES
        and int(entries) < MAXIMUM_STORED_ENTRIES
        and int(total) <= MAXIMUM_STORED_BYTES - MAXIMUM_ORIGINAL_BYTES
    )


class SQLiteRetainedCoverRepository(ConnectionScoped):
    """Record bindings and run the removal obligation for retained originals."""

    # What the restore point keeps, reused while its folder is unchanged.
    _kept: KeptFiles | None = None

    @local_operation
    def record_retained_cover(
        self, plan_id: str, original_digest: str, byte_count: int, retained_at: int
    ) -> None:
        if (
            type(original_digest) is not str
            or _DIGEST.fullmatch(original_digest) is None
            or type(byte_count) is not int
            or not 1 <= byte_count <= 8 * 1024 * 1024
            or type(retained_at) is not int
            or retained_at < 0
        ):
            raise FieldEffectError("retained_cover")
        transaction = self._transaction("record_retained_cover")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT document FROM field_effects WHERE plan_id=?", (plan_id,)
            ).fetchone()
            if row is None:
                raise FieldEffectError("not_found")
            operation = FieldEffectOperation.from_json(row[0])
            plan = operation.plan
            if (
                plan.destination != "cover"
                or plan.authority.origin != "automatic_policy"
                or operation.state not in {"planned", "retryable"}
                or plan.pre_value != "cover_" + original_digest
            ):
                raise FieldEffectError("retained_cover")
            existing = self._connection.execute(
                "SELECT original_digest,byte_count FROM retained_cover_bindings "
                "WHERE plan_id=?",
                (plan_id,),
            ).fetchone()
            if existing is not None:
                # A retried or revived plan is the same plan with the same
                # pre-value, so its binding is already the one it needs.
                if tuple(existing) != (original_digest, byte_count):
                    raise FieldEffectError("retained_cover")
            else:
                self._connection.execute(
                    "INSERT INTO retained_cover_bindings(plan_id,decision_id,"
                    "connection_name,library_name,work_id,original_digest,"
                    "byte_count,retained_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        plan_id,
                        plan.authority.decision_id,
                        plan.connection,
                        plan.library,
                        plan.work_id,
                        original_digest,
                        byte_count,
                        retained_at,
                    ),
                )
            transaction.commit()
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def pending_retained_cover_removals(
        self, limit: int, now: int
    ) -> tuple[tuple[str, str, bool], ...]:
        """Each pending removal's plan, digest and whether another binding
        shares it, but for the originals a kept restore point's list names,
        and none while a held copy has no readable list, so the copy and the
        retained originals stay a pair (ADR-0108, #2187). One that ran out of
        attempts is due again `STUCK_REMOVAL_RETRY_SECONDS` after its last
        failure (#1418)."""
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or type(now) is not int
            or now < 0
        ):
            raise FieldEffectError("invalid_limit")
        kept = self._kept = database_kept_files(
            self._connection, self._binding, self._kept
        )
        listed: list[str] = []
        if kept is not None:
            if kept.names is None:
                return ()
            listed = sorted(kept.names[1])
        return tuple(
            (str(plan_id), str(digest), bool(shared))
            for plan_id, digest, shared in self._connection.execute(
                "SELECT removal.plan_id,binding.original_digest," + _SHARED_SQL + " "
                "FROM retained_cover_removals removal "
                "JOIN retained_cover_bindings binding USING(plan_id) "
                "WHERE removal.state='pending' AND (removal.attempt<3 "
                "OR removal.updated_at<=?) "
                "AND binding.original_digest NOT IN (SELECT value FROM json_each(?)) "
                "ORDER BY removal.updated_at,removal.plan_id LIMIT ?",
                (now - STUCK_REMOVAL_RETRY_SECONDS, json.dumps(listed), limit),
            ).fetchall()
        )

    @local_operation
    def complete_retained_cover_removal(self, plan_id: str, changed_at: int) -> None:
        self._finish_removal(plan_id, changed_at, "completed")

    @local_operation
    def fail_retained_cover_removal(self, plan_id: str, changed_at: int) -> None:
        self._finish_removal(plan_id, changed_at, "pending")

    @local_operation
    def retained_cover_original(
        self, connection: str, library: str, work_id: str
    ) -> tuple[str, str, str] | None:
        return live_retained_cover(self._connection, connection, library, work_id)

    def _finish_removal(self, plan_id: str, changed_at: int, state: str) -> None:
        if type(changed_at) is not int or changed_at < 0:
            raise FieldEffectError("retained_cover")
        transaction = self._transaction("finish_retained_cover_removal")
        try:
            transaction.begin()
            cursor = self._connection.execute(
                "UPDATE retained_cover_removals SET state=?,attempt=min(attempt+1,3),"
                "updated_at=max(updated_at,?) WHERE plan_id=? AND state='pending'",
                (state, changed_at, plan_id),
            )
            if cursor.rowcount != 1:
                raise FieldEffectError("retained_cover")
            transaction.commit()
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise


__all__ = [
    "MAXIMUM_LISTED_BYTES",
    "MAXIMUM_LISTED_SWITCHES",
    "STUCK_REMOVAL_RETRY_SECONDS",
    "live_retained_cover",
    "SQLiteRetainedCoverRepository",
    "release_put_back_retained_cover",
    "release_unlisted_retained_covers",
    "retained_cover_store_has_room",
    "retained_covers_in_use",
    "schedule_retained_cover_removal",
]
