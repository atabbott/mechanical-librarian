"""Closed, origin-neutral field-effect plan and persisted state machine."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from typing import Final, Literal, Self, cast

from mechanical_librarian.domain.evidence_bounds import (
    EvidenceValueError,
    formatted_description_text,
    validate_formatted_description,
)
from mechanical_librarian.domain.metadata_report import MAX_DESCRIPTION_CHARACTERS
from mechanical_librarian.domain.validation import (
    FieldCheck,
    boolean,
    bounded_integer,
    closed_document,
    list_of,
    literal,
    matching,
    non_negative_integer,
    one_of,
    optional,
    prefixed_hex_identity,
    text,
    tuple_of,
)

FIELD_EFFECT_CONSENT_SCHEMA: Final = "field-effect-consent-v2"
# v2: a description plan carries the formatted copy it writes (#1995).
FIELD_EFFECT_PLAN_SCHEMA: Final = "field-effect-plan-v2"
FIELD_EFFECT_OPERATION_SCHEMA: Final = "field-effect-operation-v1"
FIELD_EFFECT_EVENT_SCHEMA: Final = "field-effect-event-v1"


class FieldEffectError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


SCALAR_DESTINATIONS = frozenset(
    {
        "title",
        "subtitle",
        "publishedYear",
        "publishedDate",
        "publisher",
        "description",
        "isbn",
        "asin",
        "language",
        "cover",
    }
)
LIST_DESTINATIONS = frozenset({"authors", "genres", "narrators", "tags"})
SERIES_DESTINATION = "series"
# The guarded envelope is the same sixteen book-media destinations on both
# media. A narrator cast joined it with F47, which earned audiobook write
# authority and extended ADR-0039's ebook envelope to book media (ADR-0071,
# #968); `explicit` joined it with F46a.
SUPPORTED_DESTINATIONS = (
    SCALAR_DESTINATIONS | LIST_DESTINATIONS | {SERIES_DESTINATION, "explicit"}
)
# Owner entry may empty exactly these fields, and a plan carries an empty
# desired value (`None`, distinct from a missing key) only for them and only
# under an owner's authority (ADR-0105). Title and authors are never emptied:
# identity admission and provider searches read them.
CLEARABLE_DESTINATIONS = frozenset({"subtitle", "publisher", "genres", "narrators"})
# The closed envelope of an owner's clear; it carries no value.
EMPTY_DECISION_KIND: Final = "empty"
TERMINAL_STATES = frozenset({"verified", "stale", "superseded", "abandoned"})
FIELD_EFFECT_FAILURES = frozenset(
    {
        None,
        "ambiguous",
        "authority",
        "authority_superseded",
        "backup",
        "capability",
        "circuit_open",
        "connection",
        "connection_exhausted",
        "consent",
        "consent_revoked",
        "cover_recovery",
        "cover_retention",
        "dependency",
        "matching_changed",
        "not_applied",
        "not_sent",
        "owner_abandoned",
        "readback",
        "restart_readback",
        "restore_unavailable",
        "retry_exhausted",
        "target_changed",
        "target_failure",
        "third_value",
    }
)
_STATES = frozenset(
    {
        "planned",
        "claimed",
        "applying",
        "reconciling",
        "retryable",
        "verified",
        "stale",
        "superseded",
        "abandoned",
    }
)
# A plan staled only because its connection was unavailable is planned again
# when the connection is next observed healthy, this many times per decision;
# the stale after the last is `connection_exhausted` and terminal (#1402).
CONNECTION_REPLAN_LIMIT = 3
# An answer the target adapter does not recognise holds that field on its
# connection, then lifts: an hour after the first such answer, twice as long
# after each further one, at most a day, and an hour again once a write to the
# field is verified (#2188). The step stops growing at the day.
FIELD_HOLD_FIRST_SECONDS = 3_600
FIELD_HOLD_LONGEST_SECONDS = 86_400
FIELD_HOLD_LAST_STEP = 6
# A write stopped on one of these is tried again on the hold curve above, one
# send per round, while its authority is current (#2245). Every guard runs
# again before the send; `authority` counts only while the ledger still holds
# the decision, so a newer decision or case is never retried over.
FIELD_EFFECT_RETRIED_FAILURES = frozenset(
    {
        "authority",
        "backup",
        "capability",
        "circuit_open",
        "connection_exhausted",
        "retry_exhausted",
    }
)
# After this many stops on a retried failure the write waits for the owner,
# who can try it once more from Activity (#2245).
FIELD_EFFECT_RETRY_ROUNDS = 12
# A plan's audit history is read whole, and at most this many events: Activity
# and its transitions refuse a longer one.
FIELD_EFFECT_HISTORY_LIMIT = 100
# The most events one more round can add: its retry, a claim, a send whose
# outcome is unknown, its read-back, a retry and its stop (6), and 3 for each
# of the 3 re-plans a lost connection may still take. A stopped write is tried
# again, automatically or at the owner's word, only while its history has room
# for that; one that has none waits for the field to be chosen again (#2245).
FIELD_EFFECT_ROUND_EVENTS = 15
# A cleanup, a write's own or a retained original's removal, that failed on
# each of its three attempts is tried again once this long after its last
# failure, for as long as it fails; a restart does not try it sooner (#2211).
CLEANUP_RETRY_SECONDS = 86_400
# A cover is never tried again (its recovery and cleanup rest on one send): a
# cover stopped on one of these waits to be chosen again, and counts at once
# as waiting on the owner (#2245). Not `authority`: a cover's authority fails
# on the owner's own choices (Suggest only, Automatic's pause or suspension),
# which ADR-0114 keeps out of the count.
FIELD_EFFECT_COVER_STOPPED_FAILURES = (
    FIELD_EFFECT_RETRIED_FAILURES - {"authority"}
) | {"cover_recovery", "cover_retention"}


def field_hold_seconds(step: int) -> int:
    """How long a field's hold lasts at `step` (1 for the first answer)."""
    if type(step) is not int or not 1 <= step <= FIELD_HOLD_LAST_STEP:
        raise FieldEffectError("invalid_suspension")
    return min(FIELD_HOLD_FIRST_SECONDS << (step - 1), FIELD_HOLD_LONGEST_SECONDS)


