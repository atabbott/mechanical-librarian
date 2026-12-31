"""The field-effect aggregate: the writes and the aggregate's own reads.

Owns `field_effects` and every table that hangs off one plan -- the actions
queue, the authorities, the consents, the capability suspensions, the
no-change records, the cleanups, the append-only events, and the singleton
`field_effect_control` pause. Thirty-eight methods move verbatim,
every `except` block and message intact.

The cross-aggregate query and projection side -- the activity page and the
pending-decision readers, which join the review, decision, cover, policy and
report aggregates -- is not here. It owns no table and reads six aggregates, so
it belongs with the composition root or a projection module of its own.

Four seams cross the boundary, and every one is injected as a lambda resolved
through the composing repository at call time rather than as a bound method
captured at construction. That is load-bearing rather than stylistic: three of
the four are substituted by the field-effect and review-pipeline tests, on the
instance or on the class, to force a failure or drift a value, and a captured
bound method would bypass the substitution and leave those tests passing while
testing nothing.

- `_record_field_effect_event` writes `field_effect_events`, so the statement
  now lives here as `_append_field_effect_event`. The six callers in this
  module, and `claim_field_effect` in `field_effect_activity.py`, still resolve
  it through the injected `_record_field_effect_event` -- deliberately bouncing
  out to the composing repository's delegating stub and back in, because
  `test_guarded_faults_are_classified_by_cause` patches that name on the
  repository *class* and drives it through `service.apply`. Calling the method
  below directly would find this class instead and the forced disk failure
  would never happen. The two names are distinct for the same reason: binding
  the injected callable under the method's own name would shadow it and make
  the delegating stub recurse.
- `field_effect_consent_envelope_identity` binds consent to the exact current
  automatic policy semantics and reads the policy aggregate to do it.
  `test_semantic_consent_drift_wins_the_atomic_claim_race` patches it on the
  class.
- `field_effect_authority_source` resolves a persisted decision against its
  current case lineage across four aggregates.
- `_retire_stale_cover_consideration` belongs to the cover-consideration
  aggregate, which owns that write.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import cast

from mechanical_librarian.adapters.persistence.binding import (
    _FULL_CHECK_SECONDS,
    _elapsed,
    _LinuxDatabaseBinding,
)
from mechanical_librarian.adapters.persistence.consent_libraries import (
    ConsentLibraryIds,
    bind_consent_library,
    bind_consent_library_unknown,
    consent_library_changed,
)
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    FIELD_EFFECT_CONSENT_STATE_SCHEMA,
    _consent_state,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    BUNDLE_ANSWERED_SQL,
    case_record_sql,
    complete_resume,
    owner_row_counts_sql,
    request_resume,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    has_open_resume_for_scan as _has_open_resume_for_scan,
)
from mechanical_librarian.adapters.persistence.retained_covers import (
    release_put_back_retained_cover,
    release_unlisted_retained_covers,
    schedule_retained_cover_removal,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    make_failed_preparation_work_due,
    mark_preparation_work_fresh,
    requeue_case_projection,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _ATTENTION_FACT_CURRENT_SQL,
    _ATTENTION_FACTS_JOIN_SQL,
    _CURRENT_REVIEW_FROM_SQL,
    _PLAN_AUTHORS_SQL,
    _PLAN_TITLE_SQL,
    _REPORT_AUTHORS_SQL,
    _REPORT_KEPT_SQL,
    _REPORT_TITLE_SQL,
    _RETRIED_STALE_SQL,
    _RETRY_ROOM_SQL,
    _RETRY_ROUNDS_SQL,
    _RETURNED_CHANGE_SQL,
    _STOPPED_WRITE_CURRENT_SQL,
    _active_generation_automatic_sql,
)
from mechanical_librarian.adapters.persistence.schema import (
    _FIELD_EFFECT_COMPANION_DECISION_SQL,
    _FIELD_EFFECT_DEFERRED_SQL,
    _FIELD_EFFECT_READY_STATES_SQL,
    _LINK_UNREAD_EFFECT_SQL,
    _READING_REPLACED_EFFECT_SQL,
    _STOPPED_WRITE_WAITING_SQL,
    _resume_offer_sql,
)
from mechanical_librarian.adapters.persistence.transactions import (
    ConnectionScoped,
    database_revision,
    local_operation,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.automatic_decision import (
    AutomaticDecision,
    AutomaticDecisionError,
)
from mechanical_librarian.domain.cover_automatic_decision import CoverAutomaticDecision
from mechanical_librarian.domain.description_advice import AuthoredDescriptionDecision
from mechanical_librarian.domain.field_effect import (
    CLEANUP_RETRY_SECONDS,
    FIELD_EFFECT_EVENT_SCHEMA,
    FIELD_EFFECT_FAILURES,
    FIELD_EFFECT_HISTORY_LIMIT,
    FIELD_EFFECT_RETRY_ROUNDS,
    FIELD_HOLD_LAST_STEP,
    EffectConsent,
    FieldEffectError,
    FieldEffectNoChange,
    FieldEffectOperation,
    field_hold_seconds,
    project_decision_value,
)
from mechanical_librarian.domain.field_effect import (
    canonical_json as canonical_effect_json,
)
from mechanical_librarian.domain.field_value_comparison import value_already_written
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import TargetDestination

# The plans a lost connection left waiting on one work's review case. The
# target index finds the work's effects; the case and the failure only filter
# them (#1599). A same-policy reactivation adds `_AUTOMATIC_DECISION_SQL`.
# A decision a later answer for its field has replaced, as the pending read
# leaves it out (#2663, #2664): a field automatic decision under an owner row that
# still keeps Automatic off the field, or under the record's answer for it
# (ADR-0085, ADR-0108); an owner decision the record no longer names, because
# a later answer took its place. Bound by the decision twice.
_REPLACED_DECISION_SQL = (
    "SELECT 1 FROM automatic_decisions automatic WHERE automatic.decision_id=? "
    "AND (EXISTS (SELECT 1 FROM human_decisions human WHERE "
    "human.review_case_id=automatic.review_case_id AND "
    "human.destination=automatic.destination AND "
    + owner_row_counts_sql("human")
    + ") OR EXISTS ("
    + case_record_sql("automatic.review_case_id", "automatic.destination")
    + ")) UNION ALL SELECT 1 FROM human_decisions human WHERE human.decision_id=? "
    "AND NOT EXISTS (SELECT 1 FROM owner_field_answers record WHERE "
    "record.source='human' AND record.answer_id=human.decision_id)"
)
_RETIRED_CASE_WAITING_SQL = (
    "SELECT document,state FROM field_effects WHERE connection_name=? "
    "AND library_name=? AND work_id=? AND state='stale' "
    "AND json_extract(document,'$.failure')='connection' "
    "AND json_extract(document,'$.plan.authority.review_case_id')=?"
)
_AUTOMATIC_DECISION_SQL = (
    " AND decision_id IN (SELECT decision_id FROM automatic_decisions)"
)
# The cases other than a work's current one that a lost connection left plans
# waiting on. Preparation names the case it left the work on, or none; the
# target index finds the work's effects and the rest only filters (#1658).
_DISPLACED_CASES_SQL = (
    "SELECT DISTINCT json_extract(document,'$.plan.authority.review_case_id') "
    "FROM field_effects WHERE connection_name=? AND library_name=? "
    "AND work_id=? AND state='stale' "
    "AND json_extract(document,'$.failure')='connection' "
    "AND json_extract(document,'$.plan.authority.review_case_id') IS NOT ?"
)


# The owner answers of a field a Resume request covers: its owner decisions
# and authored descriptions at or below the request's `over_ordinal`, pins
# and unpins aside; bound by the key and the ordinal twice.
_COVERED_OWNER_ANSWERS_SQL = (
    "SELECT decision_id FROM human_decisions WHERE connection_name=? "
    "AND library_name=? AND item_id=? AND destination=? AND ordinal<=? "
    "AND outcome NOT IN ('pin','unpin') UNION ALL SELECT decision_id FROM "
    "owner_authored_descriptions WHERE connection_name=? AND library_name=? "
    "AND item_id=? AND ?='description' AND ordinal<=?"
)


# A read-back waiting for its lost connection (#2200): a reconciling plan
# whose targeted read was claimed and left so, which only a read-back whose
# decision was withdrawn does, while its connection is recorded lost. No
# pass claims or recovers it again until the connection's observation clears
# the loss, so a read that cannot succeed is not repeated on every pass and
# restart recovery is not read as stuck. A claim a crash left behind waits
# the same way and is read once the connection is observed.
def readback_waiting_sql(alias: str) -> str:
    """`_READBACK_WAITING_SQL` over the `field_effects` row named `alias`."""
    return (
        f"({alias}.state='reconciling' AND EXISTS (SELECT 1 FROM "
        "field_effect_actions waiting WHERE "
        f"waiting.plan_id={alias}.plan_id AND waiting.kind='targeted_read' "
        "AND waiting.state='claimed') AND EXISTS (SELECT 1 FROM "
        "field_effect_suspensions lost WHERE lost.scope='connection' "
        f"AND lost.connection_name={alias}.connection_name "
        "AND lost.destination='' AND lost.reason='connection_unavailable'))"
    )


_READBACK_WAITING_SQL = readback_waiting_sql("plan")
# A write kept for its read-back whose decision was withdrawn, as every
# decision is when an upgrade regenerates (ADR-0108, #2200), on one field of
# one work: its title plan carries a paired subtitle. Bound by connection,
# library, work and the destination twice.
_READBACK_PENDING_SQL = (
    "SELECT EXISTS (SELECT 1 FROM field_effects plan WHERE "
    "plan.connection_name=? AND plan.library_name=? AND plan.work_id=? "
    "AND plan.state='reconciling' AND (plan.destination=? OR (?='subtitle' "
    "AND json_extract(plan.document,'$.plan.subtitle_companion') IS NOT NULL)) "
    "AND NOT EXISTS (SELECT 1 FROM field_effect_authorities authority "
    "WHERE authority.decision_id=plan.decision_id AND authority.current=1))"
)


def _unserved_readback_sql(
    served: frozenset[tuple[str, str]] | None,
) -> tuple[str, tuple[str, ...]]:
    """`plan` is a write kept for its read-back, its decision withdrawn, in a
    library outside `served`, which no worker there can read (#2200).

    Applied before a page's limit, so such writes never hide the plans
    behind them. `None` serves every library.
    """
    if served is None:
        return "0", ()
    pairs = sorted(served)
    outside = (
        " AND (plan.connection_name,plan.library_name) NOT IN (VALUES "
        + ",".join("(?,?)" for _ in pairs)
        + ")"
        if pairs
        else ""
    )
    return (
        "(plan.state='reconciling' AND NOT EXISTS (SELECT 1 FROM "
        "field_effect_authorities authority WHERE "
        "authority.decision_id=plan.decision_id AND authority.current=1)"
        + outside
        + ")",
        tuple(value for pair in pairs for value in pair),
    )


class SQLiteFieldEffectRepository(ConnectionScoped):
    """Plan, claim, transition, suspend and retire one library's field effects."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        binding: _LinuxDatabaseBinding | None = None,
        *,
        record_field_effect_event: Callable[[FieldEffectOperation, str, int], None],
        field_effect_consent_envelope_identity: Callable[[str], str],
        field_effect_authority_source: Callable[
            [
                HumanDecision
                | AutomaticDecision
                | CoverAutomaticDecision
                | AuthoredDescriptionDecision
            ],
            dict[str, object],
        ],
        retire_stale_cover_consideration: Callable[
            [FieldEffectOperation, str, int], None
        ],
        current_cover_authority: Callable[[], tuple[str | None, str | None]],
        resume_automatic_cover: Callable[[str, str, str, int], None] = (
            lambda _connection, _library, _item, _at: None
        ),
        consent_library_ids: Callable[[], ConsentLibraryIds | None] = lambda: None,
        keep_authority_source: Callable[
            [
                AutomaticDecision | AuthoredDescriptionDecision,
                dict[str, object],
                tuple[int, int] | None,
            ],
            None,
        ] = lambda _decision, _source, _revision: None,
    ) -> None:
        super().__init__(connection, binding)
        # A revival pass that found nothing to try: the database revision it
        # read, and the last second at which nothing can be due (#2854).
        self._no_retry_due: tuple[tuple[int, int], float, float] | None = None
        self._consent_library_ids = consent_library_ids
        self._keep_authority_source = keep_authority_source
        self._record_field_effect_event = record_field_effect_event
        self.field_effect_consent_envelope_identity = (
            field_effect_consent_envelope_identity
        )
        self.field_effect_authority_source = field_effect_authority_source
        self._retire_stale_cover_consideration = retire_stale_cover_consideration
        self._current_cover_authority = current_cover_authority
        self._resume_automatic_cover = resume_automatic_cover

    @local_operation
    def record_current_field_effect_no_change(
        self,
        decision: AutomaticDecision | AuthoredDescriptionDecision,
        occurred_at: int,
    ) -> bool:
        """Atomically persist an equal automatic candidate without write authority."""
        if (
            type(decision) not in (AutomaticDecision, AuthoredDescriptionDecision)
            or type(occurred_at) is not int
            or occurred_at < 0
        ):
            raise FieldEffectError("authority_binding")
        transaction = self._transaction("record_current_field_effect_no_change")
        try:
            transaction.begin()
            source = self.field_effect_authority_source(decision)
            desired = (
                source["pre_value"]
                if decision.outcome == "keep_current"
                else project_decision_value(
                    decision.destination, source["decision_value"]
                )
            )
            explicit_absence_preservation = (
                type(decision) is AutomaticDecision
                and decision.destination == "explicit"
                and decision.policy_category == "explicit"
                and decision.policy_option
                == "adult_product:audiobook_explicit_preserve"
                and decision.outcome == "keep_current"
                and source["pre_value"] is None
                and source["decision_value"] is None
            )
            if not explicit_absence_preservation and not value_already_written(
                TargetDestination(decision.destination), source["pre_value"], desired
            ):
                # Read while this transaction still holds every other writer
                # out, so a commit after it always shows (#2829). A savepoint
                # keeps nothing: what encloses it may still roll back.
                revision = database_revision(self._connection)
                transaction.commit(
                    after_commit=lambda: self._keep_authority_source(
                        decision, source, revision
                    )
                )
                return False
            record = FieldEffectNoChange.create(
                decision_id=decision.decision_id,
                review_case_id=decision.review_case_id,
                # field_effect_authority_source builds exactly the
                # _AuthorityFields shape: these four keys are always str.
                report_id=decision.report_id,
                connection=cast(str, source["connection"]),
                library=cast(str, source["library"]),
                work_id=cast(str, source["work_id"]),
                destination=decision.destination,
                target_fingerprint=decision.target_fingerprint,
                target_version=cast(str, source["target_version"]),
                occurred_at=occurred_at,
                origin=decision.origin
                if type(decision) is AuthoredDescriptionDecision
                else "automatic_policy",
            )
            inserted = self._connection.execute(
                # The owner's row keeps its authors too, Automatic's the
                # value it kept (ADR-0108).
                "INSERT OR IGNORE INTO field_effect_no_changes(decision_id,review_case_id,report_id,connection_name,library_name,work_id,destination,target_fingerprint,target_version,origin,occurred_at,event_id,display_title,display_authors,kept_value_document) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,"
                + _REPORT_TITLE_SQL
                + ",CASE WHEN ?='human' THEN "
                + _REPORT_AUTHORS_SQL
                + " END,"
                + _REPORT_KEPT_SQL
                + ")",
                (
                    record.decision_id,
                    record.review_case_id,
                    record.report_id,
                    record.connection,
                    record.library,
                    record.work_id,
                    record.destination,
                    record.target_fingerprint,
                    record.target_version,
                    record.origin,
                    record.occurred_at,
                    record.event_id,
                    record.report_id,
                    record.origin,
                    record.report_id,
                    record.origin,
                    record.destination,
                    record.report_id,
                ),
            ).rowcount
            if not inserted:
                row = self._connection.execute(
                    "SELECT review_case_id,report_id,connection_name,library_name,work_id,destination,target_fingerprint,target_version,origin,occurred_at,event_id FROM field_effect_no_changes WHERE decision_id=?",
                    (record.decision_id,),
                ).fetchone()
                if row is None:
                    raise FieldEffectError("persistence")
                existing = FieldEffectNoChange.create(
                    decision_id=record.decision_id,
                    review_case_id=row[0],
                    report_id=row[1],
                    connection=row[2],
                    library=row[3],
                    work_id=row[4],
                    destination=row[5],
                    target_fingerprint=row[6],
                    target_version=row[7],
                    occurred_at=row[9],
                    origin=row[8],
                )
                if (
                    row[8] != existing.origin
                    or row[10] != existing.event_id
                    or (
                        existing.decision_id,
                        existing.review_case_id,
                        existing.report_id,
                        existing.connection,
                        existing.library,
                        existing.work_id,
                        existing.destination,
                        existing.target_fingerprint,
                        existing.target_version,
                        existing.origin,
                        existing.event_id,
                    )
                    != (
                        record.decision_id,
                        record.review_case_id,
                        record.report_id,
                        record.connection,
                        record.library,
                        record.work_id,
                        record.destination,
                        record.target_fingerprint,
                        record.target_version,
                        record.origin,
                        record.event_id,
                    )
                ):
                    raise FieldEffectError("persistence")
            transaction.commit()
            return True
        except (sqlite3.Error, FieldEffectError, TypeError, ValueError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            if isinstance(error, sqlite3.Error):
                raise FieldEffectError("persistence") from error
            raise FieldEffectError("authority_binding") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def grant_field_effect_consents(
        self,
        connection: str,
        libraries: tuple[str, ...],
        destinations: tuple[str, ...],
        granted_at: int,
    ) -> tuple[EffectConsent, ...]:
        """Grant one explicit library-scoped envelope as field-local consents."""
        if (
            type(connection) is not str
            or not connection
            or type(libraries) is not tuple
            or not libraries
            or type(destinations) is not tuple
            or not destinations
            or any(type(value) is not str or not value for value in libraries)
            or len(set(libraries)) != len(libraries)
            or len(set(destinations)) != len(destinations)
            or type(granted_at) is not int
            or granted_at < 0
        ):
            raise FieldEffectError("invalid_consent")
        granted: list[EffectConsent] = []
        transaction = self._transaction("grant_field_effect_consents")
        try:
            transaction.begin()
            for library in libraries:
                envelope_identity = self.field_effect_consent_envelope_identity(library)
                changed = self._consent_library_changed(connection, library)
                for destination in destinations:
                    row = self._connection.execute(
                        "SELECT document FROM field_effect_consents WHERE current=1 "
                        "AND json_extract(document,'$.consent.connection')=? "
                        "AND json_extract(document,'$.consent.library')=? "
                        "AND json_extract(document,'$.consent.destination')=? "
                        "ORDER BY updated_at DESC,consent_id LIMIT 1",
                        (connection, library, destination),
                    ).fetchone()
                    if row is not None:
                        raw = json.loads(row[0])
                        consent = EffectConsent.from_data(raw["consent"])
                        if raw.get("current") is not True:
                            raise FieldEffectError("invalid_consent")
                        if (
                            consent.envelope_identity == envelope_identity
                            and not changed
                        ):
                            granted.append(consent)
                            continue
                        revoked = canonical_effect_json(
                            {
                                "basis": raw["basis"],
                                "consent": consent.to_data(),
                                "current": False,
                                "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                                "updated_at": granted_at,
                            }
                        )
                        self._connection.execute(
                            "UPDATE field_effect_consents SET current=0,updated_at=?,document=? "
                            "WHERE consent_id=? AND current=1",
                            (granted_at, revoked, consent.consent_id),
                        )
                        self._supersede_waiting_consent_plans(
                            connection, library, consent.consent_id, granted_at
                        )
                    consent = EffectConsent.create(
                        connection=connection,
                        library=library,
                        destination=destination,
                        envelope_identity=envelope_identity,
                        granted_at=granted_at,
                    )
                    document = canonical_effect_json(
                        {
                            "basis": {"kind": "owner_grant"},
                            "consent": consent.to_data(),
                            "current": True,
                            "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                            "updated_at": granted_at,
                        }
                    )
                    self._connection.execute(
                        "INSERT INTO field_effect_consents(consent_id,current,updated_at,document) "
                        "VALUES(?,1,?,?)",
                        (consent.consent_id, granted_at, document),
                    )
                    granted.append(consent)
                bind_consent_library(
                    self._connection,
                    self._consent_library_ids(),
                    connection,
                    library,
                    granted_at,
                    granted=True,
                )
            transaction.commit()
            return tuple(granted)
        except (
            json.JSONDecodeError,
            KeyError,
            sqlite3.Error,
            MetadataReportError,
            FieldEffectError,
            TypeError,
            ValueError,
        ) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def grant_field_effect_consent_matrix(
        self,
        connection: str,
        grants: tuple[tuple[str, tuple[str, ...]], ...],
        granted_at: int,
    ) -> tuple[EffectConsent, ...]:
        """Atomically persist only the capability-proven library destinations."""
        if (
            type(grants) is not tuple
            or not grants
            or any(
                type(library) is not str
                or not library
                or type(destinations) is not tuple
                or not destinations
                or any(
                    type(destination) is not str or not destination
                    for destination in destinations
                )
                or len(set(destinations)) != len(destinations)
                for library, destinations in grants
            )
            or len({library for library, _ in grants}) != len(grants)
        ):
            raise FieldEffectError("invalid_consent")
        granted: list[EffectConsent] = []
        transaction = self._transaction("grant_field_effect_consent_matrix")
        try:
            transaction.begin()
            for library, destinations in grants:
                envelope_identity = self.field_effect_consent_envelope_identity(library)
                changed = self._consent_library_changed(connection, library)
                eligible_destinations = set(destinations)
                current_rows = self._connection.execute(
                    "SELECT document FROM field_effect_consents WHERE current=1 "
                    "AND json_extract(document,'$.consent.connection')=? "
                    "AND json_extract(document,'$.consent.library')=?",
                    (connection, library),
                ).fetchall()
                for (document,) in current_rows:
                    raw = json.loads(document)
                    consent = EffectConsent.from_data(raw["consent"])
                    if raw.get("current") is not True:
                        raise FieldEffectError("invalid_consent")
                    if consent.destination in eligible_destinations:
                        continue
                    self._connection.execute(
                        "UPDATE field_effect_consents SET current=0,updated_at=?,document=? "
                        "WHERE consent_id=? AND current=1",
                        (
                            granted_at,
                            canonical_effect_json(
                                {
                                    "basis": raw["basis"],
                                    "consent": consent.to_data(),
                                    "current": False,
                                    "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                                    "updated_at": granted_at,
                                }
                            ),
                            consent.consent_id,
                        ),
                    )
                    self._supersede_waiting_consent_plans(
                        connection, library, consent.consent_id, granted_at
                    )
                for destination in destinations:
                    row = self._connection.execute(
                        "SELECT document FROM field_effect_consents WHERE current=1 "
                        "AND json_extract(document,'$.consent.connection')=? "
                        "AND json_extract(document,'$.consent.library')=? "
                        "AND json_extract(document,'$.consent.destination')=? "
                        "ORDER BY updated_at DESC,consent_id LIMIT 1",
                        (connection, library, destination),
                    ).fetchone()
                    if row is not None:
                        raw = json.loads(row[0])
                        consent = EffectConsent.from_data(raw["consent"])
                        if raw.get("current") is not True:
                            raise FieldEffectError("invalid_consent")
                        if (
                            consent.envelope_identity == envelope_identity
                            and not changed
                        ):
                            granted.append(consent)
                            continue
                        self._connection.execute(
                            "UPDATE field_effect_consents SET current=0,updated_at=?,document=? "
                            "WHERE consent_id=? AND current=1",
                            (
                                granted_at,
                                canonical_effect_json(
                                    {
                                        "basis": raw["basis"],
                                        "consent": consent.to_data(),
                                        "current": False,
                                        "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                                        "updated_at": granted_at,
                                    }
                                ),
                                consent.consent_id,
                            ),
                        )
                        self._supersede_waiting_consent_plans(
                            connection, library, consent.consent_id, granted_at
                        )
                    consent = EffectConsent.create(
                        connection=connection,
                        library=library,
                        destination=destination,
                        envelope_identity=envelope_identity,
                        granted_at=granted_at,
                    )
                    self._connection.execute(
                        "INSERT INTO field_effect_consents(consent_id,current,updated_at,document) "
                        "VALUES(?,1,?,?)",
                        (
                            consent.consent_id,
                            granted_at,
                            canonical_effect_json(
                                {
                                    "basis": {"kind": "owner_grant"},
                                    "consent": consent.to_data(),
                                    "current": True,
                                    "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                                    "updated_at": granted_at,
                                }
                            ),
                        ),
                    )
                    granted.append(consent)
                bind_consent_library(
                    self._connection,
                    self._consent_library_ids(),
                    connection,
                    library,
                    granted_at,
                    granted=True,
                )
            transaction.commit()
            return tuple(granted)
        except (
            json.JSONDecodeError,
            KeyError,
            sqlite3.Error,
            MetadataReportError,
            FieldEffectError,
            TypeError,
            ValueError,
        ) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def current_field_effect_consent(
        self,
        connection: str,
        library: str,
        destination: str,
    ) -> EffectConsent:
        try:
            row = self._connection.execute(
                "SELECT document FROM field_effect_consents WHERE current=1 "
                "AND json_extract(document,'$.consent.connection')=? "
                "AND json_extract(document,'$.consent.library')=? "
                "AND json_extract(document,'$.consent.destination')=? "
                "ORDER BY updated_at DESC,consent_id LIMIT 1",
                (connection, library, destination),
            ).fetchone()
            if row is None:
                raise FieldEffectError("consent")
            raw = json.loads(row[0])
            if raw.get("current") is not True:
                raise FieldEffectError("consent")
            consent = EffectConsent.from_data(raw["consent"])
            if consent.envelope_identity != self.field_effect_consent_envelope_identity(
                library
            ) or self._consent_library_changed(connection, library):
                raise FieldEffectError("consent")
            return consent
        except FieldEffectError:
            raise
        except (
            json.JSONDecodeError,
            KeyError,
            sqlite3.Error,
            TypeError,
            ValueError,
        ) as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def field_effect_consent_is_current(self, consent: EffectConsent) -> bool:
        try:
            return self._consent_is_current(consent)
        except sqlite3.Error as error:
            # Same shape as the authority currentness seam: `False` means the
            # consent was withdrawn and stales the plan under `consent`, so a
            # storage fault has to raise rather than answer for it.
            raise FieldEffectError("persistence") from error

    def _consent_is_current(self, consent: EffectConsent) -> bool:
        persisted = self._connection.execute(
            "SELECT current FROM field_effect_consents WHERE consent_id=?",
            (consent.consent_id,),
        ).fetchone() == (1,)
        if not persisted or self._consent_library_changed(
            consent.connection, consent.library
        ):
            return False
        try:
            return (
                consent.envelope_identity
                == self.field_effect_consent_envelope_identity(consent.library)
            )
        except (FieldEffectError, MetadataReportError):
            return False

    def _consent_library_changed(self, connection: str, library: str) -> bool:
        return consent_library_changed(
            self._connection, self._consent_library_ids(), connection, library
        )

    @local_operation
    def adopt_consent_libraries(self, adopted_at: int) -> None:
        """Bind each kept permission to the library it is running with.

        A permission an earlier build kept has no binding. At startup the
        Settings composed are the ones it ran under before the upgrade, so
        binding them now makes a later change to another library read as a
        lapse even where no write came first. One for a library those
        Settings do not name is bound to no library, since nothing records
        the one it was given for (#2418).
        """
        library_ids = self._consent_library_ids()
        if library_ids is None:
            return
        transaction = self._transaction("adopt_consent_libraries")
        try:
            transaction.begin()
            held = self._connection.execute(
                "SELECT DISTINCT json_extract(document,'$.consent.connection'),"
                "json_extract(document,'$.consent.library') "
                "FROM field_effect_consents WHERE current=1"
            ).fetchall()
            for connection, library in held:
                if (connection, library) in library_ids:
                    bind_consent_library(
                        self._connection,
                        library_ids,
                        connection,
                        library,
                        adopted_at,
                        granted=False,
                    )
                else:
                    bind_consent_library_unknown(
                        self._connection, connection, library, adopted_at
                    )
            transaction.commit()
        except sqlite3.Error as error:
            transaction.rollback()
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def revoke_library_field_effect_consents(
        self,
        connection: str,
        library: str,
        changed_at: int,
    ) -> int:
        """Atomically stop every new claim for one configured library."""
        if (
            type(connection) is not str
            or not connection
            or type(library) is not str
            or not library
            or type(changed_at) is not int
            or changed_at < 0
        ):
            raise FieldEffectError("invalid_consent")
        transaction = self._transaction("revoke_library_field_effect_consents")
        try:
            transaction.begin()
            rows = self._connection.execute(
                "SELECT consent_id,document FROM field_effect_consents WHERE current=1 "
                "AND json_extract(document,'$.consent.connection')=? "
                "AND json_extract(document,'$.consent.library')=?",
                (connection, library),
            ).fetchall()
            for consent_id, document in rows:
                raw = json.loads(document)
                consent = EffectConsent.from_data(raw["consent"])
                revoked = canonical_effect_json(
                    {
                        "basis": raw["basis"],
                        "consent": consent.to_data(),
                        "current": False,
                        "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                        "updated_at": changed_at,
                    }
                )
                self._connection.execute(
                    "UPDATE field_effect_consents SET current=0,updated_at=?,document=? "
                    "WHERE consent_id=? AND current=1",
                    (changed_at, revoked, consent_id),
                )
                self._supersede_waiting_consent_plans(
                    connection, library, consent_id, changed_at
                )
            transaction.commit()
            return len(rows)
        except (
            json.JSONDecodeError,
            KeyError,
            sqlite3.Error,
            FieldEffectError,
            TypeError,
            ValueError,
        ) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _carry_field_effect_consents_in_transaction(
        self,
        envelopes: tuple[tuple[str, str], ...],
        transition_id: str,
        activated_at: int,
    ) -> None:
        """Carry each library's current consent into the policy being activated.

        ``envelopes`` pairs every library the activation resolves with its
        incoming envelope. Only a consent current for the outgoing policy is
        carried, under the same connection, library, destination and action, so
        an unresolved library, a changed destination set or an earlier lapse
        stays lapsed. The caller's transaction owns the outcome (#1370).
        """
        for library, envelope_identity in envelopes:
            try:
                outgoing = self.field_effect_consent_envelope_identity(library)
            except MetadataReportError:
                # No outgoing resolution: nothing for this library is current.
                continue
            self._carry_library_consents(
                library,
                outgoing,
                envelope_identity,
                activated_at,
                {"kind": "policy_activation", "transition_id": transition_id},
            )

    def _carry_consents_across_upgrade_in_transaction(
        self,
        carries: tuple[tuple[str, str | None, str], ...],
        added: tuple[str, ...],
        derived_epoch: int,
        at: int,
    ) -> tuple[int, int]:
        """Carry each library's consent current under the earlier format's
        envelope to this build's, then grant each destination this build adds
        once per connection whose consent was carried, naming the lowest
        consent it carried as the one that held it (#2184).

        ``carries`` names each library with its envelope before the run, or
        None to carry every current consent of an unbound first generation,
        and this build's. A lapsed or revoked consent is not carried, and a
        library none was carried for gets nothing. The run's transaction owns
        the outcome; returns how many were carried and how many added.
        """
        carried_count = added_count = 0
        for library, outgoing, incoming in carries:
            carried = self._carry_library_consents(
                library,
                outgoing,
                incoming,
                at,
                {"derived_epoch": derived_epoch, "kind": "upgrade"},
            )
            carried_count += len(carried)
            held: dict[str, EffectConsent] = {}
            for prior in carried:
                if (
                    prior.connection not in held
                    or prior.consent_id < held[prior.connection].consent_id
                ):
                    held[prior.connection] = prior
            for connection, holder in sorted(held.items()):
                for destination in added:
                    consent = EffectConsent.create(
                        connection=connection,
                        library=library,
                        destination=destination,
                        envelope_identity=incoming,
                        granted_at=at,
                    )
                    self._insert_current_consent(
                        consent,
                        {
                            "derived_epoch": derived_epoch,
                            "held_by": holder.consent_id,
                            "kind": "upgrade_added",
                        },
                        at,
                    )
                    added_count += 1
        return carried_count, added_count

    def _carry_library_consents(
        self,
        library: str,
        outgoing: str | None,
        incoming: str,
        at: int,
        basis: dict[str, object],
    ) -> list[EffectConsent]:
        """Retire each consent of ``library`` current under ``outgoing``, or
        under any envelope but ``incoming`` when it is None, and grant it again under ``incoming`` at ``at``, same connection,
        destination and action, its basis ``basis`` naming the one it
        replaced. Returns the consents retired, in id order."""
        carried: list[EffectConsent] = []
        if outgoing == incoming:
            return carried
        for consent_id, document in self._connection.execute(
            "SELECT consent_id,document FROM field_effect_consents WHERE current=1 "
            "AND json_extract(document,'$.consent.library')=? ORDER BY consent_id",
            (library,),
        ).fetchall():
            raw = json.loads(document)
            if (
                not _consent_state(raw)
                or raw["current"] is not True
                or canonical_effect_json(raw) != document
            ):
                raise FieldEffectError("invalid_consent")
            prior = EffectConsent.from_data(raw["consent"])
            if prior.consent_id != consent_id or prior.library != library:
                raise FieldEffectError("invalid_consent")
            if prior.envelope_identity == incoming or outgoing not in (
                None,
                prior.envelope_identity,
            ):
                continue
            retired = self._connection.execute(
                "UPDATE field_effect_consents SET current=0,updated_at=?,document=? "
                "WHERE consent_id=? AND current=1",
                (
                    at,
                    canonical_effect_json({**raw, "current": False, "updated_at": at}),
                    consent_id,
                ),
            ).rowcount
            if retired != 1:
                raise FieldEffectError("invalid_consent")
            self._insert_current_consent(
                EffectConsent.create(
                    connection=prior.connection,
                    library=library,
                    destination=prior.destination,
                    envelope_identity=incoming,
                    granted_at=at,
                ),
                {**basis, "carried_from": consent_id},
                at,
            )
            carried.append(prior)
        return carried

    def _insert_current_consent(
        self, consent: EffectConsent, basis: dict[str, object], at: int
    ) -> None:
        self._connection.execute(
            "INSERT INTO field_effect_consents(consent_id,current,updated_at,document) "
            "VALUES(?,1,?,?)",
            (
                consent.consent_id,
                at,
                canonical_effect_json(
                    {
                        "basis": basis,
                        "consent": consent.to_data(),
                        "current": True,
                        "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                        "updated_at": at,
                    }
                ),
            ),
        )

    @local_operation
    def owner_field_resume_context(
        self,
        review_case_id: str,
        destination: str,
    ) -> tuple[str, str, str] | None:
        """The connection, library and answer of a field Resume may be asked
        of: the record holds an answer for the field of the current case's
        book, with no pin on it (ADR-0085, Amendment 2; ADR-0108)."""
        return self._resume_context(review_case_id, destination)

    def _resume_context(
        self, review_case_id: str, destination: str
    ) -> tuple[str, str, str] | None:
        row = self._connection.execute(
            "SELECT lineage.connection_name,lineage.library_name,record.answer_id "
            "FROM current_review_case_lineages lineage "
            "JOIN owner_field_answers record "
            "ON record.connection_name=lineage.connection_name "
            "AND record.library_name=lineage.library_name "
            "AND record.item_id=lineage.item_id "
            "WHERE lineage.review_case_id=? AND record.destination=? "
            "AND record.pin_fingerprint IS NULL",
            (review_case_id, destination),
        ).fetchone()
        return None if row is None else (row[0], row[1], row[2])

    @local_operation
    def request_owner_field_resume(
        self,
        review_case_id: str,
        destination: str,
        answer_token: str,
        scan_id: str,
        requested_at: int,
        changed_at: int,
    ) -> bool:
        """Ask Resume of the record's exact unpinned answer for the field of
        the current case's book, in one transaction (ADR-0108).

        The request covers every answer up to the counter now, closing an
        open one superseded. The scan Resume waits on is requeued where it
        ended with failures, and the current case's projection is requeued
        with no trigger, so it records Automatic's decision.
        """
        if (
            any(
                type(value) is not str or not value
                for value in (review_case_id, destination, answer_token, scan_id)
            )
            or type(requested_at) is not int
            or requested_at < 0
            or type(changed_at) is not int
            or changed_at < 0
        ):
            raise FieldEffectError("invalid_manual_hold")
        transaction = self._transaction("request_owner_field_resume")
        try:
            transaction.begin()
            # A pin, or an answer recorded after the caller read the field,
            # is refused here, in this write's own transaction (ADR-0085,
            # Amendment 2).
            context = self._resume_context(review_case_id, destination)
            if context is None or context[2] != answer_token:
                transaction.rollback()
                return False
            # The field must still offer Resume (C0 `resume_offer`): Automatic
            # on, and the field Automatic on the case (the description by its
            # advice setting, C2b-13). A cover offers it by its own mark, which
            # the page reads.
            if (
                destination != "cover"
                and not self._connection.execute(
                    "SELECT " + _resume_offer_sql(":case", ":destination"),
                    {"case": review_case_id, "destination": destination},
                ).fetchone()[0]
            ):
                transaction.rollback()
                return False
            scan = self._connection.execute(
                "SELECT scan.state FROM review_preparation_scans scan "
                "JOIN current_review_case_lineages lineage "
                "ON lineage.review_case_id=? "
                "AND lineage.connection_name=scan.connection_name "
                "AND lineage.library_name=scan.library_name "
                "WHERE scan.scan_id=?",
                (review_case_id, scan_id),
            ).fetchone()
            item = self._case_item(review_case_id)
            if scan is None or (
                request_resume(
                    self._connection,
                    item,
                    destination,
                    scan_id,
                    requested_at,
                )
                is None
            ):
                transaction.rollback()
                return False
            # The Resume follows its own book (ADR-0108, #2198): a failed
            # work waiting out its backoff is tried by the requested scan.
            make_failed_preparation_work_due(self._connection, *item)
            # A scan that already completed with the book still failed, as
            # when its discovery ran before this mark, runs again so the
            # Resume is tried or fails on it (#2198). Its time moves past the
            # close, as any reopen's does, so the finished cycle is history
            # even within the second the scan closed.
            if scan[0] == "completed_with_failures" or (
                scan[0] == "completed"
                and self._connection.execute(
                    "SELECT 1 FROM review_preparation_work WHERE connection_name=? "
                    "AND library_name=? AND item_id=? AND state='failed'",
                    item,
                ).fetchone()
                is not None
            ):
                requeued = self._connection.execute(
                    "UPDATE review_preparation_scans SET state='queued',discovery_failure=NULL,"
                    "requested_at=?,updated_at=MAX(?,?,updated_at+(updated_at<9223372036854775807)),"
                    "catalogue_generation=NULL,catalogue_fingerprint=NULL,total=0,"
                    "qualification_epoch=NULL,refresh_count=0,rescan_requested=0 WHERE scan_id=? "
                    "AND state=?",
                    (requested_at, requested_at, changed_at, scan_id, scan[0]),
                ).rowcount
                if requeued != 1:
                    transaction.rollback()
                    return False
            elif (
                scan[0] == "processing"
                and self._connection.execute(
                    "SELECT 1 FROM review_preparation_work WHERE connection_name=? "
                    "AND library_name=? AND item_id=? AND state='failed' "
                    "AND failed_retry_at=0",
                    item,
                ).fetchone()
                is not None
            ):
                # Discovery already carried the book's failure forward, so the
                # running scan rediscovers once it settles and tries the book
                # for this Resume (#2198).
                self._connection.execute(
                    "UPDATE review_preparation_scans SET rescan_requested=1 "
                    "WHERE scan_id=? AND state='processing'",
                    (scan_id,),
                )
            requeue_case_projection(self._connection, review_case_id, changed_at)
            transaction.commit()
            return True
        except (
            json.JSONDecodeError,
            KeyError,
            sqlite3.Error,
            TypeError,
            MetadataReportError,
        ) as error:
            transaction.rollback()
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _case_item(self, review_case_id: str) -> tuple[str, str, str]:
        """The book of a current case, as the record keys it."""
        row = self._connection.execute(
            "SELECT connection_name,library_name,item_id "
            "FROM current_review_case_lineages WHERE review_case_id=?",
            (review_case_id,),
        ).fetchone()
        if row is None:
            raise FieldEffectError("persistence")
        return (row[0], row[1], row[2])

    def has_open_resume_for_scan(self, scan_id: str) -> bool:
        return _has_open_resume_for_scan(self._connection, scan_id)

    @local_operation
    def complete_owner_field_resume(
        self,
        connection_name: str,
        library_name: str,
        item_id: str,
        destination: str,
        request_id: str,
        changed_at: int,
    ) -> bool:
        """Complete the field's open Resume once its scan succeeded, in one
        transaction (ADR-0108, "Completion").

        It waits, completing nothing, while the book's own work could not
        finish (#2198), or while a write of an owner answer the request
        covers is claimed, applying or reconciling. Otherwise it
        revokes those answers' authority, closing a planned or retryable
        plan of one as superseded, takes the record's answer back where the
        request covers it, re-arms the active generation's automatic
        authority for the field on the book's current case, and hands a
        cover back to Automatic. False where the request is no longer open
        or a covered write is out.
        """
        key = (connection_name, library_name, item_id, destination)
        transaction = self._transaction("complete_owner_field_resume")
        try:
            transaction.begin()
            over = self._connection.execute(
                "SELECT over_ordinal,scan_id FROM owner_field_events WHERE event_id=? "
                "AND kind='resume_requested' AND connection_name=? "
                "AND library_name=? AND item_id=? AND destination=? AND NOT EXISTS ("
                "SELECT 1 FROM owner_field_events closing WHERE "
                "closing.request_id=owner_field_events.event_id "
                "AND closing.kind IN ('resume_completed','resume_superseded'))",
                (request_id, *key),
            ).fetchone()
            if (
                over is None
                # The scan the caller saw completed may have been asked for
                # again since, queueing a failed book anew (#2198).
                or self._connection.execute(
                    "SELECT 1 FROM review_preparation_scans WHERE scan_id=? "
                    "AND state='completed' AND rescan_requested=0",
                    (over[1],),
                ).fetchone()
                is None
                or self._connection.execute(
                    "SELECT 1 FROM review_preparation_work WHERE connection_name=? "
                    "AND library_name=? AND item_id=? AND state IN ('failed','stale')",
                    key[:3],
                ).fetchone()
                is not None
            ):
                transaction.rollback()
                return False
            covered = [
                str(row[0])
                for row in self._connection.execute(
                    _COVERED_OWNER_ANSWERS_SQL, (*key, over[0], *key, over[0])
                )
            ]
            if any(
                self._connection.execute(
                    "SELECT 1 FROM field_effects WHERE decision_id=? "
                    "AND state IN ('claimed','applying','reconciling')",
                    (decision_id,),
                ).fetchone()
                for decision_id in covered
            ):
                transaction.rollback()
                return False
            for decision_id in covered:
                self._revoke_field_effect_authority_in_transaction(
                    decision_id, changed_at, required=False
                )
            complete_resume(self._connection, key[:3], destination, changed_at)
            case = self._connection.execute(
                "SELECT review_case_id FROM current_review_case_lineages "
                "WHERE connection_name=? AND library_name=? AND item_id=? "
                "AND review_case_id IS NOT NULL",
                key[:3],
            ).fetchone()
            if case is not None:
                self._rearm_resumed_case(case[0], destination, changed_at)
            if destination == "cover":
                # Cover Resume (K9): the owner's cover goes back to Automatic
                # in this transaction, which reads and writes only this store.
                self._resume_automatic_cover(*key[:3], changed_at)
            transaction.commit()
            return True
        except (
            json.JSONDecodeError,
            KeyError,
            sqlite3.Error,
            TypeError,
            # Cover Resume re-runs admission, which refuses stored state it
            # cannot trust; the completion is then undone with it (K9).
            MetadataReportError,
            AutomaticDecisionError,
        ) as error:
            transaction.rollback()
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _rearm_resumed_case(
        self, review_case_id: str, destination: str, changed_at: int
    ) -> None:
        """On the book's current case, re-arm the active generation's
        automatic authority for the field (#1573), the current automatic
        description's included (ADR-0108)."""
        rearmed = self._connection.execute(
            "SELECT decision_id FROM automatic_decisions "
            "WHERE review_case_id=? AND destination=? AND "
            + _active_generation_automatic_sql("automatic_decisions")
            + " UNION ALL SELECT current.decision_id FROM current_description_decisions "
            "current JOIN automatic_description_decisions automatic "
            "ON automatic.decision_id=current.decision_id "
            "WHERE current.review_case_id=? AND ?='description'",
            (review_case_id, destination, review_case_id, destination),
        ).fetchall()
        for (decision_id,) in rearmed:
            authority = self._connection.execute(
                "SELECT document FROM field_effect_authorities WHERE decision_id=?",
                (decision_id,),
            ).fetchone()
            if authority is None:
                continue
            authority_document = json.loads(authority[0])
            authority_document["current"] = True
            authority_document["updated_at"] = changed_at
            self._connection.execute(
                "UPDATE field_effect_authorities SET current=1,updated_at=?,document=? "
                "WHERE decision_id=?",
                (changed_at, canonical_effect_json(authority_document), decision_id),
            )

    @local_operation
    def next_field_effect_plan_id(
        self,
        last_library: str | None,
    ) -> tuple[str, str] | None:
        """Choose a durable ready plan while alternating when another library waits."""
        if self.field_effect_paused():
            return None
        try:
            parameters: tuple[object, ...] = ()
            preference = ""
            if last_library is not None:
                preference = "CASE WHEN library_name=? THEN 1 ELSE 0 END,"
                parameters = (last_library,)
            row = self._connection.execute(
                "SELECT plan_id,library_name FROM field_effects effect WHERE state IN "
                + _FIELD_EFFECT_READY_STATES_SQL
                + " AND NOT "
                + _FIELD_EFFECT_DEFERRED_SQL
                + " ORDER BY "
                + preference
                + "updated_at,plan_id LIMIT 1",
                parameters,
            ).fetchone()
            return None if row is None else (row[0], row[1])
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def field_effect_deferred(self, plan_id: str) -> bool:
        """Whether this ready effect waits for its authority to return, or one
        being read back waits for its work's book link to be read (#2246) or
        for the work's new report to be admitted (#2325)."""
        try:
            return (
                self._connection.execute(
                    "SELECT 1 FROM field_effects effect WHERE plan_id=? AND (state IN "
                    + _FIELD_EFFECT_READY_STATES_SQL
                    + " AND "
                    + _FIELD_EFFECT_DEFERRED_SQL
                    + " OR state='reconciling' AND ("
                    + _LINK_UNREAD_EFFECT_SQL
                    + " OR "
                    + _READING_REPLACED_EFFECT_SQL
                    + "))",
                    (plan_id,),
                ).fetchone()
                is not None
            )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def field_effect_authority_held(self, decision_id: str) -> bool:
        """Whether the ledger still holds this decision's authority current:
        an upgrade's run, a later decision or a withdrawal revokes it, while
        a posture or a new case leaves it current (#2200)."""
        try:
            row: tuple[object, ...] | None = self._connection.execute(
                "SELECT 1 FROM field_effect_authorities WHERE decision_id=? "
                "AND current=1",
                (decision_id,),
            ).fetchone()
            return row is not None
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def field_effect_readback_pending(
        self, connection: str, library: str, work_id: str, destination: str
    ) -> bool:
        """Whether a write kept for its read-back across an upgrade, its
        decision withdrawn, still holds this field (#2200)."""
        try:
            row: tuple[object, ...] | None = self._connection.execute(
                _READBACK_PENDING_SQL,
                (connection, library, work_id, destination, destination),
            ).fetchone()
            return row == (1,)
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def field_effect_readbacks_waiting(self) -> frozenset[tuple[str, str]]:
        """The (connection, library) pairs with a read-back waiting for its
        lost connection (#2200)."""
        try:
            return frozenset(
                (row[0], row[1])
                for row in self._connection.execute(
                    "SELECT DISTINCT plan.connection_name,plan.library_name "
                    "FROM field_effects plan WHERE " + _READBACK_WAITING_SQL
                ).fetchall()
            )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    def _exhausted_writes_due(
        self, now: int, connection: str | None = None, library: str | None = None
    ) -> list[tuple[str, str, str, str, str]]:
        """The current writes stopped after their third re-plan for a lost
        connection whose wait has passed, while that connection is still
        lost, in plan order: (plan, connection, library, work, destination).
        Each is its connection's probe (#2245); one held by anything else
        while its connection is up waits for revival, not for a probe."""
        # No connection is lost most of the time, and then no write can be
        # a probe: say so from the suspensions, not by reading every stored
        # write (#2467).
        if (
            self._connection.execute(
                "SELECT 1 FROM field_effect_suspensions lost "
                "WHERE lost.scope='connection' "
                "AND lost.reason='connection_unavailable' "
                "AND (? IS NULL OR lost.connection_name=?) LIMIT 1",
                (connection, connection),
            ).fetchone()
            is None
        ):
            return []
        rows = self._connection.execute(
            "SELECT effect.plan_id,effect.connection_name,effect.library_name,"
            "effect.work_id,effect.destination,effect.updated_at,"
            + _RETRY_ROUNDS_SQL
            + " FROM field_effects effect WHERE (? IS NULL OR "
            "(effect.connection_name=? AND effect.library_name=?)) "
            "AND EXISTS (SELECT 1 FROM field_effect_suspensions lost "
            "WHERE lost.scope='connection' AND lost.connection_name="
            "effect.connection_name AND lost.reason='connection_unavailable') "
            "AND json_extract(effect.document,'$.failure')='connection_exhausted' AND "
            + _RETRIED_STALE_SQL
            + " AND "
            + _STOPPED_WRITE_CURRENT_SQL
            + " AND "
            + _RETRY_ROOM_SQL
            + " ORDER BY effect.plan_id",
            (connection, connection, library),
        ).fetchall()
        return [
            (plan_id, connection_name, library_name, work_id, destination)
            for (
                plan_id,
                connection_name,
                library_name,
                work_id,
                destination,
                updated_at,
                rounds,
            ) in rows
            if 1 <= rounds < FIELD_EFFECT_RETRY_ROUNDS
            and now - updated_at > field_hold_seconds(min(rounds, FIELD_HOLD_LAST_STEP))
        ]

    @local_operation
    def field_effect_exhausted_waiting(self, now: int) -> frozenset[tuple[str, str]]:
        """The (connection, library) pairs with a write that stopped after its
        third re-plan for a lost connection and is due again (#2245).

        Nothing else may be waiting on that connection, so the write itself
        is observed: a lost connection that answers again is cleared, and the
        write is tried on its schedule.
        """
        if type(now) is not int or now < 0:
            raise FieldEffectError("invalid_limit")
        try:
            return frozenset(
                (row[1], row[2]) for row in self._exhausted_writes_due(now)
            )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def pending_field_effect_action_plan_ids(
        self, limit: int, *, served: frozenset[tuple[str, str]] | None = None
    ) -> tuple[str, ...]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise FieldEffectError("invalid_limit")
        unserved, parameters = _unserved_readback_sql(served)
        try:
            return tuple(
                row[0]
                for row in self._connection.execute(
                    "SELECT DISTINCT action.plan_id FROM field_effect_actions action "
                    "WHERE action.state IN ('pending','claimed') AND NOT EXISTS "
                    "(SELECT 1 FROM field_effects plan WHERE plan.plan_id=action.plan_id "
                    "AND (" + _READBACK_WAITING_SQL + " OR " + unserved + ")) "
                    "ORDER BY action.updated_at,action.plan_id LIMIT ?",
                    (*parameters, limit),
                ).fetchall()
            )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def record_field_effect(
        self, operation: FieldEffectOperation
    ) -> FieldEffectOperation:
        """Persist a deterministic plan and its first audit fact atomically."""
        transaction = self._transaction("record_field_effect")
        try:
            if (
                operation.state != "planned"
                or operation.attempt != 0
                or operation.failure is not None
                or operation.claim_token is not None
                or operation.updated_at != operation.plan.created_at
            ):
                raise FieldEffectError("invalid_initial_operation")
            document = canonical_effect_json(operation.to_data())
            transaction.begin()
            existing = self._connection.execute(
                "SELECT document FROM field_effects WHERE plan_id=?",
                (operation.plan.plan_id,),
            ).fetchone()
            if existing is not None:
                persisted = FieldEffectOperation.from_json(existing[0])
                persisted_identity = persisted.plan.to_data()
                attempted_identity = operation.plan.to_data()
                persisted_identity.pop("created_at")
                attempted_identity.pop("created_at")
                if persisted_identity != attempted_identity:
                    raise FieldEffectError("idempotency_conflict")
                if (
                    (
                        persisted.state in {"superseded", "abandoned"}
                        # Its work left the case and is back on it (#2944).
                        or self._connection.execute(
                            "SELECT 1 FROM field_effects WHERE plan_id=? AND "
                            + _RETURNED_CHANGE_SQL,
                            (operation.plan.plan_id,),
                        ).fetchone()
                        is not None
                    )
                    and operation.plan.authority.origin == "automatic_policy"
                    and self._connection.execute(
                        "SELECT current FROM field_effect_authorities WHERE decision_id=?",
                        (operation.plan.authority.decision_id,),
                    ).fetchone()
                    == (1,)
                    # A plan whose request may have reached Audiobookshelf is
                    # never planned afresh: that would send an unknown outcome
                    # again. A cover's recovery bytes, and any original kept
                    # for Put back, must be gone before their discharged
                    # obligations are retired with the terminal state they
                    # belonged to (#1402, #1363).
                    and self._connection.execute(
                        "SELECT 1 FROM field_effect_events WHERE plan_id=? AND kind='applying' "
                        "UNION ALL SELECT 1 FROM field_effect_cleanups WHERE plan_id=? "
                        "AND state='pending' UNION ALL SELECT 1 FROM "
                        "retained_cover_removals WHERE plan_id=? AND state='pending'",
                        (
                            operation.plan.plan_id,
                            operation.plan.plan_id,
                            operation.plan.plan_id,
                        ),
                    ).fetchone()
                    is None
                ):
                    self._connection.execute(
                        "DELETE FROM field_effect_cleanups WHERE plan_id=?",
                        (operation.plan.plan_id,),
                    )
                    self._connection.execute(
                        "DELETE FROM retained_cover_removals WHERE plan_id=?",
                        (operation.plan.plan_id,),
                    )
                    # A clock stepped back never dates it before its history (#1386).
                    operation = replace(
                        operation,
                        updated_at=max(operation.updated_at, persisted.updated_at),
                    )
                    document = canonical_effect_json(operation.to_data())
                    self._connection.execute(
                        "UPDATE field_effects SET state='planned',attempt=0,updated_at=?,document=? "
                        "WHERE plan_id=? AND state IN ('superseded','abandoned','stale')",
                        (operation.updated_at, document, operation.plan.plan_id),
                    )
                    self._record_field_effect_event(
                        operation, "planned", operation.updated_at
                    )
                    transaction.commit()
                    return operation
                if (
                    persisted.state,
                    persisted.failure,
                ) == ("stale", "connection") and all(
                    self._connection.execute(
                        "SELECT current FROM field_effect_authorities WHERE decision_id=?",
                        (member.authority.decision_id,),
                    ).fetchone()
                    == (1,)
                    for member in (operation.plan, operation.plan.subtitle_plan())
                    if member is not None
                ):
                    # A lost connection is not the decision's end, whatever its
                    # origin (#1402) or destination: a cover kept its
                    # consideration and recovery copy, with no cleanup (#1415).
                    # The plan returns to the state the stale interrupted, with
                    # its attempt and claim token, so a retry whose outcome is
                    # unknown is still that retry; its history stays whole and
                    # every guard runs again before a claim.
                    interrupted = json.loads(
                        self._connection.execute(
                            "SELECT document FROM field_effect_events WHERE plan_id=? "
                            "ORDER BY sequence DESC LIMIT 1 OFFSET 1",
                            (operation.plan.plan_id,),
                        ).fetchone()[0]
                    )
                    revived = replace(
                        operation,
                        state="retryable"
                        if interrupted["state"] == "retryable"
                        else "planned",
                        attempt=persisted.attempt,
                        failure=interrupted["failure"]
                        if interrupted["state"] == "retryable"
                        else None,
                        claim_token=persisted.claim_token,
                        updated_at=max(operation.updated_at, persisted.updated_at),
                    )
                    self._update_field_effect(revived, "stale")
                    self._record_field_effect_event(
                        revived, revived.state, revived.updated_at
                    )
                    transaction.commit()
                    return revived
                transaction.commit()
                return persisted
            self._record_plan_authorities(operation)
            self._connection.execute(
                # The title Activity shows for the plan, and an owner
                # plan's authors (ADR-0108).
                "INSERT INTO field_effects(plan_id,decision_id,connection_name,library_name,work_id,destination,state,attempt,updated_at,document,display_title,display_authors) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,"
                + _PLAN_TITLE_SQL
                + ","
                + _PLAN_AUTHORS_SQL
                + ")",
                (
                    operation.plan.plan_id,
                    operation.plan.authority.decision_id,
                    operation.plan.connection,
                    operation.plan.library,
                    operation.plan.work_id,
                    operation.plan.destination,
                    operation.state,
                    operation.attempt,
                    operation.updated_at,
                    document,
                    operation.plan.authority.decision_id,
                    operation.plan.authority.decision_id,
                ),
            )
            self._record_field_effect_event(operation, "planned", operation.updated_at)
            transaction.commit()
            return operation
        except (sqlite3.Error, FieldEffectError, TypeError, ValueError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _record_plan_authorities(self, operation: FieldEffectOperation) -> None:
        """Record or confirm the authority and consent each member of a new
        plan writes under, inside `record_field_effect`'s transaction."""
        for member in (operation.plan, operation.plan.subtitle_plan()):
            if member is None:
                continue
            # The plan was made from a decision read before a later answer for
            # its field replaced it: that answer closed the plans it found, and
            # this one did not exist yet. It records nothing, so no authority
            # is made current for a decision that decides nothing, and no
            # replaced answer is ever written (#2663, #2664). A subtitle
            # companion is left to the bundle check below, as the pending read
            # leaves it to that check.
            if (
                member is operation.plan
                and self._connection.execute(
                    _REPLACED_DECISION_SQL, (member.authority.decision_id,) * 2
                ).fetchone()
                is not None
            ):
                raise FieldEffectError("authority")
            if operation.plan.subtitle_companion is not None:
                row = self._connection.execute(
                    "SELECT document FROM automatic_decisions WHERE decision_id=?",
                    (member.authority.decision_id,),
                ).fetchone()
                if row is None:
                    raise FieldEffectError("authority_binding")
                # The record's answer for either half holds the bundle. Its own
                # code: the pair waits on the owner, and no binding is wrong.
                if (
                    self._connection.execute(
                        BUNDLE_ANSWERED_SQL, (member.authority.review_case_id,) * 2
                    ).fetchone()
                    is not None
                ):
                    raise FieldEffectError("bundle_answered")
                source = self.field_effect_authority_source(
                    AutomaticDecision.from_json(row[0])
                )
                if (
                    source["paired_bundle_id"]
                    != operation.plan.subtitle_companion.bundle_id
                    or source["pre_value"] != member.pre_value
                    or project_decision_value(
                        member.destination, source["decision_value"]
                    )
                    != member.desired_value
                    or source["target_version"] != member.target_version
                    or cast(tuple[str, ...], source["dependency_digests"])
                    != member.dependency_digests
                ):
                    raise FieldEffectError("authority_binding")
            authority_document = canonical_effect_json(
                {
                    "authority": member.to_data()["authority"],
                    "current": True,
                    "schema_version": "field-effect-authority-state-v1",
                    "updated_at": operation.updated_at,
                }
            )
            authority_existing = self._connection.execute(
                "SELECT document FROM field_effect_authorities WHERE decision_id=?",
                (member.authority.decision_id,),
            ).fetchone()
            if authority_existing is None:
                self._connection.execute(
                    "INSERT INTO field_effect_authorities(decision_id,current,updated_at,document) VALUES(?,1,?,?)",
                    (
                        member.authority.decision_id,
                        operation.updated_at,
                        authority_document,
                    ),
                )
            else:
                persisted_authority = json.loads(authority_existing[0])
                if (
                    persisted_authority.get("authority")
                    != member.to_data()["authority"]
                ):
                    raise FieldEffectError("authority_conflict")
                if persisted_authority.get("current") is not True:
                    self._connection.execute(
                        "UPDATE field_effect_authorities SET current=1,updated_at=?,document=? "
                        "WHERE decision_id=?",
                        (
                            operation.updated_at,
                            authority_document,
                            member.authority.decision_id,
                        ),
                    )
            consent_existing = self._connection.execute(
                "SELECT document FROM field_effect_consents WHERE consent_id=?",
                (member.consent.consent_id,),
            ).fetchone()
            # A plan never chooses a consent's basis: it is compared with
            # the one the row records, and only a consent the plan brings
            # with no row at all is the owner's own grant (#1370).
            recorded = (
                {} if consent_existing is None else json.loads(consent_existing[0])
            )
            consent_document = canonical_effect_json(
                {
                    "basis": recorded.get("basis", {"kind": "owner_grant"})
                    if type(recorded) is dict
                    else None,
                    "consent": member.consent.to_data(),
                    "current": True,
                    "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                    "updated_at": member.consent.granted_at,
                }
            )
            if consent_existing is None:
                self._connection.execute(
                    "INSERT INTO field_effect_consents(consent_id,current,updated_at,document) VALUES(?,1,?,?)",
                    (
                        member.consent.consent_id,
                        member.consent.granted_at,
                        consent_document,
                    ),
                )
            elif consent_existing[0] != consent_document:
                raise FieldEffectError("consent_conflict")

    @local_operation
    def get_field_effect(self, plan_id: str) -> FieldEffectOperation:
        try:
            row = self._connection.execute(
                "SELECT document FROM field_effects WHERE plan_id=?", (plan_id,)
            ).fetchone()
            if row is None:
                raise FieldEffectError("not_found")
            return FieldEffectOperation.from_json(row[0])
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def field_effect_event_documents(self, plan_id: str) -> tuple[str, ...]:
        """Return one bounded, canonical, gap-free persisted audit sequence."""
        try:
            operation = self.get_field_effect(plan_id)
            rows = self._connection.execute(
                "SELECT event_id,sequence,kind,occurred_at,document "
                "FROM field_effect_events WHERE plan_id=? ORDER BY sequence",
                (plan_id,),
            ).fetchall()
            if not rows or len(rows) > FIELD_EFFECT_HISTORY_LIMIT:
                raise FieldEffectError("invalid_event")
            documents: list[str] = []
            event_keys = {
                "attempt",
                "decision_id",
                "desired_value",
                "destination",
                "event_id",
                "failure",
                "kind",
                "occurred_at",
                "origin",
                "plan_id",
                "pre_value",
                "schema_version",
                "sequence",
                "state",
            }
            if operation.plan.subtitle_companion is not None:
                event_keys.add("subtitle_companion")
            for expected_sequence, (
                event_id,
                sequence,
                kind,
                occurred_at,
                document,
            ) in enumerate(rows, 1):
                raw = json.loads(document)
                if (
                    type(raw) is not dict
                    or set(raw) != event_keys
                    or raw["schema_version"]
                    != (
                        "field-effect-title-subtitle-event-v1"
                        if operation.plan.subtitle_companion is not None
                        else FIELD_EFFECT_EVENT_SCHEMA
                    )
                    or raw.get("subtitle_companion")
                    != (
                        operation.plan.subtitle_companion.to_data()
                        if operation.plan.subtitle_companion is not None
                        else None
                    )
                    or type(raw["sequence"]) is not int
                    or raw["sequence"] < 1
                    or type(raw["attempt"]) is not int
                    or not 0 <= raw["attempt"] <= 3
                    or type(raw["occurred_at"]) is not int
                    or raw["occurred_at"] < 0
                    or raw["failure"] not in FIELD_EFFECT_FAILURES
                    or raw.get("plan_id") != plan_id
                    or raw.get("event_id") != event_id
                    or raw.get("sequence") != sequence
                    or raw.get("kind") != kind
                    or raw.get("occurred_at") != occurred_at
                    or sequence != expected_sequence
                    or raw.get("state") != kind
                    or raw["decision_id"] != operation.plan.authority.decision_id
                    or raw["origin"] != operation.plan.authority.origin
                    or raw["destination"] != operation.plan.destination
                    or raw["pre_value"] != operation.plan.pre_value
                    or raw["desired_value"] != operation.plan.desired_value
                    or canonical_effect_json(raw) != document
                    or event_id
                    != "effect_event_"
                    + hashlib.sha256(
                        canonical_effect_json(
                            {
                                key: value
                                for key, value in raw.items()
                                if key != "event_id"
                            }
                        ).encode()
                    ).hexdigest()
                ):
                    raise FieldEffectError("invalid_event")
                documents.append(document)
            last = json.loads(documents[-1])
            if (last["state"], last["attempt"], last["failure"]) != (
                operation.state,
                operation.attempt,
                operation.failure,
            ):
                raise FieldEffectError("invalid_event")
            return tuple(documents)
        except (sqlite3.Error, json.JSONDecodeError) as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def field_effect_connection_stales(self, decision_id: str) -> int:
        """Count a decision's connection stales from its immutable ledger."""
        try:
            return int(
                self._connection.execute(
                    "SELECT count(*) FROM field_effect_events WHERE plan_id IN "
                    "(SELECT plan_id FROM field_effects WHERE decision_id=?) "
                    "AND kind='stale' AND json_extract(document,'$.failure')='connection'",
                    (decision_id,),
                ).fetchone()[0]
            )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def field_effect_connection_replan(
        self, decision_id: str
    ) -> FieldEffectOperation | None:
        """Return the decision's plan waiting for its connection, if any."""
        try:
            row = self._connection.execute(
                "SELECT document FROM field_effects WHERE decision_id=? AND state='stale' "
                "AND json_extract(document,'$.failure')='connection' "
                "ORDER BY updated_at DESC,plan_id LIMIT 1",
                (decision_id,),
            ).fetchone()
            return None if row is None else FieldEffectOperation.from_json(row[0])
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def next_field_effect_connection_replan(
        self,
        connection: str,
        library: str,
        after: str | None,
        now: int | None = None,
    ) -> tuple[str, str, str] | None:
        """Choose the next plan waiting for this connection, wrapping around.

        Given `now`, a stopped write due again after its third re-plan for a
        lost connection waits for it too (#2245).
        """
        try:
            exhausted = (
                []
                if now is None
                else [
                    (plan_id, work_id, destination)
                    for plan_id, _, _, work_id, destination in (
                        self._exhausted_writes_due(now, connection, library)
                    )
                ]
            )
            for bound in (after or "", ""):
                # A read-back waiting for its connection is observed through
                # its own work as a released plan is (#2200).
                row = self._connection.execute(
                    "SELECT plan.plan_id,plan.work_id,plan.destination "
                    "FROM field_effects plan WHERE plan.connection_name=? "
                    "AND plan.library_name=? AND ((plan.state='stale' "
                    "AND json_extract(plan.document,'$.failure')='connection') OR "
                    + _READBACK_WAITING_SQL
                    + ") AND plan.plan_id>? ORDER BY plan.plan_id LIMIT 1",
                    (connection, library, bound),
                ).fetchone()
                found = min(
                    [
                        value
                        for value in (
                            None if row is None else (row[0], row[1], row[2]),
                            next(
                                (value for value in exhausted if value[0] > bound),
                                None,
                            ),
                        )
                        if value is not None
                    ],
                    default=None,
                )
                if found is not None:
                    return found
            return None
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def suspend_field_effect_capability(
        self,
        *,
        scope: str,
        connection: str,
        destination: str,
        reason: str,
        changed_at: int,
    ) -> tuple[str, ...]:
        reasons = {
            "connection_unavailable",
            "insufficient_permission",
            "field_unavailable",
            "unexpected_effect_behavior",
        }
        if (
            scope not in {"connection", "destination"}
            or type(connection) is not str
            or not 1 <= len(connection) <= 128
            or type(destination) is not str
            or not 1 <= len(destination) <= 64
            or reason not in reasons
            or type(changed_at) is not int
            or changed_at < 0
        ):
            raise FieldEffectError("invalid_suspension")
        stored_destination = "" if scope == "connection" else destination
        transaction = self._transaction("suspend_field_effect_capability")
        try:
            transaction.begin()
            existing = self._connection.execute(
                "SELECT updated_at,reason FROM field_effect_suspensions "
                "WHERE scope=? AND connection_name=? AND destination=?",
                (scope, connection, stored_destination),
            ).fetchone()
            # A clock stepped back keeps the later time rather than refusing
            # the suspension a write in flight records (#1386).
            if existing is not None:
                changed_at = max(changed_at, existing[0])
            # A new hold on a field takes the next step, so it lasts twice as
            # long as the one before it, up to a day, unless a write to the
            # field was verified since the last one (#2188). An answer while
            # the field is still held renews that hold at its own step.
            if (
                scope == "destination"
                and reason == "unexpected_effect_behavior"
                and (existing is None or existing[1] != reason)
            ):
                self._connection.execute(
                    "INSERT INTO field_effect_hold_steps"
                    "(connection_name,destination,step,written,updated_at) "
                    "VALUES(?,?,1,0,?) "
                    "ON CONFLICT(connection_name,destination) DO UPDATE SET "
                    "step=CASE WHEN written=1 THEN 1 ELSE min(step+1,?) END,"
                    "written=0,updated_at=max(updated_at,excluded.updated_at)",
                    (connection, stored_destination, changed_at, FIELD_HOLD_LAST_STEP),
                )
            document = canonical_effect_json(
                {
                    "connection": connection,
                    "destination": stored_destination,
                    "reason": reason,
                    "schema_version": "field-effect-suspension-v1",
                    "scope": scope,
                    "updated_at": changed_at,
                }
            )
            affected_review_case_ids = (
                ()
                if existing is not None
                else self._current_attention_review_case_ids(
                    connection,
                    None if scope == "connection" else destination,
                )
            )
            self._connection.execute(
                "INSERT INTO field_effect_suspensions(scope,connection_name,destination,reason,updated_at,document) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(scope,connection_name,destination) DO UPDATE SET "
                "reason=excluded.reason,updated_at=excluded.updated_at,document=excluded.document "
                "WHERE field_effect_suspensions.reason!='unexpected_effect_behavior' "
                "OR excluded.reason='unexpected_effect_behavior'",
                (scope, connection, stored_destination, reason, changed_at, document),
            )
            transaction.commit()
            return affected_review_case_ids
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _current_attention_review_case_ids(
        self, connection: str, destination: str | None
    ) -> tuple[str, ...]:
        """Read the authoritative Library/Attention filter under the write lock."""
        clause = "" if destination is None else " AND f.destination=?"
        cover_authority = self._current_cover_authority()
        parameters: tuple[str | None, ...] = (
            (connection, *cover_authority)
            if destination is None
            else (connection, destination, *cover_authority)
        )
        rows = self._connection.execute(
            "SELECT DISTINCT rc.review_case_id "
            + _CURRENT_REVIEW_FROM_SQL
            + _ATTENTION_FACTS_JOIN_SQL
            + "WHERE c.connection_name=?"
            + clause
            + " AND "
            + _ATTENTION_FACT_CURRENT_SQL
            + " ORDER BY rc.review_case_id",
            parameters,
        ).fetchall()
        if any(len(row) != 1 or type(row[0]) is not str for row in rows):
            raise FieldEffectError("persistence")
        return tuple(row[0] for row in rows)

    @local_operation
    def field_effect_capability_suspension(
        self, connection: str, destination: str
    ) -> str | None:
        try:
            row = self._connection.execute(
                "SELECT reason FROM field_effect_suspensions WHERE "
                "connection_name=? AND ((scope='connection' AND destination='') "
                "OR (scope='destination' AND destination=?)) "
                "ORDER BY CASE scope WHEN 'connection' THEN 0 ELSE 1 END LIMIT 1",
                (connection, destination),
            ).fetchone()
            return None if row is None else str(row[0])
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def clear_field_effect_capability_suspension(
        self,
        *,
        scope: str,
        connection: str,
        destination: str,
        reason: str,
        observed_at: int,
    ) -> None:
        reasons = {
            "connection_unavailable",
            "insufficient_permission",
            "field_unavailable",
            "unexpected_effect_behavior",
        }
        if (
            scope not in {"connection", "destination"}
            or type(connection) is not str
            or not connection
            or (scope == "connection" and destination != "")
            or (
                scope == "destination"
                and (type(destination) is not str or not destination)
            )
            or reason not in reasons
            or type(observed_at) is not int
            or observed_at < 0
        ):
            raise FieldEffectError("invalid_suspension")
        transaction = self._transaction("clear_field_effect_capability_suspension")
        try:
            transaction.begin()
            cleared = self._connection.execute(
                "DELETE FROM field_effect_suspensions "
                "WHERE scope=? AND connection_name=? AND destination=? "
                "AND reason=? AND updated_at<?",
                (scope, connection, destination, reason, observed_at),
            ).rowcount
            if cleared and reason == "insufficient_permission":
                self._retry_restored_writes(connection, destination, observed_at)
            transaction.commit()
        except (
            sqlite3.Error,
            FieldEffectError,
            AutomaticDecisionError,
            json.JSONDecodeError,
        ) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _retry_restored_writes(
        self, connection: str, destination: str, now: int
    ) -> None:
        """Make the writes a restored permission stopped due now.

        A write that stopped on a refused permission waits, without spending
        a round, until a capability check finds it allowed again; the
        permission is the account's, so one check proves it for every book,
        and the write is tried on the next pass, not after the rest of its
        wait (#2245). A field's shape is checked per book, so a field found
        usable on another book leaves its stops on their wait. Rounds are
        kept, a write that stopped trying still waits for the owner, and every
        guard runs again at the claim. Runs in the caller's transaction.
        """
        for plan_id, rounds in self._connection.execute(
            "SELECT effect.plan_id,"
            + _RETRY_ROUNDS_SQL
            + " FROM field_effects effect WHERE effect.connection_name=? "
            "AND (effect.destination=? OR (?='subtitle' AND json_extract("
            "effect.document,'$.plan.subtitle_companion') IS NOT NULL)) "
            "AND json_extract(effect.document,'$.failure')='capability' AND "
            + _RETRIED_STALE_SQL
            + " AND "
            + _STOPPED_WRITE_CURRENT_SQL
            + " AND "
            + _RETRY_ROOM_SQL
            + " AND NOT "
            + _STOPPED_WRITE_WAITING_SQL
            + " ORDER BY effect.updated_at,effect.plan_id",
            (connection, destination, destination),
        ).fetchall():
            if not 1 <= rounds < FIELD_EFFECT_RETRY_ROUNDS:
                continue
            operation = self._stopped_write(plan_id)
            if operation is not None:
                self._retry_stopped_write(operation, now)

    @local_operation
    def lift_field_effect_holds(self, now: int) -> int:
        """Delete each `unexpected_effect_behavior` hold whose time has passed.

        A hold lasts `field_hold_seconds(step)` from its latest unexpected
        answer, at its field's step (the first step when none is recorded),
        rather than for good; no read-only observation lifts it (#2188). The
        step stays for the next hold. Returns how many were lifted.
        """
        if type(now) is not int or now < 0:
            raise FieldEffectError("invalid_suspension")
        transaction = self._transaction("lift_field_effect_holds")
        try:
            transaction.begin()
            rows = self._connection.execute(
                "SELECT held.scope,held.connection_name,held.destination,"
                "held.updated_at,COALESCE(steps.step,1) "
                "FROM field_effect_suspensions held "
                "LEFT JOIN field_effect_hold_steps steps "
                "ON steps.connection_name=held.connection_name "
                "AND steps.destination=held.destination "
                "WHERE held.reason='unexpected_effect_behavior' "
                "ORDER BY held.scope,held.connection_name,held.destination"
            ).fetchall()
            lifted = 0
            for scope, connection, destination, updated_at, step in rows:
                if now - updated_at <= field_hold_seconds(step):
                    continue
                lifted += self._connection.execute(
                    "DELETE FROM field_effect_suspensions WHERE scope=? "
                    "AND connection_name=? AND destination=? "
                    "AND reason='unexpected_effect_behavior' AND updated_at=?",
                    (scope, connection, destination, updated_at),
                ).rowcount
                # A hold an earlier build recorded has no step: it was the
                # first, so the next one takes the second. A field written
                # since keeps its row, so its next hold starts at an hour.
                if scope == "destination":
                    self._connection.execute(
                        "INSERT OR IGNORE INTO field_effect_hold_steps"
                        "(connection_name,destination,step,written,updated_at) "
                        "VALUES(?,?,1,0,?)",
                        (connection, destination, updated_at),
                    )
            transaction.commit()
            return lifted
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def revive_due_field_effect_retries(self, now: int, limit: int = 100) -> int:
        """Try each stopped write again once its wait has passed (#2245).

        A write stopped on a retried failure, other than a cover's, whose
        decision and case are still current, waits `field_hold_seconds` of
        its rounds so far and is then made retryable for one more send. Every
        guard runs again before that send. A write that has stopped
        `FIELD_EFFECT_RETRY_ROUNDS` times waits for the owner instead. While
        writes are paused, while a suspension refuses its field, or while
        Automatic is paused or suspended for an automatic decision's
        category, the write is not tried and spends no round. Returns how
        many were made retryable, at most `limit`.

        The answer depends on stored rows and `now` alone. So one that found
        nothing is kept, and answers without reading every stored write again
        until something is committed or the first waiting write is due. Nothing
        is due at any second before that one either, so a clock moved back
        changes nothing. An edit that makes a write's turn depend on anything
        outside the database must stop keeping the answer (#2854).

        A kept answer reads no stored write, so it cannot notice one that was
        damaged where it lies. It therefore answers for `_FULL_CHECK_SECONDS`
        at most, the time a full check answers for the writes after it
        (ADR-0039, #2654), by the same clock, `_elapsed`; the pass after that
        reads them all again and refuses as it always has.
        """
        if (
            type(now) is not int
            or now < 0
            or type(limit) is not int
            or not 1 <= limit <= 100
        ):
            raise FieldEffectError("invalid_limit")
        kept = self._no_retry_due
        # A closed connection has no revision, so the pass below refuses it.
        if (
            kept is not None
            and now <= kept[1]
            and 0 <= _elapsed() - kept[2] < _FULL_CHECK_SECONDS
            and database_revision(self._connection) == kept[0]
        ):
            return 0
        self._no_retry_due = None
        read_at = _elapsed()
        transaction = self._transaction("revive_due_field_effect_retries")
        try:
            transaction.begin()
            # Read under the write lock, so any later commit moves it. Inside
            # a caller's transaction the rows may still be rolled back.
            revision = (
                None if transaction.nested else database_revision(self._connection)
            )
            none_due_until = math.inf
            revived = 0
            for plan_id, updated_at, rounds in self._connection.execute(
                "SELECT effect.plan_id,effect.updated_at,"
                + _RETRY_ROUNDS_SQL
                + " FROM field_effects effect WHERE "
                + _RETRIED_STALE_SQL
                + " AND "
                + _STOPPED_WRITE_CURRENT_SQL
                + " AND "
                + _RETRY_ROOM_SQL
                + " AND NOT "
                + _STOPPED_WRITE_WAITING_SQL
                + " ORDER BY effect.updated_at,effect.plan_id"
            ).fetchall():
                if revived == limit:
                    break
                if not 1 <= rounds < FIELD_EFFECT_RETRY_ROUNDS:
                    continue
                waits_until = updated_at + field_hold_seconds(
                    min(rounds, FIELD_HOLD_LAST_STEP)
                )
                if now <= waits_until:
                    none_due_until = min(none_due_until, waits_until)
                    continue
                operation = self._stopped_write(plan_id)
                if operation is not None:
                    self._retry_stopped_write(operation, now)
                    revived += 1
            transaction.commit()
            if revived == 0 and revision is not None:
                self._no_retry_due = revision, none_due_until, read_at
            return revived
        except (
            sqlite3.Error,
            FieldEffectError,
            AutomaticDecisionError,
            json.JSONDecodeError,
        ) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def next_refused_field_effect_writes(
        self,
        libraries: tuple[tuple[str, str], ...],
        after: Mapping[tuple[str, str], str],
    ) -> tuple[tuple[str, str, str, str, str], ...]:
        """One stopped write per refused field, to ask about the field through.

        A field refused for its permission or its shape is returned with the
        connection, library, work, destination and plan of one current stopped
        write that waits on it, in a configured library: the first whose plan
        comes after `after`'s for that connection and destination, else the
        first (#2454). A lost connection is asked about by its own watch
        instead.
        """
        try:
            rows = self._connection.execute(
                "SELECT suspension.connection_name,effect.library_name,"
                "effect.work_id,suspension.destination,effect.plan_id "
                "FROM field_effect_suspensions suspension "
                "JOIN field_effects effect "
                "ON effect.connection_name=suspension.connection_name "
                "AND (effect.destination=suspension.destination "
                "OR (suspension.destination='subtitle' AND json_extract("
                "effect.document,'$.plan.subtitle_companion') IS NOT NULL)) "
                "JOIN json_each(?) configured "
                "ON json_extract(configured.value,'$[0]')=effect.connection_name "
                "AND json_extract(configured.value,'$[1]')=effect.library_name "
                "WHERE suspension.scope='destination' AND suspension.reason IN "
                "('insufficient_permission','field_unavailable') "
                "AND NOT EXISTS (SELECT 1 FROM field_effect_suspensions lost "
                "WHERE lost.scope='connection' "
                "AND lost.connection_name=suspension.connection_name) AND "
                + _RETRIED_STALE_SQL
                + " AND "
                + _STOPPED_WRITE_CURRENT_SQL
                + " ORDER BY suspension.connection_name,suspension.destination,"
                "effect.plan_id",
                (json.dumps(libraries),),
            ).fetchall()
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error
        chosen: dict[tuple[str, str], tuple[str, str, str, str, str]] = {}
        for row in rows:
            key = (row[0], row[3])
            last = after.get(key, "")
            if key not in chosen or chosen[key][4] <= last < row[4]:
                chosen[key] = tuple(row)
        return tuple(chosen.values())

    @local_operation
    def retry_stopped_field_effect(
        self, plan_id: str, changed_at: int
    ) -> FieldEffectOperation:
        """Try a write that stopped trying once more, at the owner's word.

        Only a write stopped `FIELD_EFFECT_RETRY_ROUNDS` times on a retried
        failure, whose decision and case are current and whose history has
        room for one more round, is tried, whatever its wait; its count is not
        reset, so a failure stops it again (#2245).
        """
        if type(changed_at) is not int or changed_at < 0:
            raise FieldEffectError("invalid_transition")
        transaction = self._transaction("retry_stopped_field_effect")
        try:
            transaction.begin()
            if (
                self._connection.execute(
                    "SELECT 1 FROM field_effects WHERE plan_id=?", (plan_id,)
                ).fetchone()
                is None
            ):
                raise FieldEffectError("not_found")
            operation = self._stopped_write(plan_id)
            # A history with no room for one more round is never tried again:
            # Activity could not read it back (#2245).
            rounds, room = self._connection.execute(
                "SELECT "
                + _RETRY_ROUNDS_SQL
                + ","
                + _RETRY_ROOM_SQL
                + " FROM field_effects effect WHERE plan_id=?",
                (plan_id,),
            ).fetchone()
            if operation is None or rounds < FIELD_EFFECT_RETRY_ROUNDS or not room:
                raise FieldEffectError("not_retryable")
            revived = self._retry_stopped_write(operation, changed_at)
            transaction.commit()
            return revived
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _stopped_write(self, plan_id: str) -> FieldEffectOperation | None:
        """The write, if it stopped on a retried failure and is still current,
        each member's decision included."""
        row = self._connection.execute(
            "SELECT effect.document FROM field_effects effect WHERE effect.plan_id=? AND "
            + _RETRIED_STALE_SQL
            + " AND "
            + _STOPPED_WRITE_CURRENT_SQL,
            (plan_id,),
        ).fetchone()
        if row is None:
            return None
        operation = FieldEffectOperation.from_json(row[0])
        if not all(
            self._connection.execute(
                "SELECT current FROM field_effect_authorities WHERE decision_id=?",
                (member.authority.decision_id,),
            ).fetchone()
            == (1,)
            for member in (operation.plan, operation.plan.subtitle_plan())
            if member is not None
        ):
            return None
        return operation

    def _retry_stopped_write(
        self, operation: FieldEffectOperation, changed_at: int
    ) -> FieldEffectOperation:
        """Make a stopped write retryable for one send, in the caller's
        transaction. It keeps its plan and history, as a connection's revive
        does; its next claim spends its last attempt, so a round sends once."""
        # A retry the stop interrupted keeps its failure, as a connection's
        # revive does (#1402): a send whose outcome is unknown is read back
        # before anything is sent again.
        interrupted = json.loads(
            self._connection.execute(
                "SELECT document FROM field_effect_events WHERE plan_id=? "
                "ORDER BY sequence DESC LIMIT 1 OFFSET 1",
                (operation.plan.plan_id,),
            ).fetchone()[0]
        )
        retried = replace(
            operation,
            state="retryable",
            failure=interrupted["failure"]
            if interrupted["state"] == "retryable"
            else None,
            attempt=2,
            updated_at=max(changed_at, operation.updated_at),
        )
        self._update_field_effect(retried, "stale")
        self._record_field_effect_event(retried, "retryable", retried.updated_at)
        return retried

    def _forget_field_hold_steps(self, operation: FieldEffectOperation) -> None:
        """A verified write starts its fields' next hold at an hour (#2188).

        The step itself stays, so a hold still running when the write is
        verified keeps the length it was recorded with; only the next hold
        starts again at the first step.
        """
        if operation.state != "verified":
            return
        for member in (operation.plan, operation.plan.subtitle_plan()):
            if member is not None:
                self._connection.execute(
                    "INSERT INTO field_effect_hold_steps"
                    "(connection_name,destination,step,written,updated_at) "
                    "VALUES(?,?,1,1,?) "
                    "ON CONFLICT(connection_name,destination) DO UPDATE SET "
                    "written=1,updated_at=max(updated_at,excluded.updated_at)",
                    (member.connection, member.destination, operation.updated_at),
                )

    @local_operation
    def transition_field_effect(
        self,
        plan_id: str,
        expected_state: str,
        state: str,
        changed_at: int,
        failure: str | None = None,
    ) -> FieldEffectOperation:
        if state == "reconciling":
            return self.schedule_field_effect_reconciliation(
                plan_id,
                expected_state,
                changed_at,
                "ambiguous" if failure is None else failure,
            )
        transaction = self._transaction("transition_field_effect")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT document,state FROM field_effects WHERE plan_id=?", (plan_id,)
            ).fetchone()
            if row is None or row[1] != expected_state:
                raise FieldEffectError("transition_conflict")
            current = FieldEffectOperation.from_json(row[0])
            if (state, failure) == ("stale", "connection") and not all(
                self._consent_is_current(member.consent)
                for member in (current.plan, current.plan.subtitle_plan())
                if member is not None
            ):
                # A withdrawn consent outranks a lost connection: the plan
                # stales through its own code rather than waiting on a consent
                # that a later grant would replace with another plan (#1543).
                failure = "consent"
            operation = current.transition(state, at=changed_at, failure=failure)
            self._update_field_effect(operation, expected_state)
            self._record_field_effect_event(operation, state, operation.updated_at)
            self._forget_field_hold_steps(operation)
            self._retire_stale_cover_consideration(operation, state, changed_at)
            self._schedule_field_effect_cleanup(operation, changed_at)
            transaction.commit()
            return operation
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _revoke_field_effect_authority_in_transaction(
        self,
        decision_id: str,
        changed_at: int,
        *,
        required: bool,
        failure: str | None = None,
    ) -> int:
        """Withdraw a decision's authority and close the effects waiting on it.

        A ready effect supersedes, unless ``failure`` names why it no longer
        stands: ``matching_changed`` closes it as ``stale`` with that failure,
        so Activity says Book matching changed (#1355, amendment 17). A plan a
        lost connection released supersedes either way.
        """
        if failure not in {None, "matching_changed"}:
            raise FieldEffectError("invalid_transition")
        row = self._connection.execute(
            "SELECT document,current FROM field_effect_authorities WHERE decision_id=?",
            (decision_id,),
        ).fetchone()
        if row is None:
            if required:
                raise FieldEffectError("authority")
            return 0
        if row[1] == 1:
            raw = json.loads(row[0])
            raw["current"] = False
            raw["updated_at"] = changed_at
            self._connection.execute(
                "UPDATE field_effect_authorities SET current=0,updated_at=?,document=? WHERE decision_id=?",
                (changed_at, canonical_effect_json(raw), decision_id),
            )
        rows = self._connection.execute(
            "SELECT document,state FROM field_effects WHERE rowid IN (SELECT rowid FROM field_effects WHERE decision_id=? "
            "UNION ALL SELECT rowid FROM field_effects WHERE "
            + _FIELD_EFFECT_COMPANION_DECISION_SQL
            + "=?) AND (state IN "
            + _FIELD_EFFECT_READY_STATES_SQL
            # A plan a lost connection released waits on this authority, so
            # it closes with it rather than reading as waiting (#1402).
            + " OR (state='stale' AND json_extract(document,'$.failure')='connection'))"
            + " ORDER BY rowid",
            (decision_id, decision_id),
        ).fetchall()
        for document, state in rows:
            closed, closed_failure = (
                ("stale", failure)
                if failure is not None and state != "stale"
                else ("superseded", "authority_superseded")
            )
            operation = FieldEffectOperation.from_json(document).transition(
                closed, at=changed_at, failure=closed_failure
            )
            self._update_field_effect(operation, state)
            self._record_field_effect_event(operation, closed, operation.updated_at)
            self._schedule_field_effect_cleanup(operation, changed_at)
        return len(rows)

    def _keep_sent_for_readback(
        self,
        operation: FieldEffectOperation,
        state: str,
        changed_at: int,
        *,
        withdraw_authority: bool = True,
    ) -> bool:
        """Keep a waiting plan whose request may have reached Audiobookshelf
        for read-back instead of closing it unread (#2566).

        A plan with an ``applying`` event moves to ``reconciling``
        (``restart_readback``) with its targeted read pending, keeping its
        attempt, claim token and history, as an upgrade run keeps one
        (ADR-0108, #2200). Its decision's authority, and its subtitle
        companion's, is then withdrawn, as the upgrade run withdraws every
        authority after its keep: its case never authorizes it again, so its
        read alone decides it, a lost connection keeps that read waiting, it
        is never sent again, and no other plan writes the field before that
        read settles. Where only the permission ended, the decision stands and
        keeps its authority, so a new permission can write a change that did
        not land (#2812). Whether it was kept.
        """
        if (
            self._connection.execute(
                "SELECT 1 FROM field_effect_events WHERE plan_id=? "
                "AND kind='applying' LIMIT 1",
                (operation.plan.plan_id,),
            ).fetchone()
            is None
        ):
            return False
        kept = operation.transition(
            "reconciling", at=changed_at, failure="restart_readback"
        )
        self._update_field_effect(kept, state)
        self._record_field_effect_event(kept, "reconciling", kept.updated_at)
        self._upsert_field_effect_action(
            kept, "targeted_read", "pending", 0, changed_at
        )
        for member in (kept.plan, kept.plan.subtitle_plan()):
            if member is not None and withdraw_authority:
                self._revoke_field_effect_authority_in_transaction(
                    member.authority.decision_id, changed_at, required=False
                )
        return True

    def _withdraw_automatic_cover_in_transaction(
        self, decision_id: str, changed_at: int
    ) -> None:
        """Withdraw an automatic cover choice that another comparison, a
        changed cover policy or a changed taste replaces.

        Its waiting write closes, unless its request may have reached
        Audiobookshelf: that one is read back, never closed unread, and the
        next choice's write waits for the read (#2329, #2566).
        """
        for document, state in self._connection.execute(
            "SELECT document,state FROM field_effects WHERE decision_id=? "
            "AND (state='retryable' OR (state='stale' "
            "AND json_extract(document,'$.failure')='connection')) ORDER BY rowid",
            (decision_id,),
        ).fetchall():
            waiting = FieldEffectOperation.from_json(document)
            # A keep's revocation may already have closed a later row of the
            # same decision.
            if self._connection.execute(
                "SELECT state FROM field_effects WHERE plan_id=?",
                (waiting.plan.plan_id,),
            ).fetchone() != (state,):
                continue
            self._keep_sent_for_readback(waiting, state, changed_at)
        self._revoke_field_effect_authority_in_transaction(
            decision_id, changed_at, required=False
        )

    def _supersede_waiting_consent_plans(
        self, connection: str, library: str, consent_id: str, changed_at: int
    ) -> int:
        """Supersede the waiting plans of a consent the caller's transaction
        retires, so a later grant's new plan never stands beside one (#1543)."""
        rows = self._connection.execute(
            # A plan waiting for its next try, or one a lost connection
            # released, waits on this consent, so it closes with it rather
            # than reading as waiting. The consent names one library, whose
            # effects the target index finds without walking every terminal
            # effect (#1402, #2812).
            "SELECT document,state FROM field_effects WHERE connection_name=? "
            "AND library_name=? AND (state='retryable' OR (state='stale' "
            "AND json_extract(document,'$.failure')='connection')) AND "
            "(json_extract(document,'$.plan.consent.consent_id')=? OR "
            "json_extract(document,'$.plan.subtitle_companion.consent.consent_id')=?) "
            "ORDER BY rowid",
            (connection, library, consent_id, consent_id),
        ).fetchall()
        for document, state in rows:
            self._close_plan_without_consent(document, state, changed_at)
        return len(rows)

    def _close_plan_without_consent(
        self, document: str, state: str, changed_at: int
    ) -> None:
        """Close a waiting plan whose consent ended, unless its request may have
        reached Audiobookshelf: that one is read back first (#2812)."""
        waiting = FieldEffectOperation.from_json(document)
        if self._keep_sent_for_readback(
            waiting, state, changed_at, withdraw_authority=False
        ):
            return
        operation = waiting.transition(
            "superseded", at=changed_at, failure="consent_revoked"
        )
        self._update_field_effect(operation, state)
        self._record_field_effect_event(operation, "superseded", operation.updated_at)
        self._schedule_field_effect_cleanup(operation, changed_at)

    def _supersede_retired_case_waiting_plans(
        self,
        retired: tuple[tuple[str, str, str, str], ...],
        reactivation: bool,
        changed_at: int,
    ) -> int:
        """Supersede the waiting plans of cases a policy activation retires.

        ``retired`` names each retired case with its work. A changed policy
        retires a case for good, so every plan waiting on it closes.
        ``reactivation`` means these cases return as themselves in their
        episode, as a same-policy reactivation's cohort does, so only a plan
        whose authority is a field automatic decision closes: an earlier
        generation's decision never authorizes again, while an owner's, a cover
        selection's or a description's does. A case an earlier activation
        retired and preparation never readmitted returns only as a new episode,
        so it passes without ``reactivation`` (#1657). A plan whose request
        may have reached Audiobookshelf is kept for its read-back instead,
        never sent again (#2566). The caller's transaction owns the outcome
        (#1599). The count is of the plans closed.
        """
        statement = (
            _RETIRED_CASE_WAITING_SQL
            + (_AUTOMATIC_DECISION_SQL if reactivation else "")
            + " ORDER BY rowid"
        )
        closed = 0
        for connection, library, work_id, review_case_id in retired:
            rows = self._connection.execute(
                statement, (connection, library, work_id, review_case_id)
            ).fetchall()
            for document, state in rows:
                waiting = FieldEffectOperation.from_json(document)
                # A keep's revocation may already have closed a later row of
                # the same decision.
                if self._connection.execute(
                    "SELECT state FROM field_effects WHERE plan_id=?",
                    (waiting.plan.plan_id,),
                ).fetchone() != (state,):
                    continue
                # One that may have reached Audiobookshelf is read back, never
                # closed unread (#2566).
                if self._keep_sent_for_readback(waiting, state, changed_at):
                    continue
                operation = waiting.transition(
                    "superseded", at=changed_at, failure="authority_superseded"
                )
                self._update_field_effect(operation, state)
                self._record_field_effect_event(
                    operation, "superseded", operation.updated_at
                )
                self._schedule_field_effect_cleanup(operation, changed_at)
                closed += 1
        return closed

    def _supersede_displaced_case_waiting_plans(
        self,
        connection: str,
        library: str,
        work_id: str,
        current_case_id: str | None,
        changed_at: int,
    ) -> int:
        """Supersede the waiting plans of cases preparation moved a work past.

        Preparation admits or retires the work in the caller's transaction and
        names the case it left the work on, or ``None`` when the work has none.
        A case other than that one can return only as a new episode, whose
        authority none of its plans carries, so every plan still waiting on
        such a case closes, whatever its origin. A plan on the current case,
        including one that returned as itself, keeps waiting (#1658).
        """
        rows = self._connection.execute(
            _DISPLACED_CASES_SQL, (connection, library, work_id, current_case_id)
        ).fetchall()
        return self._supersede_retired_case_waiting_plans(
            tuple(
                (connection, library, work_id, review_case_id)
                for (review_case_id,) in rows
            ),
            False,
            changed_at,
        )

    @local_operation
    def revoke_field_effect_consent(self, consent_id: str, changed_at: int) -> int:
        transaction = self._transaction("revoke_field_effect_consent")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT document FROM field_effect_consents WHERE consent_id=?",
                (consent_id,),
            ).fetchone()
            if row is None:
                raise FieldEffectError("consent")
            raw = json.loads(row[0])
            raw["current"] = False
            raw["updated_at"] = changed_at
            self._connection.execute(
                "UPDATE field_effect_consents SET current=0,updated_at=?,document=? WHERE consent_id=?",
                (changed_at, canonical_effect_json(raw), consent_id),
            )
            # The unary plus lets the planner use field_effects_ready and then
            # sort; a bare rowid order forces a full scan of every effect.
            rows = self._connection.execute(
                "SELECT document,state FROM field_effects WHERE (json_extract(document,'$.plan.consent.consent_id')=? OR json_extract(document,'$.plan.subtitle_companion.consent.consent_id')=?) AND state IN "
                + _FIELD_EFFECT_READY_STATES_SQL
                + " ORDER BY +rowid",
                (consent_id, consent_id),
            ).fetchall()
            for document, state in rows:
                self._close_plan_without_consent(document, state, changed_at)
            waiting = self._supersede_waiting_consent_plans(
                raw["consent"]["connection"],
                raw["consent"]["library"],
                consent_id,
                changed_at,
            )
            transaction.commit()
            return len(rows) + waiting
        except (
            sqlite3.Error,
            FieldEffectError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
        ) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def schedule_field_effect_reconciliation(
        self,
        plan_id: str,
        expected_state: str,
        changed_at: int,
        failure: str = "ambiguous",
    ) -> FieldEffectOperation:
        transaction = self._transaction("schedule_field_effect_reconciliation")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT document,state FROM field_effects WHERE plan_id=?", (plan_id,)
            ).fetchone()
            if row is None or row[1] != expected_state:
                raise FieldEffectError("transition_conflict")
            operation = FieldEffectOperation.from_json(row[0]).transition(
                "reconciling", at=changed_at, failure=failure
            )
            self._update_field_effect(operation, expected_state)
            self._record_field_effect_event(
                operation, "reconciling", operation.updated_at
            )
            self._upsert_field_effect_action(
                operation, "targeted_read", "pending", 0, changed_at
            )
            transaction.commit()
            return operation
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def complete_field_effect_reconciliation(
        self,
        plan_id: str,
        state: str,
        failure: str | None,
        changed_at: int,
        reevaluate: bool = False,
    ) -> FieldEffectOperation:
        transaction = self._transaction("complete_field_effect_reconciliation")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT document,state FROM field_effects WHERE plan_id=?", (plan_id,)
            ).fetchone()
            if row is None or row[1] != "reconciling":
                raise FieldEffectError("transition_conflict")
            operation = FieldEffectOperation.from_json(row[0]).transition(
                state, at=changed_at, failure=failure
            )
            self._update_field_effect(operation, "reconciling")
            self._record_field_effect_event(operation, state, operation.updated_at)
            self._forget_field_hold_steps(operation)
            self._retire_stale_cover_consideration(operation, state, changed_at)
            action = self._connection.execute(
                "SELECT attempt FROM field_effect_actions WHERE plan_id=? "
                "AND kind='targeted_read' AND state='claimed'",
                (plan_id,),
            ).fetchone()
            if action is None:
                raise FieldEffectError("action")
            self._upsert_field_effect_action(
                operation, "targeted_read", "completed", action[0], changed_at
            )
            if reevaluate:
                self._upsert_field_effect_action(
                    operation, "forward_reevaluation", "pending", 0, changed_at
                )
            self._schedule_field_effect_cleanup(operation, changed_at)
            transaction.commit()
            return operation
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def claim_next_field_effect_action(
        self, changed_at: int, plan_id: str | None = None
    ) -> dict[str, object] | None:
        transaction = self._transaction("claim_next_field_effect_action")
        try:
            transaction.begin()
            parameters: tuple[object, ...] = () if plan_id is None else (plan_id,)
            # A read-back waiting for its connection is not claimed until
            # the connection is observed again (#2200).
            where = (
                "action.state IN ('pending','claimed') AND NOT EXISTS "
                "(SELECT 1 FROM field_effects plan WHERE "
                "plan.plan_id=action.plan_id AND " + _READBACK_WAITING_SQL + ")"
            )
            if plan_id is not None:
                where += " AND action.plan_id=?"
            row = self._connection.execute(
                "SELECT action.action_id,action.plan_id,action.kind,action.state,"
                "action.attempt FROM field_effect_actions action "
                f"WHERE {where} ORDER BY CASE action.kind WHEN 'targeted_read' "
                "THEN 0 ELSE 1 END,action.updated_at,action.action_id LIMIT 1",
                parameters,
            ).fetchone()
            if row is None:
                transaction.commit()
                return None
            operation = self.get_field_effect(row[1])
            attempt = min(row[4] + (1 if row[3] == "pending" else 0), 3)
            self._upsert_field_effect_action(
                operation, row[2], "claimed", attempt, changed_at
            )
            transaction.commit()
            return {
                "action_id": row[0],
                "plan_id": row[1],
                "kind": row[2],
                "attempt": attempt,
            }
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def complete_forward_reevaluation(self, action_id: str, changed_at: int) -> None:
        transaction = self._transaction("complete_forward_reevaluation")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT plan_id,attempt FROM field_effect_actions "
                "WHERE action_id=? AND kind='forward_reevaluation' AND state='claimed'",
                (action_id,),
            ).fetchone()
            if row is None:
                raise FieldEffectError("action")
            operation = self.get_field_effect(row[0])
            self._upsert_field_effect_action(
                operation, "forward_reevaluation", "completed", row[1], changed_at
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
    def field_effect_cleanup_pending(self, plan_id: str) -> bool:
        row: tuple[object, ...] | None = self._connection.execute(
            "SELECT state FROM field_effect_cleanups WHERE plan_id=?", (plan_id,)
        ).fetchone()
        return row == ("pending",)

    @local_operation
    def pending_field_effect_cleanups(self, limit: int, now: int) -> tuple[str, ...]:
        """Each pending cleanup that is due: one with attempts left, or one
        that ran out of them `CLEANUP_RETRY_SECONDS` after its last failure,
        so it is tried again once a day for as long as it fails (#2211)."""
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or type(now) is not int
            or now < 0
        ):
            raise FieldEffectError("invalid_limit")
        return tuple(
            row[0]
            for row in self._connection.execute(
                "SELECT plan_id FROM field_effect_cleanups WHERE state='pending' "
                "AND (attempt<3 OR updated_at<=?) "
                "ORDER BY updated_at,plan_id LIMIT ?",
                (now - CLEANUP_RETRY_SECONDS, limit),
            ).fetchall()
        )

    @local_operation
    def pending_field_effect_plan_ids(
        self,
        limit: int,
        *,
        served: frozenset[tuple[str, str]] | None = None,
        interrupted: bool = False,
    ) -> tuple[str, ...]:
        """Writes a restart settles; `interrupted`, only those claimed or
        sent with no outcome recorded, which a failed pass can leave (#2623)."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise FieldEffectError("invalid_limit")
        unserved, parameters = _unserved_readback_sql(served)
        states = (
            "('claimed','applying')"
            if interrupted
            else "('claimed','applying','reconciling')"
        )
        return tuple(
            row[0]
            for row in self._connection.execute(
                "SELECT plan.plan_id FROM field_effects plan "
                "WHERE plan.state IN " + states + " "
                "AND NOT " + _READBACK_WAITING_SQL + " AND NOT " + unserved + " "
                "ORDER BY plan.updated_at,plan.plan_id LIMIT ?",
                (*parameters, limit),
            ).fetchall()
        )

    @local_operation
    def complete_field_effect_cleanup(self, plan_id: str, changed_at: int) -> None:
        transaction = self._transaction("complete_field_effect_cleanup")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT attempt FROM field_effect_cleanups WHERE plan_id=? AND state='pending'",
                (plan_id,),
            ).fetchone()
            if row is None:
                transaction.commit()
                return
            self._upsert_field_effect_cleanup(
                plan_id, "completed", min(row[0] + 1, 3), changed_at
            )
            transaction.commit()
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def fail_field_effect_cleanup(self, plan_id: str, changed_at: int) -> None:
        transaction = self._transaction("fail_field_effect_cleanup")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT attempt FROM field_effect_cleanups WHERE plan_id=? AND state='pending'",
                (plan_id,),
            ).fetchone()
            if row is None:
                raise FieldEffectError("cleanup")
            self._upsert_field_effect_cleanup(
                plan_id, "pending", min(row[0] + 1, 3), changed_at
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
    def set_field_effect_paused(self, paused: bool, changed_at: int) -> None:
        if type(paused) is not bool or type(changed_at) is not int or changed_at < 0:
            raise FieldEffectError("invalid_control")
        transaction = self._transaction("set_field_effect_paused")
        try:
            transaction.begin()
            self._connection.execute(
                "UPDATE field_effect_control SET paused=?,updated_at=? WHERE singleton=1",
                (int(paused), changed_at),
            )
            transaction.commit()
        except sqlite3.Error as error:
            transaction.rollback()
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def field_effect_paused(self) -> bool:
        try:
            return cast(
                "tuple[object, ...] | None",
                self._connection.execute(
                    "SELECT paused FROM field_effect_control WHERE singleton=1"
                ).fetchone(),
            ) == (1,)
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    def _upsert_field_effect_action(
        self,
        operation: FieldEffectOperation,
        kind: str,
        state: str,
        attempt: int,
        changed_at: int,
    ) -> None:
        action_id = (
            "effect_action_"
            + hashlib.sha256(f"{operation.plan.plan_id}:{kind}".encode()).hexdigest()
        )
        document = canonical_effect_json(
            {
                "action_id": action_id,
                "attempt": attempt,
                "kind": kind,
                "plan_id": operation.plan.plan_id,
                "schema_version": "field-effect-action-v1",
                "state": state,
                "updated_at": changed_at,
            }
        )
        self._connection.execute(
            "INSERT INTO field_effect_actions(action_id,plan_id,kind,state,attempt,updated_at,document) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(plan_id,kind) DO UPDATE SET "
            "state=excluded.state,attempt=excluded.attempt,updated_at=excluded.updated_at,document=excluded.document",
            (
                action_id,
                operation.plan.plan_id,
                kind,
                state,
                attempt,
                changed_at,
                document,
            ),
        )

    def _schedule_field_effect_cleanup(
        self, operation: FieldEffectOperation, changed_at: int
    ) -> None:
        # A cover waiting for its connection has nothing to clean up yet: its
        # re-plan resumes it with the same recovery copy (#1415).
        if (
            operation.plan.destination == "cover"
            and operation.state in {"verified", "stale", "superseded", "abandoned"}
            and (operation.state, operation.failure) != ("stale", "connection")
        ):
            self._upsert_field_effect_cleanup(
                operation.plan.plan_id, "pending", 0, changed_at
            )
            # An original kept for Put back stays only behind a verified write,
            # and only while that switch is on the bounded list.
            if operation.state != "verified":
                schedule_retained_cover_removal(
                    self._connection, operation.plan.plan_id, changed_at
                )
            else:
                release_unlisted_retained_covers(
                    self._connection, operation.plan.plan_id, changed_at
                )
                mark_preparation_work_fresh(
                    self._connection,
                    operation.plan.connection,
                    operation.plan.library,
                    operation.plan.work_id,
                )
                if operation.plan.authority.origin == "human":
                    release_put_back_retained_cover(
                        self._connection,
                        operation.plan.authority.decision_id,
                        changed_at,
                    )

    def _upsert_field_effect_cleanup(
        self, plan_id: str, state: str, attempt: int, changed_at: int
    ) -> None:
        document = canonical_effect_json(
            {
                "attempt": attempt,
                "plan_id": plan_id,
                "schema_version": "field-effect-cleanup-v1",
                "state": state,
                "updated_at": changed_at,
            }
        )
        self._connection.execute(
            "INSERT INTO field_effect_cleanups(plan_id,state,attempt,updated_at,document) "
            "VALUES(?,?,?,?,?) ON CONFLICT(plan_id) DO UPDATE SET "
            "state=excluded.state,attempt=excluded.attempt,updated_at=excluded.updated_at,document=excluded.document",
            (plan_id, state, attempt, changed_at, document),
        )

    def _update_field_effect(
        self, operation: FieldEffectOperation, expected_state: str
    ) -> None:
        cursor = self._connection.execute(
            "UPDATE field_effects SET state=?,attempt=?,updated_at=?,document=? WHERE plan_id=? AND state=?",
            (
                operation.state,
                operation.attempt,
                operation.updated_at,
                canonical_effect_json(operation.to_data()),
                operation.plan.plan_id,
                expected_state,
            ),
        )
        if cursor.rowcount != 1:
            raise FieldEffectError("transition_conflict")

    def _append_field_effect_event(
        self, operation: FieldEffectOperation, kind: str, occurred_at: int
    ) -> None:
        """Append one immutable field-effect event inside the caller's scope."""
        sequence = self._connection.execute(
            "SELECT count(*)+1 FROM field_effect_events WHERE plan_id=?",
            (operation.plan.plan_id,),
        ).fetchone()[0]
        content = {
            "schema_version": FIELD_EFFECT_EVENT_SCHEMA,
            "plan_id": operation.plan.plan_id,
            "decision_id": operation.plan.authority.decision_id,
            "origin": operation.plan.authority.origin,
            "destination": operation.plan.destination,
            "pre_value": operation.plan.pre_value,
            "desired_value": operation.plan.desired_value,
            "state": operation.state,
            "attempt": operation.attempt,
            "failure": operation.failure,
            "occurred_at": occurred_at,
            "kind": kind,
            "sequence": sequence,
        }
        if operation.plan.subtitle_companion is not None:
            content["schema_version"] = "field-effect-title-subtitle-event-v1"
            content["subtitle_companion"] = operation.plan.subtitle_companion.to_data()
        event_id = (
            "effect_event_"
            + hashlib.sha256(canonical_effect_json(content).encode()).hexdigest()
        )
        document = canonical_effect_json({**content, "event_id": event_id})
        self._connection.execute(
            "INSERT INTO field_effect_events(event_id,plan_id,sequence,kind,occurred_at,document) VALUES(?,?,?,?,?,?)",
            (event_id, operation.plan.plan_id, sequence, kind, occurred_at, document),
        )
