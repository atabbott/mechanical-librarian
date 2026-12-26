"""Immutable, undecided production review cases derived from ProposalSets."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import InitVar, dataclass, field
from typing import NoReturn, Self, cast

from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetFacts,
)
from mechanical_librarian.domain.proposal_set import (
    EVIDENCE_LED_TITLE_REASON,
    MEDIA_KINDS,
    BibliographicSelectionKind,
    ProposalOutcome,
    ProposalSet,
    ProposalValueError,
    proposal_alternative_from_data,
)

# v3: a description target field carries its formatted copy (#1995).
REVIEW_CASE_SCHEMA = "review-case-v3"
REVIEW_ADMISSION_SCHEMA = "review-admission-v1"
_CASE_ID = re.compile(r"^review_case_[0-9a-f]{64}$")
_PROPOSAL_SET_ID = re.compile(r"^proposal_set_[0-9a-f]{64}$")
_REPORT_ID = re.compile(r"^report_[0-9a-f]{64}$")
_ADMISSION_STATUS = frozenset(
    {"admitted", "replayed", "superseded", "no_case", "retired", "stale"}
)
_ADMISSION_FAILURE = frozenset(
    {"invalid", "incompatible", "currentness", "persistence"}
)
_TRANSITION_KIND = frozenset(
    {"admitted", "superseded", "no_case", "retired", "tombstoned"}
)
MAX_REVIEW_CASE_BYTES = 2_097_152
# A work written within this many seconds keeps its case when a scan finds
# nothing to decide, so the owner can still go back on the write (#1523).
KEPT_CASE_SECONDS = 2_592_000
# A case's level offer (#1355, S10): which manual fields a wider Book matching
# level substitutes, and with which level alternatives. It is stored beside
# the case, never in it, so case ids and documents do not move.
LEVEL_OFFER_SCHEMA = "review-case-level-offer-v2"
MAX_LEVEL_OFFER_BYTES = 2_097_152
WIDER_WORK_IDENTITY_LEVELS = frozenset({"title_and_creator_exact", "title_and_creator"})
LEVEL_COMBINATION_DESTINATIONS = (
    TargetDestination.TITLE.value,
    TargetDestination.SUBTITLE.value,
    TargetDestination.SERIES.value,
)
_LEVEL_PROPOSAL_SET_ID = re.compile(r"^level_proposal_set_[0-9a-f]{64}$")


class ReviewCaseValueError(ValueError):
    """A review case is outside the closed production-admission contract."""


def proposal_media_kind(proposal_document: str) -> str:
    """Read what one proposal document was formed for.

    Every surface that could act on a decision has to be able to ask what it is
    acting on, and some of them hold the proposal document rather than the case
    object. One reader answers for all of them (#966).
    """
    try:
        kind = json.loads(proposal_document)["media_kind"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise ReviewCaseValueError("review case proposal is invalid") from error
    if kind not in MEDIA_KINDS:
        raise ReviewCaseValueError("review case proposal is invalid")
    return cast("str", kind)


def review_proposals(
    proposal_set_id: str,
    proposal_document: str,
    results: tuple[dict[str, object], ...] | list[dict[str, object]],
) -> tuple[dict[str, object], ...]:
    """Project case proposals without reconstructing their report or evaluator."""
    try:
        proposal = ProposalSet.from_json(proposal_document)
    except ProposalValueError as error:
        raise ReviewCaseValueError("review case proposal is invalid") from error
    return _review_proposals(proposal_set_id, proposal, results)


def _review_proposals(
    proposal_set_id: str,
    proposal: ProposalSet,
    results: tuple[dict[str, object], ...] | list[dict[str, object]],
) -> tuple[dict[str, object], ...]:
    if proposal.proposal_set_id != proposal_set_id or tuple(
        result.to_data() for result in proposal.results
    ) != tuple(results):
        raise ReviewCaseValueError("review case proposal is invalid")
    result_set_id = proposal.results_set_id()
    return tuple(
        _review_proposal(result, manual_required, result_set_id)
        for result, manual_required in zip(
            results, proposal_manual_requirements(results), strict=True
        )
    )


def _review_proposal(
    result: dict[str, object], manual_required: bool, result_set_id: str
) -> dict[str, object]:
    return {
        "destination": result["destination"],
        "manual_required": manual_required,
        "proposal_id": "review_proposal_"
        + hashlib.sha256(
            _canonical(
                {
                    "destination": result["destination"],
                    "proposal_set_id": result_set_id,
                    "result": result,
                }
            ).encode("utf-8")
        ).hexdigest(),
        "result": _thaw_json_object(result),
    }


def proposal_manual_requirements(
    results: tuple[dict[str, object], ...] | list[dict[str, object]],
) -> tuple[bool, ...]:
    """Whether each result, in order, is the owner's to settle by hand."""
    bibliographic_destinations = {
        TargetDestination.TITLE.value,
        TargetDestination.SUBTITLE.value,
        TargetDestination.SERIES.value,
    }
    manual_destinations = (
        bibliographic_destinations
        if any(
            result["destination"] in bibliographic_destinations
            and result["reasons"] == ["no_safe_bibliographic_combination"]
            for result in results
        )
        else set()
    )
    return tuple(
        result["destination"] in manual_destinations
        and result["reasons"] != [EVIDENCE_LED_TITLE_REASON]
        for result in results
    )


class ReviewAdmissionStaleError(RuntimeError):
    """The exact ProposalSet lost currentness before atomic admission."""


class ReviewAdmissionIncompatibleError(RuntimeError):
    """The ProposalSet is not the exact evaluator output for its report."""


class _FrozenJsonDict(dict[str, object]):
    """A JSON-object value that preserves dict equality and serialization."""

    def _reject_mutation(self, *args: object, **kwargs: object) -> NoReturn:
        raise TypeError("review case content is immutable")

    __delitem__ = _reject_mutation
    __ior__ = _reject_mutation
    __setitem__ = _reject_mutation
    clear = _reject_mutation
    pop = _reject_mutation
    popitem = _reject_mutation
    setdefault = _reject_mutation
    update = _reject_mutation


class _FrozenJsonList(list[object]):
    """A JSON-array value that preserves list equality and serialization."""

    def _reject_mutation(self, *args: object, **kwargs: object) -> NoReturn:
        raise TypeError("review case content is immutable")

    __delitem__ = _reject_mutation
    __iadd__ = _reject_mutation
    __imul__ = _reject_mutation
    __setitem__ = _reject_mutation
    append = _reject_mutation
    clear = _reject_mutation
    extend = _reject_mutation
    insert = _reject_mutation
    pop = _reject_mutation
    remove = _reject_mutation
    reverse = _reject_mutation
    sort = _reject_mutation


def _freeze_json(value: object) -> object:
    if type(value) is dict:
        return _FrozenJsonDict({key: _freeze_json(item) for key, item in value.items()})
    if type(value) is list:
        return _FrozenJsonList([_freeze_json(item) for item in value])
    return value


def _freeze_json_object(value: dict[str, object]) -> dict[str, object]:
    return _FrozenJsonDict({key: _freeze_json(item) for key, item in value.items()})


def _thaw_json(value: object) -> object:
    if isinstance(value, dict):
        return {key: _thaw_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw_json(item) for item in value]
    return value


def _thaw_json_object(value: dict[str, object]) -> dict[str, object]:
    return {key: _thaw_json(item) for key, item in value.items()}


@dataclass(frozen=True, slots=True)
class ReviewAdmissionResult:
    """Closed canonical outcome of one review-admission attempt."""

    status: str
    review_case_id: str | None
    schema_version: str = REVIEW_ADMISSION_SCHEMA

    def __post_init__(self) -> None:
        if (
            self.status not in _ADMISSION_STATUS
            or self.schema_version != REVIEW_ADMISSION_SCHEMA
        ):
            raise ReviewCaseValueError("review admission result is invalid")
        if (
            self.review_case_id is not None
            and _CASE_ID.fullmatch(self.review_case_id) is None
        ):
            raise ReviewCaseValueError("review admission result is invalid")
        if (self.status in {"admitted", "replayed", "superseded"}) != (
            self.review_case_id is not None
        ):
            raise ReviewCaseValueError("review admission result is invalid")

    def to_json(self) -> str:
        return _canonical(
            {
                "review_case_id": self.review_case_id,
                "schema_version": self.schema_version,
                "status": self.status,
            }
        )

    @classmethod
    def from_json(cls, serialized: str) -> Self:
        try:
            raw = json.loads(serialized, object_pairs_hook=_unique_object)
            if type(raw) is not dict or set(raw) != {
                "review_case_id",
                "schema_version",
                "status",
            }:
                raise ValueError
            value = cls(raw["status"], raw["review_case_id"], raw["schema_version"])
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ReviewCaseValueError("review admission result is invalid") from error
        if value.to_json() != serialized:
            raise ReviewCaseValueError("review admission result is not canonical")
        return value


@dataclass(frozen=True, slots=True)
class ReviewAdmissionFailure:
    """Closed redacted failure result for untrusted admission failures."""

    code: str
    schema_version: str = "review-admission-failure-v1"

    def __post_init__(self) -> None:
        if (
            self.code not in _ADMISSION_FAILURE
            or self.schema_version != "review-admission-failure-v1"
        ):
            raise ReviewCaseValueError("review admission failure is invalid")

    def to_json(self) -> str:
        return _canonical({"code": self.code, "schema_version": self.schema_version})


@dataclass(frozen=True, slots=True)
class ReviewTransition:
    """Immutable attributed lineage checkpoint transition."""

    connection: str
    library: str
    item: str
    checkpoint: int
    proposal_set_id: str
    report_id: str
    kind: str
    from_review_case_id: str | None
    to_review_case_id: str | None
    reason: str
    actor: str = "review-admission-v1"

    def __post_init__(self) -> None:
        if (
            type(self.checkpoint) is not int
            or self.checkpoint < 1
            or self.actor
            not in {
                "review-admission-v1",
                "review-preparation-v1",
                "policy-activation-v1",
            }
            or self.kind not in _TRANSITION_KIND
            or self.reason
            not in {
                "actionable",
                "recent_write",
                "nonactionable",
                "absent",
                "ineligible",
                "unidentified",
                "policy_changed",
            }
            or type(self.proposal_set_id) is not str
            or _PROPOSAL_SET_ID.fullmatch(self.proposal_set_id) is None
            or type(self.report_id) is not str
            or _REPORT_ID.fullmatch(self.report_id) is None
            or any(
                type(value) is not str or not value
                for value in (self.connection, self.library, self.item)
            )
            or any(
                value is not None
                and (type(value) is not str or _CASE_ID.fullmatch(value) is None)
                for value in (
                    self.from_review_case_id,
                    self.to_review_case_id,
                )
            )
        ):
            raise ReviewCaseValueError("review transition is invalid")
        if self.kind in {"admitted", "superseded"} and (
            self.to_review_case_id is None
            or self.reason not in {"actionable", "recent_write"}
        ):
            raise ReviewCaseValueError("review transition is invalid")
        if self.kind == "no_case" and (
            self.to_review_case_id is not None or self.reason != "nonactionable"
        ):
            raise ReviewCaseValueError("review transition is invalid")
        if self.kind == "retired" and (
            self.to_review_case_id is not None
            or (self.actor == "review-admission-v1" and self.reason != "nonactionable")
            or (
                self.actor == "review-preparation-v1"
                and (
                    self.reason not in {"ineligible", "unidentified"}
                    or self.from_review_case_id is None
                )
            )
            or (
                self.actor == "policy-activation-v1"
                and (
                    self.reason != "policy_changed" or self.from_review_case_id is None
                )
            )
        ):
            raise ReviewCaseValueError("review transition is invalid")
        if self.kind == "tombstoned" and (
            self.actor != "review-preparation-v1"
            or self.reason != "absent"
            or self.from_review_case_id is None
            or self.to_review_case_id is not None
        ):
            raise ReviewCaseValueError("review transition is invalid")
        if (
            self.kind not in {"tombstoned", "retired"}
            and self.actor != "review-admission-v1"
        ):
            raise ReviewCaseValueError("review transition is invalid")
        if self.actor == "review-admission-v1" and (
            (self.kind in {"admitted", "no_case"}) != (self.from_review_case_id is None)
        ):
            raise ReviewCaseValueError("review transition is invalid")

    @property
    def transition_id(self) -> str:
        return (
            "review_transition_"
            + hashlib.sha256(_canonical(self.to_data()).encode("utf-8")).hexdigest()
        )

    def to_data(self) -> dict[str, object]:
        return {
            "actor": self.actor,
            "checkpoint": self.checkpoint,
            "connection": self.connection,
            "from_review_case_id": self.from_review_case_id,
            "item": self.item,
            "kind": self.kind,
            "library": self.library,
            "proposal_set_id": self.proposal_set_id,
            "reason": self.reason,
            "report_id": self.report_id,
            "to_review_case_id": self.to_review_case_id,
        }

    def to_json(self) -> str:
        return _canonical(self.to_data())


@dataclass(frozen=True, slots=True)
class ReviewCase:
    review_case_id: str
    proposal_set_id: str
    report_id: str
    _target: dict[str, object] = field(repr=False)
    target_fingerprint: str
    file_identity: str
    _results: tuple[dict[str, object], ...] = field(repr=False)
    _relationships: dict[str, object] = field(repr=False)
    proposal_document: str
    disposition: str = "undecided"
    schema_version: str = REVIEW_CASE_SCHEMA
    # What ``proposal_document`` validated as, so proposals need no reparse.
    _proposal: ProposalSet = field(init=False, repr=False, compare=False)
    # The target facts and canonical text its reader has just taken from these
    # exact values.
    read: InitVar[tuple[TargetFacts, str] | None] = None

    def __post_init__(self, read: tuple[TargetFacts, str] | None) -> None:
        if (
            _CASE_ID.fullmatch(self.review_case_id) is None
            or self.schema_version != REVIEW_CASE_SCHEMA
            or self.disposition != "undecided"
            or len(self._results) != len(TargetDestination)
            or not isinstance(self._target, dict)
            or not isinstance(self._relationships, dict)
        ):
            raise ReviewCaseValueError("review case is invalid")
        try:
            proposal = ProposalSet.from_json(self.proposal_document)
            target = (
                TargetFacts.from_data(_thaw_json_object(self._target))
                if read is None
                else read[0]
            )
        except Exception as error:
            raise ReviewCaseValueError("review case proposal is invalid") from error
        target_fields = {value.destination: value for value in target.fields}
        if (
            proposal.proposal_set_id != self.proposal_set_id
            or proposal.report_id != self.report_id
            or proposal.target_fingerprint != self.target_fingerprint
            or tuple(value.to_data() for value in proposal.results) != self._results
            or proposal.relationship_data() != self._relationships
            or target.fingerprint != self.target_fingerprint
            or any(
                selection.target_field_fingerprint
                != hashlib.sha256(
                    _canonical(target_fields[selection.destination].to_data()).encode(
                        "utf-8"
                    )
                ).hexdigest()
                for combination in proposal.bibliographic_combinations
                for selection in combination.selections
                if selection.alternative_id is None
            )
        ):
            raise ReviewCaseValueError("review case proposal is invalid")
        if self.review_case_id != _case_identity(
            self.to_json() if read is None else read[1]
        ):
            raise ReviewCaseValueError("review case identity is inconsistent")
        object.__setattr__(self, "_target", _freeze_json_object(self._target))
        object.__setattr__(
            self,
            "_results",
            tuple(_freeze_json_object(value) for value in self._results),
        )
        object.__setattr__(
            self,
            "_relationships",
            _freeze_json_object(self._relationships),
        )
        object.__setattr__(self, "_proposal", proposal)

    @classmethod
    def create(cls, proposal_set: ProposalSet, report: MetadataReport) -> Self:
        if type(proposal_set) is not ProposalSet or type(report) is not MetadataReport:
            raise ReviewCaseValueError("review case input is invalid")
        if (
            proposal_set.report_id != report.report_id
            or proposal_set.target_fingerprint != report.target.fingerprint
        ):
            raise ReviewCaseValueError("review case binding is invalid")
        results = tuple(value.to_data() for value in proposal_set.results)
        return cls._identified(
            proposal_set.proposal_set_id,
            report.report_id,
            report.target.to_data(),
            report.target.fingerprint,
            report.file.identity,
            results,
            proposal_set.relationship_data(),
            proposal_set.to_json(),
        )

    @classmethod
    def _identified(
        cls,
        proposal_set_id: str,
        report_id: str,
        target: dict[str, object],
        target_fingerprint: str,
        file_identity: str,
        results: tuple[dict[str, object], ...],
        relationships: dict[str, object],
        proposal_document: str,
        read_target: TargetFacts | None = None,
    ) -> Self:
        """Build the case under the identity its own document derives."""
        fields = (
            proposal_set_id,
            report_id,
            target,
            target_fingerprint,
            file_identity,
            results,
            relationships,
            proposal_document,
        )
        document = _canonical(cls._data(*fields))
        return cls(
            _case_identity(document),
            *fields,
            read=None if read_target is None else (read_target, document),
        )

    @staticmethod
    def _data(
        proposal_set_id: str,
        report_id: str,
        target: dict[str, object],
        target_fingerprint: str,
        file_identity: str,
        results: tuple[dict[str, object], ...],
        relationships: dict[str, object],
        proposal_document: str,
    ) -> dict[str, object]:
        return {
            "disposition": "undecided",
            "proposal_set_id": proposal_set_id,
            "report_id": report_id,
            "target": _thaw_json_object(target),
            "target_fingerprint": target_fingerprint,
            "file_identity": file_identity,
            "results": [_thaw_json_object(value) for value in results],
            "relationships": _thaw_json_object(relationships),
            "proposal_document": proposal_document,
            "schema_version": REVIEW_CASE_SCHEMA,
        }

    @property
    def target(self) -> dict[str, object]:
        """Return a detached projection of the canonical target."""
        return _thaw_json_object(self._target)

    @property
    def lineage(self) -> tuple[object, object, object]:
        """The connection, library and item of the work the case is about."""
        return (
            self._target["connection"],
            self._target["library"],
            self._target["item"],
        )

    @property
    def results(self) -> tuple[dict[str, object], ...]:
        """Return detached target-ordered evaluator results."""
        return tuple(_thaw_json_object(value) for value in self._results)

    @property
    def relationships(self) -> dict[str, object]:
        """Return the detached, versioned proposal relationship projection."""
        return _thaw_json_object(self._relationships)

    @property
    def media_kind(self) -> str:
        """Name what this case's proposals were formed for.

        A recording and an ebook part company at more than one seam, so every
        surface that could act on a case has to be able to ask what it is
        acting on. The answer is already bound into the proposal document
        `__post_init__` validated, so it is read from there rather than
        carried a second time (#966).
        """
        return proposal_media_kind(self.proposal_document)

    @property
    def actionable(self) -> tuple[dict[str, object], ...]:
        return tuple(
            _thaw_json_object(value)
            for value in self._results
            if value.get("outcome")
            in {
                ProposalOutcome.ACCEPTABLE_CHOICE.value,
                ProposalOutcome.PROPOSE_CHANGE.value,
                ProposalOutcome.UNRESOLVED_CHOICE.value,
            }
        )

    @property
    def proposal_set(self) -> ProposalSet:
        """What ``proposal_document`` validated as; deeply immutable."""
        return self._proposal

    @property
    def proposals(self) -> tuple[dict[str, object], ...]:
        """Target-ordered immutable proposal projections with stable identities."""
        return _review_proposals(
            self.proposal_set_id, self._proposal, list(self._results)
        )

    def proposal(self, destination: str) -> dict[str, object] | None:
        """The one entry of ``proposals`` for a destination."""
        return next(
            (
                _review_proposal(result, manual, self._proposal.results_set_id())
                for result, manual in zip(
                    self._results,
                    proposal_manual_requirements(list(self._results)),
                    strict=True,
                )
                if result["destination"] == destination
            ),
            None,
        )

    def to_data(self) -> dict[str, object]:
        return self._data(
            self.proposal_set_id,
            self.report_id,
            self._target,
            self.target_fingerprint,
            self.file_identity,
            self._results,
            self._relationships,
            self.proposal_document,
        )

    def to_json(self) -> str:
        return _canonical(self.to_data())

    @classmethod
    def from_json(cls, serialized: str) -> Self:
        try:
            if (
                type(serialized) is not str
                or not serialized
                or len(serialized.encode("utf-8")) > MAX_REVIEW_CASE_BYTES
            ):
                raise ValueError
            raw = json.loads(serialized, object_pairs_hook=_unique_object)
            if type(raw) is not dict or set(raw) != {
                "disposition",
                "proposal_set_id",
                "report_id",
                "target",
                "target_fingerprint",
                "file_identity",
                "results",
                "relationships",
                "proposal_document",
                "schema_version",
            }:
                raise ValueError
            value = cls.create_from_data(raw)
        except (TypeError, ValueError, json.JSONDecodeError) as error:
            raise ReviewCaseValueError("review case is invalid") from error
        # A case is named by the digest of its canonical text.
        if value.review_case_id != _case_identity(serialized):
            raise ReviewCaseValueError("review case is not canonical")
        return value

    @classmethod
    def create_from_data(cls, raw: dict[str, object]) -> Self:
        if (
            raw.get("schema_version") != REVIEW_CASE_SCHEMA
            or raw.get("disposition") != "undecided"
            or type(raw.get("results")) is not list
            or type(raw.get("target")) is not dict
            or type(raw.get("relationships")) is not dict
        ):
            raise ReviewCaseValueError("review case is invalid")
        try:
            target = TargetFacts.from_data(raw["target"])
        except Exception as error:
            raise ReviewCaseValueError("review case target is invalid") from error
        # The guard above already rejected anything but a list for "results".
        results = tuple(cast("list[object]", raw["results"]))
        if any(type(value) is not dict for value in results):
            raise ReviewCaseValueError("review case is invalid")
        if (
            target.to_data() != raw["target"]
            or target.fingerprint != raw["target_fingerprint"]
        ):
            raise ReviewCaseValueError("review case target is invalid")
        # Every member read out of `raw` is `object` until the guards above have
        # rejected the shapes this class refuses; mypy reports one `arg-type`
        # per argument line, so the suppression is per argument rather than per
        # call. `target` and `target_fingerprint` need none: the equality check
        # above narrows them.
        return cls._identified(
            raw["proposal_set_id"],  # type: ignore[arg-type]
            raw["report_id"],  # type: ignore[arg-type]
            raw["target"],
            raw["target_fingerprint"],
            raw["file_identity"],  # type: ignore[arg-type]
            results,  # type: ignore[arg-type]
            raw["relationships"],  # type: ignore[arg-type]
            raw["proposal_document"],  # type: ignore[arg-type]
            target,
        )


def _case_identity(document: str) -> str:
    return "review_case_" + hashlib.sha256(document.encode("utf-8")).hexdigest()


def level_offer_document(
    case: ReviewCase,
    level: str,
    level_proposal_set_id: str,
    fields: tuple[tuple[str, list[dict[str, object]], list[dict[str, object]]], ...],
) -> str:
    """One case's level offer document, validated as ``current_offer`` reads it.

    Each field is its destination, its offered level alternatives and their
    lineage, in target order.
    """
    proposals = {
        cast("str", value["destination"]): cast("str", value["proposal_id"])
        for value in case.proposals
    }
    document = _canonical(
        {
            "fields": [
                {
                    "alternatives": alternatives,
                    "destination": destination,
                    "lineage": lineage,
                    "proposal_id": proposals.get(destination),
                }
                for destination, alternatives, lineage in fields
            ],
            "level_proposal_set_id": level_proposal_set_id,
            "review_case_id": case.review_case_id,
            "schema_version": LEVEL_OFFER_SCHEMA,
            "work_identity_level": level,
        }
    )
    _level_offer_fields(case.review_case_id, case.proposals, document)
    return document


def _level_offer_fields(
    review_case_id: str,
    case_proposals: tuple[dict[str, object], ...],
    document: str,
) -> tuple[str, dict[str, dict[str, object]]]:
    """Validate one stored level offer against its exact case."""
    if type(document) is not str or len(document.encode("utf-8")) > (
        MAX_LEVEL_OFFER_BYTES
    ):
        raise ReviewCaseValueError("review case level offer is invalid")
    try:
        raw = json.loads(document, object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, ReviewCaseValueError) as error:
        raise ReviewCaseValueError("review case level offer is invalid") from error
    destinations = [value.value for value in TargetDestination]
    proposals = {
        cast("str", value["destination"]): cast("str", value["proposal_id"])
        for value in case_proposals
    }
    if (
        type(raw) is not dict
        or set(raw)
        != {
            "fields",
            "level_proposal_set_id",
            "review_case_id",
            "schema_version",
            "work_identity_level",
        }
        or raw["schema_version"] != LEVEL_OFFER_SCHEMA
        or raw["review_case_id"] != review_case_id
        or raw["work_identity_level"] not in WIDER_WORK_IDENTITY_LEVELS
        or type(raw["level_proposal_set_id"]) is not str
        or _LEVEL_PROPOSAL_SET_ID.fullmatch(raw["level_proposal_set_id"]) is None
        or type(raw["fields"]) is not list
        or not raw["fields"]
        or document != _canonical(raw)
    ):
        raise ReviewCaseValueError("review case level offer is invalid")
    level = cast("str", raw["work_identity_level"])
    fields: dict[str, dict[str, object]] = {}
    for value in cast("list[object]", raw["fields"]):
        if (
            type(value) is not dict
            or set(value) != {"alternatives", "destination", "lineage", "proposal_id"}
            or value["destination"] not in proposals
            or value["destination"] in fields
            or value["proposal_id"] != proposals[value["destination"]]
            or type(value["alternatives"]) is not list
            or type(value["lineage"]) is not list
        ):
            raise ReviewCaseValueError("review case level offer is invalid")
        try:
            identities = [
                proposal_alternative_from_data(alternative).alternative_id
                for alternative in value["alternatives"]
            ]
        except ProposalValueError as error:
            raise ReviewCaseValueError("review case level offer is invalid") from error
        lineage = [
            entry["alternative_id"]
            for entry in value["lineage"]
            if type(entry) is dict
            and set(entry) == {"alternative_id", "creator_comparison", "rule"}
            and type(entry["alternative_id"]) is str
            and entry["rule"] == f"work_identity:{level}"
            and entry["creator_comparison"] in {"closed", "initials_fold"}
        ]
        if (
            len(set(identities)) != len(identities)
            or len(lineage) != len(value["lineage"])
            or lineage != sorted(set(lineage))
            or not set(lineage).issubset(identities)
        ):
            raise ReviewCaseValueError("review case level offer is invalid")
        fields[cast("str", value["destination"])] = value
    combination = {
        destination
        for destination in LEVEL_COMBINATION_DESTINATIONS
        if destination in fields
    }
    if list(fields) != [value for value in destinations if value in fields] or (
        combination and len(combination) != len(LEVEL_COMBINATION_DESTINATIONS)
    ):
        raise ReviewCaseValueError("review case level offer is invalid")
    return level, fields


def current_offer(
    case: ReviewCase, offer_document: str | None
) -> tuple[dict[str, object], ...]:
    """Each field's current offer: the one substitution seam (#1355, S10).

    A field's offer is its live proposal unless the case's level offer at the
    configured level substitutes it, when the offered alternatives are that
    row's level alternatives, each with its lineage. A substituted field keeps
    its live proposal id, outcome and reasons: the decision stays manual, and
    one with an eligible alternative is the owner's to settle
    (``manual_required``, amendment 24). The caller passes the row at the
    configured level, or ``None``.
    """
    if type(case) is not ReviewCase:
        raise ReviewCaseValueError("review case is invalid")
    return compose_offer(case.review_case_id, case.proposals, offer_document)


def level_offer_destinations(offer_document: str | None) -> frozenset[str]:
    """The destinations a case's stored level offer substitutes.

    Read beside ``compose_offer`` over the same document, which validates it.
    """
    if offer_document is None:
        return frozenset()
    raw = json.loads(offer_document)
    return frozenset(cast("str", value["destination"]) for value in raw["fields"])


def compose_offer(
    review_case_id: str,
    proposals: tuple[dict[str, object], ...],
    offer_document: str | None,
) -> tuple[dict[str, object], ...]:
    """``current_offer`` over a case's id and projected proposals.

    Browse projects a case's proposals without building the case, so it
    composes the same offer from them.
    """
    if offer_document is None:
        return proposals
    level, fields = _level_offer_fields(review_case_id, proposals, offer_document)
    offered: list[dict[str, object]] = []
    for proposal in proposals:
        field = fields.get(cast("str", proposal["destination"]))
        if field is None:
            offered.append(proposal)
            continue
        alternatives = cast("list[dict[str, object]]", field["alternatives"])
        result = dict(cast("dict[str, object]", proposal["result"]))
        result["alternatives"] = alternatives
        if result["selected_alternative_id"] not in {
            alternative["alternative_id"] for alternative in alternatives
        }:
            result["selected_alternative_id"] = None
        offered.append(
            {
                **proposal,
                "lineage": {
                    cast("str", entry["alternative_id"]): {
                        "creator_comparison": entry["creator_comparison"],
                        "rule": entry["rule"],
                    }
                    for entry in cast("list[dict[str, object]]", field["lineage"])
                },
                # The level offers a value to choose: keep-current and accept
                # over it, while the live outcome and reasons stay as they are.
                "manual_required": proposal["manual_required"] is True
                or any(
                    alternative["assessment"] != "preserves_target"
                    for alternative in alternatives
                ),
                "result": result,
                "work_identity_level": level,
            }
        )
    return tuple(offered)


def is_actionable(proposal_set: ProposalSet) -> bool:
    return any(
        value.outcome
        in {
            ProposalOutcome.ACCEPTABLE_CHOICE,
            ProposalOutcome.PROPOSE_CHANGE,
            ProposalOutcome.UNRESOLVED_CHOICE,
        }
        for value in proposal_set.results
    ) or any(
        all(
            selection.kind is BibliographicSelectionKind.PRESERVE_TARGET
            for selection in combination.selections
        )
        for combination in proposal_set.bibliographic_combinations
    )


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ReviewCaseValueError("review case has duplicate keys")
        result[key] = value
    return result


__all__ = [
    "LEVEL_COMBINATION_DESTINATIONS",
    "LEVEL_OFFER_SCHEMA",
    "MAX_LEVEL_OFFER_BYTES",
    "MAX_REVIEW_CASE_BYTES",
    "WIDER_WORK_IDENTITY_LEVELS",
    "compose_offer",
    "current_offer",
    "level_offer_document",
    "REVIEW_ADMISSION_SCHEMA",
    "REVIEW_CASE_SCHEMA",
    "ReviewAdmissionFailure",
    "ReviewAdmissionIncompatibleError",
    "ReviewAdmissionResult",
    "ReviewAdmissionStaleError",
    "ReviewCase",
    "ReviewCaseValueError",
    "is_actionable",
    "proposal_manual_requirements",
    "proposal_media_kind",
]