_TRANSITIONS = {
    "planned": frozenset({"claimed", "superseded", "stale", "abandoned"}),
    "claimed": frozenset({"applying", "reconciling", "retryable", "stale"}),
    "applying": frozenset({"verified", "reconciling", "retryable", "stale"}),
    "reconciling": frozenset({"verified", "retryable", "stale"}),
    # `verified` only from an unknown outcome a pre-read shows landed,
    # `superseded` only when its authority or consent is withdrawn (#1402),
    # and `reconciling` only to read back a write that may have been sent
    # (`restart_readback`): one an upgrade keeps (ADR-0108, #2200), or one
    # whose consent ended (#2812).
    "retryable": frozenset(
        {"claimed", "verified", "stale", "superseded", "abandoned", "reconciling"}
    ),
    # Only a connection stale, which waits on its authority and consent
    # (#1402), or is kept for its read-back across an upgrade (#2200), when
    # its case is retired (#2566) or when its consent ends (#2812).
    "stale": frozenset({"superseded", "reconciling"}),
}
_HEX = re.compile(r"[0-9a-f]{64}")
_IDENTITY = re.compile(r"[a-z][a-z0-9_-]{0,127}")
_ACTIVITY_TRANSITION_ID = matching(re.compile(r"effect_(?:event|plan)_[0-9a-f]{64}"))
_HEX_TEXT = matching(_HEX)
_IDENTITY_TEXT = matching(_IDENTITY)
_REVIEW_CASE_ID = prefixed_hex_identity("review_case_")
_DECISION_IDS = {
    "human": prefixed_hex_identity("human_decision_"),
    "automatic_policy": prefixed_hex_identity("automatic_decision_"),
}


def _utf8(minimum: int, maximum: int) -> FieldCheck:
    # Strict encoding on purpose: a lone surrogate raises UnicodeEncodeError
    # out of validate_effect_value, as it always has, rather than being refused.
    return lambda value: (
        text(value) and minimum <= len(cast(str, value).encode()) <= maximum
    )


# A report and an owner's entry take names of up to 512 code points, which are
# at most four bytes each, so every name either admits can be written (#2110).
_NAME = _utf8(1, 4 * 512)
# Each destination's value shape; every other destination carries text. A
# list or series also carries at least one member, checked beside the table.
_EFFECT_VALUES: dict[str, FieldCheck] = {
    "explicit": boolean,
    SERIES_DESTINATION: list_of(
        closed_document(name=_NAME, sequence=optional(_utf8(0, 128))), 32
    ),
    "cover": prefixed_hex_identity("cover_"),
    **dict.fromkeys(LIST_DESTINATIONS, list_of(_NAME, 128)),
}
_DECISION_KINDS = {
    "explicit": "boolean",
    SERIES_DESTINATION: "series",
    "cover": "cover",
    **dict.fromkeys(LIST_DESTINATIONS, "list"),
}
# The persisted consent's closed shape. Its constants are compared by equality
# rather than exact type, because from_data also takes undecoded values.
_CONSENT_DOCUMENT = closed_document(
    "connection",
    "consent_id",
    "destination",
    "envelope_identity",
    "granted_at",
    "library",
    schema_version=lambda value: value == FIELD_EFFECT_CONSENT_SCHEMA,
    action=lambda value: value == "apply_field",
)
_OPERATION_DOCUMENT = closed_document(
    "attempt",
    "claim_token",
    "failure",
    "plan",
    "state",
    "updated_at",
    schema_version=literal(FIELD_EFFECT_OPERATION_SCHEMA),
)


def valid_activity_transition_id(value: object) -> bool:
    """Accept one immutable field-effect event or stable plan identity."""
    return _ACTIVITY_TRANSITION_ID(value)


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def field_value_version(destination: str, value: object) -> str:
    """Bind optimistic currentness to one normalized destination, not an item."""
    normalized = None if value is None else validate_effect_value(destination, value)
    return hashlib.sha256(
        canonical_json(
            {
                "destination": destination,
                "value": normalized,
            }
        ).encode("utf-8")
    ).hexdigest()


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def _valid_service_token(value: object) -> bool:
    if type(value) is not str or not value.isprintable() or value.isspace():
        return False
    try:
        return 1 <= len(value.encode("utf-8")) <= 1024
    except UnicodeEncodeError:
        return False


def validate_effect_value(destination: str, value: object) -> object:
    """Validate and normalize the closed fake-service book-media value vocabulary."""
    if destination not in SUPPORTED_DESTINATIONS:
        raise FieldEffectError("unsupported_destination")
    if not _EFFECT_VALUES.get(destination, _utf8(1, 32768))(value) or value == []:
        raise FieldEffectError("invalid_value")
    if destination == SERIES_DESTINATION:
        series = cast("list[dict[str, object]]", value)
        return [{"name": item["name"], "sequence": item["sequence"]} for item in series]
    return list(cast("list[str]", value)) if destination in LIST_DESTINATIONS else value


def series_landed(sent: object, held: object) -> bool:
    """Whether the library holds the series a write sent (ADR-0119, decision 12).

    The service keeps its own order and, for a series another book already
    has, that book's capitals. So the series match in any order, by name
    ignoring case and by exact number, each one once.
    """

    def members(value: object) -> list[tuple[str, str]] | None:
        try:
            listed = validate_effect_value(SERIES_DESTINATION, value)
        except (FieldEffectError, UnicodeEncodeError):
            return None
        return sorted(
            (str(item["name"]).lower(), canonical_json(item["sequence"]))
            for item in cast("list[dict[str, object]]", listed)
        )

    written = members(sent)
    return written is not None and written == members(held)


def decision_value_kind(destination: str) -> str:
    """Name the envelope shape one destination's decided value is carried in."""
    return _DECISION_KINDS.get(destination, "text")


def project_decision_value(destination: str, value: object) -> object:
    """Convert the exact existing ProposalValue envelope to a target value.

    The owner's empty envelope converts to ``None`` on a clearable field.
    """
    if type(value) is not dict or set(value) != {"kind", "value"}:
        raise FieldEffectError("invalid_decision_value")
    if value["kind"] == EMPTY_DECISION_KIND:
        # An owner's clear projects to the empty target value (ADR-0105).
        if destination not in CLEARABLE_DESTINATIONS or value["value"] is not None:
            raise FieldEffectError("invalid_decision_value")
        return None
    if value["kind"] != decision_value_kind(destination):
        raise FieldEffectError("invalid_decision_value")
    return validate_effect_value(destination, value["value"])


@dataclass(frozen=True, slots=True)
class FieldEffectNoChange:
    """Immutable terminal fact of a decision with nothing to write: an
    automatic candidate equal to the current value, or an owner's accept of
    the value the case's latest write holds. It never authorizes a write."""

    decision_id: str
    review_case_id: str
    report_id: str
    connection: str
    library: str
    work_id: str
    destination: str
    target_fingerprint: str
    target_version: str
    origin: str
    occurred_at: int
    event_id: str

    @classmethod
    def create(
        cls,
        *,
        decision_id: str,
        review_case_id: str,
        report_id: str,
        connection: str,
        library: str,
        work_id: str,
        destination: str,
        target_fingerprint: str,
        target_version: str,
        occurred_at: int,
        origin: Literal["human", "automatic_policy"] = "automatic_policy",
    ) -> Self:
        if (
            origin not in {"human", "automatic_policy"}
            or not _DECISION_IDS[origin](decision_id)
            or not _REVIEW_CASE_ID(review_case_id)
            or not prefixed_hex_identity("report_")(report_id)
            or not all(map(_IDENTITY_TEXT, (connection, library)))
            or not _valid_service_token(work_id)
            or destination not in SUPPORTED_DESTINATIONS
            or not all(map(_HEX_TEXT, (target_fingerprint, target_version)))
            or not non_negative_integer(occurred_at)
        ):
            raise FieldEffectError("invalid_no_change")
        core = {
            "connection": connection,
            "decision_id": decision_id,
            "destination": destination,
            "library": library,
            "origin": origin,
            "report_id": report_id,
            "review_case_id": review_case_id,
            "target_fingerprint": target_fingerprint,
            "target_version": target_version,
            "work_id": work_id,
        }
        return cls(
            **core,
            occurred_at=occurred_at,
            event_id="field_effect_no_change_" + _digest(core),
        )


@dataclass(frozen=True, slots=True)
class EffectAuthority:
    decision_id: str
    review_case_id: str
    target_fingerprint: str
    source: Literal["persisted_review_case", "fake_service"]
    origin: Literal["human", "automatic_policy"]
    outcome: Literal["candidate"]
    policy_identity: str | None
    qualification_identity: str | None

    def __post_init__(self) -> None:
        # `str()` may raise on an arbitrary object, so it stays last.
        if (
            self.origin not in {"human", "automatic_policy"}
            or self.outcome != "candidate"
            or not _DECISION_IDS[self.origin](self.decision_id)
            or not _REVIEW_CASE_ID(self.review_case_id)
            or not _HEX_TEXT(self.target_fingerprint)
            or not one_of("persisted_review_case", "fake_service")(self.source)
            or (
                self.origin == "human"
                and (
                    self.policy_identity is not None
                    or self.qualification_identity is not None
                )
            )
            or (
                self.origin == "automatic_policy"
                and (
                    type(self.policy_identity) is not str
                    or _HEX.fullmatch(str(self.qualification_identity)) is None
                )
            )
        ):
            raise FieldEffectError("invalid_authority")


@dataclass(frozen=True, slots=True)
class EffectConsent:
    consent_id: str
    connection: str
    library: str
    destination: str
    action: Literal["apply_field"]
    envelope_identity: str
    granted_at: int

    @classmethod
    def create(
        cls,
        *,
        connection: str,
        library: str,
        destination: str,
        envelope_identity: str,
        granted_at: int,
    ) -> Self:
        if (
            not all(map(_IDENTITY_TEXT, (connection, library)))
            or destination not in SUPPORTED_DESTINATIONS
            or not _HEX_TEXT(envelope_identity)
            or not non_negative_integer(granted_at)
        ):
            raise FieldEffectError("invalid_consent")
        identity = _digest(
            {
                "action": "apply_field",
                "connection": connection,
                "destination": destination,
                "envelope_identity": envelope_identity,
                "granted_at": granted_at,
                "library": library,
            }
        )
        return cls(
            "effect_consent_" + identity,
            connection,
            library,
            destination,
            "apply_field",
            envelope_identity,
            granted_at,
        )

    def to_data(self) -> dict[str, object]:
        return {
            "action": self.action,
            "connection": self.connection,
            "consent_id": self.consent_id,
            "destination": self.destination,
            "envelope_identity": self.envelope_identity,
            "granted_at": self.granted_at,
            "library": self.library,
            "schema_version": FIELD_EFFECT_CONSENT_SCHEMA,
        }

    @classmethod
    def from_data(cls, raw: object) -> Self:
        # The table checks the type too; repeating it narrows `raw` for mypy.
        if type(raw) is not dict or not _CONSENT_DOCUMENT(raw):
            raise FieldEffectError("invalid_consent")
        value = cls.create(
            connection=raw["connection"],
            library=raw["library"],
            destination=raw["destination"],
            envelope_identity=raw["envelope_identity"],
            granted_at=raw["granted_at"],
        )
        if value.consent_id != raw["consent_id"]:
            raise FieldEffectError("invalid_consent")
        return value


@dataclass(frozen=True, slots=True)
class SubtitleCompanion:
    bundle_id: str
    pre_value: object
    desired_value: str
    target_version: str
    dependency_digests: tuple[str, ...]
    authority: EffectAuthority
    consent: EffectConsent
    capability_digest: str

    def to_data(self) -> dict[str, object]:
        return {
            "bundle_id": self.bundle_id,
            "pre_value": self.pre_value,
            "desired_value": self.desired_value,
            "target_version": self.target_version,
            "dependency_digests": list(self.dependency_digests),
            "authority": authority_to_data(self.authority),
            "consent": self.consent.to_data(),
            "capability_digest": self.capability_digest,
        }

    @classmethod
    def from_data(cls, raw: object) -> Self:
        if type(raw) is not dict or set(raw) != {
            "bundle_id",
            "pre_value",
            "desired_value",
            "target_version",
            "dependency_digests",
            "authority",
            "consent",
            "capability_digest",
        }:
            raise FieldEffectError("invalid_plan")
        return cls(
            raw["bundle_id"],
            raw["pre_value"],
            raw["desired_value"],
            raw["target_version"],
            tuple(raw["dependency_digests"]),
            EffectAuthority(**raw["authority"]),
            EffectConsent.from_data(raw["consent"]),
            raw["capability_digest"],
        )


@dataclass(frozen=True, slots=True)
class FieldEffectPlan:
    plan_id: str
    connection: str
    library: str
    work_id: str
    destination: str
    target_fingerprint: str
    pre_value: object
    desired_value: object
    target_version: str
    dependency_digests: tuple[str, ...]
    authority: EffectAuthority
    consent: EffectConsent
    capability_digest: str
    idempotency_key: str
    created_at: int
    subtitle_companion: SubtitleCompanion | None = None
    # What a description write sends in place of its visible text: the
    # formatted copy of exactly `desired_value` (#1995, ADR-0107). Every
    # comparison still reads `desired_value`.
    desired_form: str | None = None

    @classmethod
    def create(
        cls,
        *,
        connection: str,
        library: str,
        work_id: str,
        destination: str,
        pre_value: object,
        desired_value: object,
        target_fingerprint: str,
        target_version: str,
        dependency_digests: tuple[str, ...],
        authority: EffectAuthority,
        consent: EffectConsent,
        capability_digest: str,
        created_at: int,
        subtitle_companion: SubtitleCompanion | None = None,
        desired_form: str | None = None,
    ) -> Self:
        if not all(map(_IDENTITY_TEXT, (connection, library))):
            raise FieldEffectError("invalid_identity")
        if not all(map(_valid_service_token, (work_id, target_version))):
            raise FieldEffectError("invalid_service_token")
        if not non_negative_integer(created_at):
            raise FieldEffectError("invalid_time")
        desired = (
            None
            if desired_value is None
            and destination in CLEARABLE_DESTINATIONS
            and authority.origin == "human"
            else validate_effect_value(destination, desired_value)
        )
        if pre_value is not None:
            validate_effect_value(destination, pre_value)
        if desired_form is not None:
            if destination != "description" or desired is None:
                raise FieldEffectError("invalid_value")
            validate_effect_value(destination, desired_form)
            try:
                copy = validate_formatted_description(
                    desired_form, "desired form", MAX_DESCRIPTION_CHARACTERS
                )
            except EvidenceValueError as error:
                raise FieldEffectError("invalid_value") from error
            if formatted_description_text(copy) != desired:
                raise FieldEffectError("invalid_value")
        if (
            _HEX.fullmatch(target_fingerprint) is None
            or target_fingerprint != authority.target_fingerprint
            or (
                consent.connection,
                consent.library,
                consent.destination,
                consent.action,
            )
            != (connection, library, destination, "apply_field")
        ):
            raise FieldEffectError("invalid_binding")
        if (
            _HEX.fullmatch(capability_digest) is None
            or not dependency_digests
            or any(_HEX.fullmatch(v) is None for v in dependency_digests)
        ):
            raise FieldEffectError("invalid_dependency")
        if subtitle_companion is not None:
            companion = subtitle_companion
            if (
                type(companion) is not SubtitleCompanion
                or destination != "title"
                or authority.origin != "automatic_policy"
                or companion.authority.origin != "automatic_policy"
                or authority.source != "persisted_review_case"
                or companion.authority.source != authority.source
                or companion.authority.review_case_id != authority.review_case_id
                or companion.authority.target_fingerprint != target_fingerprint
                or companion.authority.decision_id == authority.decision_id
                or not prefixed_hex_identity("automatic_bundle_")(companion.bundle_id)
            ):
                raise FieldEffectError("invalid_binding")
            # Validate the fixed companion through the ordinary scalar vocabulary.
            cls.create(
                connection=connection,
                library=library,
                work_id=work_id,
                destination="subtitle",
                pre_value=companion.pre_value,
                desired_value=companion.desired_value,
                target_fingerprint=target_fingerprint,
                target_version=companion.target_version,
                dependency_digests=companion.dependency_digests,
                authority=companion.authority,
                consent=companion.consent,
                capability_digest=companion.capability_digest,
                created_at=created_at,
            )
        core = {
            "authority": authority_to_data(authority),
            "capability_digest": capability_digest,
            "connection": connection,
            "dependency_digests": list(dependency_digests),
            "destination": destination,
            "desired_value": desired,
            "library": library,
            "pre_value": pre_value,
            "target_fingerprint": target_fingerprint,
            "target_version": target_version,
            "work_id": work_id,
            "consent": consent.to_data(),
        }
        if subtitle_companion is not None:
            core["subtitle_companion"] = subtitle_companion.to_data()
        if destination == "description":
            core["desired_form"] = desired_form
        if len(canonical_json(core).encode()) > 120_000:
            raise FieldEffectError("plan_too_large")
        identity = _digest(core)
        return cls(
            "effect_plan_" + identity,
            connection,
            library,
            work_id,
            destination,
            target_fingerprint,
            pre_value,
            desired,
            target_version,
            dependency_digests,
            authority,
            consent,
            capability_digest,
            "effect_" + identity,
            created_at,
            subtitle_companion,
            desired_form,
        )

    def subtitle_plan(self) -> FieldEffectPlan | None:
        """Transient scalar view for existing field-local guards; never scheduled."""
        companion = self.subtitle_companion
        if companion is None:
            return None
        return FieldEffectPlan.create(
            connection=self.connection,
            library=self.library,
            work_id=self.work_id,
            destination="subtitle",
            pre_value=companion.pre_value,
            desired_value=companion.desired_value,
            target_fingerprint=self.target_fingerprint,
            target_version=companion.target_version,
            dependency_digests=companion.dependency_digests,
            authority=companion.authority,
            consent=companion.consent,
            capability_digest=companion.capability_digest,
            created_at=self.created_at,
        )

    def to_data(self) -> dict[str, object]:
        return {
            **(
                {"subtitle_companion": self.subtitle_companion.to_data()}
                if self.subtitle_companion is not None
                else {}
            ),
            "schema_version": "field-effect-title-subtitle-plan-v1"
            if self.subtitle_companion is not None
            else FIELD_EFFECT_PLAN_SCHEMA,
            "plan_id": self.plan_id,
            "connection": self.connection,
            "library": self.library,
            "work_id": self.work_id,
            "destination": self.destination,
            "target_fingerprint": self.target_fingerprint,
            "pre_value": self.pre_value,
            "desired_value": self.desired_value,
            "target_version": self.target_version,
            "dependency_digests": list(self.dependency_digests),
            "authority": authority_to_data(self.authority),
            "consent": self.consent.to_data(),
            "capability_digest": self.capability_digest,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at,
            **(
                {"desired_form": self.desired_form}
                if self.destination == "description"
                else {}
            ),
        }

    def to_json(self) -> str:
        return canonical_json(self.to_data())

    @classmethod
    def from_data(cls, raw: object) -> Self:
        try:
            keys = {
                "authority",
                "capability_digest",
                "connection",
                "consent",
                "created_at",
                "dependency_digests",
                "desired_value",
                "destination",
                "idempotency_key",
                "library",
                "plan_id",
                "pre_value",
                "schema_version",
                "target_fingerprint",
                "target_version",
                "work_id",
            }
            paired = (
                type(raw) is dict
                and raw.get("schema_version") == "field-effect-title-subtitle-plan-v1"
            )
            if paired:
                keys.add("subtitle_companion")
            if type(raw) is dict and raw.get("destination") == "description":
                keys.add("desired_form")
            if (
                type(raw) is not dict
                or set(raw) != keys
                or raw.get("schema_version")
                != (
                    "field-effect-title-subtitle-plan-v1"
                    if paired
                    else FIELD_EFFECT_PLAN_SCHEMA
                )
            ):
                raise FieldEffectError("invalid_plan")
            authority_raw = raw["authority"]
            if type(authority_raw) is not dict:
                raise FieldEffectError("invalid_plan")
            authority = EffectAuthority(
                **{name: authority_raw[name] for name in EffectAuthority.__slots__}
            )
            if set(authority_raw) != set(authority_to_data(authority)):
                raise FieldEffectError("invalid_plan")
            consent = EffectConsent.from_data(raw["consent"])
            value = cls.create(
                connection=raw["connection"],
                library=raw["library"],
                work_id=raw["work_id"],
                destination=raw["destination"],
                pre_value=raw["pre_value"],
                desired_value=raw["desired_value"],
                target_fingerprint=raw["target_fingerprint"],
                target_version=raw["target_version"],
                dependency_digests=tuple(raw["dependency_digests"]),
                authority=authority,
                consent=consent,
                capability_digest=raw["capability_digest"],
                created_at=raw["created_at"],
                subtitle_companion=SubtitleCompanion.from_data(
                    raw["subtitle_companion"]
                )
                if paired
                else None,
                desired_form=raw.get("desired_form"),
            )
            if (
                value.plan_id != raw["plan_id"]
                or value.idempotency_key != raw["idempotency_key"]
            ):
                raise FieldEffectError("invalid_plan")
            return value
        except (KeyError, TypeError, ValueError) as error:
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("invalid_plan") from error


@dataclass(frozen=True, slots=True)
class FieldEffectOperation:
    plan: FieldEffectPlan
    state: str = "planned"
    attempt: int = 0
    updated_at: int = 0
    failure: str | None = None
    claim_token: str | None = None
    affected_review_case_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            self.state not in _STATES
            or not bounded_integer(0, 3)(self.attempt)
            or not non_negative_integer(self.updated_at)
            or self.failure not in FIELD_EFFECT_FAILURES
            or not optional(_HEX_TEXT)(self.claim_token)
            or not tuple_of(text)(self.affected_review_case_ids)
            or self.affected_review_case_ids
            != tuple(sorted(set(self.affected_review_case_ids)))
        ):
            raise FieldEffectError("invalid_state")
        if (
            self.state in {"claimed", "applying", "reconciling"}
            and self.claim_token is None
        ):
            raise FieldEffectError("invalid_claim")

    def transition(
        self,
        state: str,
        *,
        at: int,
        failure: str | None = None,
        claim_token: str | None = None,
    ) -> Self:
        if (
            state not in _TRANSITIONS.get(self.state, ())
            or (
                (self.state, state) == ("retryable", "verified")
                and self.failure != "target_failure"
            )
            or (
                (self.state, state)
                in {("retryable", "superseded"), ("stale", "superseded")}
                and failure not in {"authority_superseded", "consent_revoked"}
            )
            or (
                self.state in {"retryable", "stale"}
                and state == "reconciling"
                and failure != "restart_readback"
            )
            or (self.state == "stale" and self.failure != "connection")
            or type(at) is not int
            or at < 0
        ):
            raise FieldEffectError("invalid_transition")
        token = self.claim_token if claim_token is None else claim_token
        attempt = self.attempt + (1 if state == "claimed" else 0)
        # A wall clock stepped back mid-write must not strand the plan, so the
        # transition keeps the later time. A replayed or out-of-order
        # transition is refused by the state rules above, never by time (#1386).
        return replace(
            self,
            state=state,
            updated_at=max(at, self.updated_at),
            failure=failure,
            claim_token=token,
            attempt=attempt,
        )

    def to_data(self) -> dict[str, object]:
        return {
            "schema_version": FIELD_EFFECT_OPERATION_SCHEMA,
            "plan": self.plan.to_data(),
            "state": self.state,
            "attempt": self.attempt,
            "updated_at": self.updated_at,
            "failure": self.failure,
            "claim_token": self.claim_token,
        }

    @classmethod
    def from_json(cls, document: str) -> Self:
        try:
            raw = json.loads(document)
            if not _OPERATION_DOCUMENT(raw):
                raise FieldEffectError("invalid_operation")
            return cls(
                FieldEffectPlan.from_data(raw["plan"]),
                raw["state"],
                raw["attempt"],
                raw["updated_at"],
                raw["failure"],
                raw["claim_token"],
            )
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("invalid_operation") from error


def authority_to_data(value: EffectAuthority) -> dict[str, object]:
    return {
        "decision_id": value.decision_id,
        "review_case_id": value.review_case_id,
        "target_fingerprint": value.target_fingerprint,
        "source": value.source,
        "origin": value.origin,
        "outcome": value.outcome,
        "policy_identity": value.policy_identity,
        "qualification_identity": value.qualification_identity,
    }
